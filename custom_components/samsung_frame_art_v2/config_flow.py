"""Config flow for Samsung Frame Art Mode v2 integration."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DOMAIN, CONF_HOST, CONF_NAME, CONF_MAC, CONF_PORT, CONF_TOKEN_FILE,
    CONF_UPDATE_INTERVAL, CONF_SOURCE_LIST, CONF_SMARTTHINGS_DEVICE_ID,
    CONF_SMARTTHINGS_ENTRY_ID, CONF_MODEL, CONF_SW_VERSION,
    CONFIG_FLOW_REST_TIMEOUT, DEFAULT_NAME, DEFAULT_PORT,
    DEFAULT_UPDATE_INTERVAL, DEFAULT_SOURCE_LIST, REST_API_PORT,
    CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING,
    token_file_path,
)
from .samsungtvws.async_rest import SamsungTVAsyncRest

_LOGGER = logging.getLogger(__name__)

SMARTTHINGS_DOMAIN = "smartthings"

# Older Frames (pre-2022) answer on 8001 without token auth; everything since
# uses the SSL port and hands out a pairing token. The TV tells us which,
# so nothing needs to be probed to find out (P#15).
LEGACY_PORT = 8001


def _normalise_mac(value: Any) -> str | None:
    """Return a comparable MAC, or None if the value is not one."""
    if not isinstance(value, str):
        return None
    mac = value.strip().lower().replace("-", ":")
    parts = mac.split(":")
    if len(parts) != 6 or any(
        len(part) != 2 or any(char not in "0123456789abcdef" for char in part)
        for part in parts
    ):
        return None
    if mac == "00:00:00:00:00:00":
        return None
    return mac


def _parse_rest_device_info(info: dict) -> dict[str, Any]:
    """Pull the fields we care about out of `GET http://<ip>:8001/api/v2/`."""
    device = info.get("device") or {}
    firmware = str(device.get("firmwareVersion") or "").strip()
    return {
        "mac": _normalise_mac(device.get("wifiMac")),
        "name": (device.get("name") or "").strip() or None,
        "model": (device.get("modelName") or "").strip() or None,
        "sw_version": firmware if firmware and firmware.lower() != "unknown" else None,
        # "true"/"false" as a string on every model observed.
        "token_auth": str(device.get("TokenAuthSupport", "")).lower() == "true",
        "power_state": str(device.get("PowerState") or "").lower() or None,
    }


async def _async_fetch_device_info(
    hass: HomeAssistant, host: str
) -> dict[str, Any] | None:
    """Read the TV's own REST device info, or None if it did not answer.

    W#30 / CLAUDE.md: this integration must never probe the TV's network
    ports on its own initiative — these Frames can wake from a probe, and a
    background reachability check is exactly what caused the bedroom
    false-wake incident. This single call is the DELIBERATE exception: it only
    ever runs when a human just submitted the config-flow form and is
    standing by for the answer, and the reconfigure step skips it entirely
    when the host has not changed. Do not lift it into a helper that anything
    automatic can call.

    It replaces the old raw TCP connect to 8002/8001, which proved only that
    something accepted a socket — not that it was this TV, not that the
    WebSocket would authenticate, and not which port to use (P#15).
    """
    rest = SamsungTVAsyncRest(
        host=host,
        port=REST_API_PORT,
        session=async_get_clientsession(hass),
        timeout=CONFIG_FLOW_REST_TIMEOUT,
    )
    try:
        info = await asyncio.wait_for(
            rest.rest_device_info(), timeout=CONFIG_FLOW_REST_TIMEOUT + 2
        )
    except Exception as err:  # noqa: BLE001 - any failure is "cannot connect"
        _LOGGER.debug("REST device info for %s failed: %s", host, err)
        return None
    if not isinstance(info, dict) or not info.get("device"):
        _LOGGER.debug("REST device info for %s was not usable: %r", host, info)
        return None
    return _parse_rest_device_info(info)


async def _async_validate_host(
    hass: HomeAssistant, host: str, known_mac: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate an address really is the TV we mean.

    Returns (details, error_key). `known_mac` is whatever MAC we already
    associate with this TV; when both it and the TV's reported `wifiMac` are
    available and they disagree, the user has typed the address of a
    DIFFERENT Samsung TV — the old flow accepted that silently and bound the
    bedroom's IP to the living room's SmartThings device.
    """
    details = await _async_fetch_device_info(hass, host)
    if details is None:
        return None, "cannot_connect"

    known = _normalise_mac(known_mac)
    if known and details["mac"] and known != details["mac"]:
        _LOGGER.warning(
            "Host %s reports MAC %s but this TV is known as %s",
            host,
            details["mac"],
            known,
        )
        return details, "wrong_device"

    return details, None


def _get_smartthings_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Get all configured SmartThings integration entries."""
    return hass.config_entries.async_entries(SMARTTHINGS_DOMAIN)


def _extract_st_mac(device: Any) -> str | None:
    """Best-effort MAC for a SmartThings device.

    SmartThings does not reliably expose one (it depends on the OCF payload
    the TV published), so this is opportunistic: when it produces a MAC the
    flow can catch a wrong IP at first setup, and when it does not, the
    reconfigure path still cross-checks against the stored MAC.
    """
    candidates: list[Any] = []
    for holder in (getattr(device, "device", None), device):
        if holder is None:
            continue
        if isinstance(holder, dict):
            candidates.extend(
                [
                    holder.get("macAddress"),
                    holder.get("mac_address"),
                    (holder.get("ocf") or {}).get("macAddress")
                    if isinstance(holder.get("ocf"), dict)
                    else None,
                ]
            )
            continue
        candidates.extend(
            [
                getattr(holder, "mac_address", None),
                getattr(holder, "macAddress", None),
            ]
        )
        if (ocf := getattr(holder, "ocf", None)) is not None:
            candidates.extend(
                [
                    getattr(ocf, "mac_address", None),
                    getattr(ocf, "macAddress", None),
                ]
            )
    for candidate in candidates:
        if (mac := _normalise_mac(candidate)) is not None:
            return mac
    return None


def _get_smartthings_tv_devices(hass: HomeAssistant) -> dict[str, dict]:
    """Get Samsung TV devices from all SmartThings integrations.

    Returns dict mapping device_id to device info including the config entry id.
    """
    devices = {}
    st_entries = _get_smartthings_entries(hass)

    for entry in st_entries:
        if not hasattr(entry, 'runtime_data') or entry.runtime_data is None:
            _LOGGER.debug("SmartThings entry %s has no runtime_data", entry.entry_id)
            continue

        # Access the devices from runtime_data
        st_data = entry.runtime_data
        if not hasattr(st_data, 'devices'):
            _LOGGER.debug("SmartThings entry %s runtime_data has no devices", entry.entry_id)
            continue

        for device_id, device in st_data.devices.items():
            # Check if this is a Samsung TV
            # SmartThings devices have device_type_name or similar attributes
            device_type = ""
            device_name = ""

            # Try to get device info - structure may vary
            if hasattr(device, 'device'):
                # pysmartthings Device object
                dev_obj = device.device
                device_type = getattr(dev_obj, 'device_type_name', '') or getattr(dev_obj, 'type', '')
                device_name = getattr(dev_obj, 'label', '') or getattr(dev_obj, 'name', 'Unknown TV')
            elif hasattr(device, 'device_type_name'):
                device_type = device.device_type_name
                device_name = getattr(device, 'label', '') or getattr(device, 'name', 'Unknown TV')
            elif isinstance(device, dict):
                device_type = device.get('deviceTypeName', '') or device.get('type', '')
                device_name = device.get('label', '') or device.get('name', 'Unknown TV')

            # Check if it's a TV
            if device_type and ('TV' in device_type or 'Samsung' in device_type):
                devices[device_id] = {
                    "name": device_name,
                    "device_type": device_type,
                    "st_entry_id": entry.entry_id,
                    # None on most accounts; used to catch a mistyped IP.
                    "mac": _extract_st_mac(device),
                }
                _LOGGER.debug("Found TV device: %s (%s)", device_name, device_id)

    return devices


class SamsungFrameArtConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Samsung Frame Art Mode v2."""

    # 2: identity is the SmartThings device id, not the IP (D4/P#4). Keep in
    # step with CONFIG_ENTRY_VERSION and async_migrate_entry in __init__.py.
    VERSION = 2
    MINOR_VERSION = 0

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._st_devices: dict[str, dict] = {}
        self._selected_device_id: str | None = None
        self._selected_device_name: str | None = None
        self._selected_st_entry_id: str | None = None
        self._selected_device_mac: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step - check for SmartThings integration."""
        # Check if SmartThings integration is configured
        st_entries = _get_smartthings_entries(self.hass)

        if not st_entries:
            return self.async_abort(reason="smartthings_not_configured")

        # Check if any SmartThings entries are loaded with runtime_data
        loaded_entries = [
            e for e in st_entries
            if hasattr(e, 'runtime_data') and e.runtime_data is not None
        ]

        if not loaded_entries:
            return self.async_abort(reason="smartthings_not_loaded")

        # Get TV devices from SmartThings
        self._st_devices = _get_smartthings_tv_devices(self.hass)

        if not self._st_devices:
            return self.async_abort(reason="no_tv_devices")

        # Filter out already configured devices
        configured_device_ids = {
            entry.data.get(CONF_SMARTTHINGS_DEVICE_ID)
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if entry.data.get(CONF_SMARTTHINGS_DEVICE_ID)
        }

        available_devices = {
            device_id: info
            for device_id, info in self._st_devices.items()
            if device_id not in configured_device_ids
        }

        if not available_devices:
            return self.async_abort(reason="all_devices_configured")

        self._st_devices = available_devices
        return await self.async_step_select_device()

    async def async_step_select_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select which SmartThings TV device to use."""
        if user_input is not None:
            self._selected_device_id = user_input["device"]
            device_info = self._st_devices[self._selected_device_id]
            self._selected_device_name = device_info["name"]
            self._selected_st_entry_id = device_info["st_entry_id"]
            self._selected_device_mac = device_info.get("mac")

            # Identity is claimed here, at the point the TV is chosen — not
            # from the IP the user is about to type (D4). The IP is now
            # ordinary mutable data.
            await self.async_set_unique_id(self._selected_device_id)
            self._abort_if_unique_id_configured()

            return await self.async_step_tv_network()

        # Build device selection options
        device_options = {
            device_id: f"{info['name']} ({info['device_type']})"
            for device_id, info in self._st_devices.items()
        }

        return self.async_show_form(
            step_id="select_device",
            data_schema=vol.Schema({
                vol.Required("device"): vol.In(device_options),
            }),
        )

    async def async_step_tv_network(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter TV network details."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            name = user_input.get(CONF_NAME, self._selected_device_name or DEFAULT_NAME)
            mac = user_input.get(CONF_MAC)
            user_port = user_input.get(CONF_PORT)

            details, error = await _async_validate_host(
                self.hass, host, self._selected_device_mac
            )
            if error:
                errors["base"] = error

            if not errors and details is not None:
                data = {
                    CONF_HOST: host,
                    CONF_NAME: name,
                    # The TV knows its own MAC; asking the user for it was
                    # why every entry shipped with mac: null and no
                    # Wake-on-LAN fallback (P#15).
                    CONF_MAC: _normalise_mac(mac) or details["mac"],
                    CONF_PORT: user_port or (
                        DEFAULT_PORT if details["token_auth"] else LEGACY_PORT
                    ),
                    CONF_TOKEN_FILE: token_file_path(
                        self.hass, self._selected_device_id
                    ),
                    CONF_SMARTTHINGS_DEVICE_ID: self._selected_device_id,
                    CONF_SMARTTHINGS_ENTRY_ID: self._selected_st_entry_id,
                }
                if details["model"]:
                    data[CONF_MODEL] = details["model"]
                if details["sw_version"]:
                    data[CONF_SW_VERSION] = details["sw_version"]
                return self.async_create_entry(title=name, data=data)

        return self.async_show_form(
            step_id="tv_network",
            data_schema=vol.Schema({
                vol.Required(CONF_HOST): str,
                vol.Optional(CONF_NAME, default=self._selected_device_name or DEFAULT_NAME): str,
                vol.Optional(CONF_MAC): str,
                vol.Optional(CONF_PORT): int,
            }),
            errors=errors,
            description_placeholders={
                "device_name": self._selected_device_name or "Unknown",
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of the integration.

        Identity is NOT touched here: the entry keeps its SmartThings device
        id, the device registry keeps its identifiers, and the entities keep
        their unique_ids. Changing the address is now a data edit — which is
        the whole point of D4.
        """
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        old_host = entry.data.get(CONF_HOST)

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            name = user_input.get(CONF_NAME, entry.data.get(CONF_NAME, DEFAULT_NAME))
            mac = _normalise_mac(user_input.get(CONF_MAC)) or entry.data.get(CONF_MAC)
            user_port = user_input.get(CONF_PORT)

            details: dict[str, Any] | None = None
            if host == old_host:
                # Unchanged address: nothing to verify, and probing here would
                # wake the TV every time somebody edits the source list
                # (W#30). The old flow re-probed on every settings save.
                _LOGGER.debug("Reconfigure kept host %s; skipping probe", host)
            else:
                details, error = await _async_validate_host(
                    self.hass, host, entry.data.get(CONF_MAC)
                )
                if error:
                    errors["base"] = error

            if not errors:
                data = {
                    **entry.data,
                    CONF_HOST: host,
                    CONF_NAME: name,
                    CONF_PORT: user_port or entry.data.get(CONF_PORT, DEFAULT_PORT),
                    # CONF_TOKEN_FILE deliberately absent: it is carried over
                    # from entry.data untouched. The old flow re-derived it
                    # from the new host, which orphaned the pairing token and
                    # forced the user to re-accept the prompt on the TV.
                }
                if details is not None:
                    data[CONF_MAC] = mac or details["mac"]
                    if not user_port:
                        data[CONF_PORT] = (
                            DEFAULT_PORT if details["token_auth"] else LEGACY_PORT
                        )
                    if details["model"]:
                        data[CONF_MODEL] = details["model"]
                    if details["sw_version"]:
                        data[CONF_SW_VERSION] = details["sw_version"]
                else:
                    data[CONF_MAC] = mac

                return self.async_update_reload_and_abort(entry, data=data)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_HOST, default=entry.data.get(CONF_HOST)
                    ): str,
                    vol.Optional(
                        CONF_NAME, default=entry.data.get(CONF_NAME, DEFAULT_NAME)
                    ): str,
                    vol.Optional(
                        CONF_MAC, default=entry.data.get(CONF_MAC) or ""
                    ): str,
                    vol.Optional(
                        CONF_PORT, default=entry.data.get(CONF_PORT, DEFAULT_PORT)
                    ): int,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> "SamsungFrameArtOptionsFlow":
        """Get the options flow."""
        return SamsungFrameArtOptionsFlow()


class SamsungFrameArtOptionsFlow(OptionsFlow):
    """Handle options flow for Samsung Frame Art Mode v2.

    No `__init__`: since HA 2024.11 the base class supplies `config_entry`,
    and assigning it in a subclass is deprecated (P#32).
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            source_list = self._parse_source_list(user_input.get("source_list_text", ""))
            return self.async_create_entry(
                title="",
                data={
                    CONF_UPDATE_INTERVAL: user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                    CONF_SOURCE_LIST: source_list,
                    CONF_LOCAL_POWER_POLLING: user_input.get(
                        CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING
                    ),
                },
            )

        options = self.config_entry.options
        current_sources = options.get(CONF_SOURCE_LIST, DEFAULT_SOURCE_LIST)
        source_list_text = "\n".join(f"{name}={key}" for name, key in current_sources.items())

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Optional(
                    CONF_UPDATE_INTERVAL,
                    default=options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=10, max=300)),
                vol.Optional("source_list_text", default=source_list_text): cv.string,
                vol.Optional(
                    CONF_LOCAL_POWER_POLLING,
                    default=options.get(
                        CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING
                    ),
                ): cv.boolean,
            }),
            description_placeholders={
                "smartthings_note": (
                    "SmartThings is optional. Without it the integration runs "
                    "local-only: power on via Wake-on-LAN, power state from the "
                    "TV's own REST API."
                ),
            },
        )

    def _parse_source_list(self, text: str) -> dict[str, str]:
        """Parse source text to dict."""
        sources = {}
        for line in text.strip().split("\n"):
            if "=" in line:
                name, key = line.split("=", 1)
                name, key = name.strip(), key.strip()
                if name and key:
                    sources[name] = key
        if "Art Mode" not in sources:
            sources["Art Mode"] = "ART_MODE"
        return sources if sources else DEFAULT_SOURCE_LIST.copy()
