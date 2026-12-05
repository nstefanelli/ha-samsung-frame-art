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
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api.ip_control import (
    IPControlClient,
    IPControlError,
    IPControlUnreachable,
)
from .const import (
    DOMAIN, CONF_HOST, CONF_NAME, CONF_MAC, CONF_PORT, CONF_TOKEN_FILE,
    CONF_UPDATE_INTERVAL, CONF_SOURCE_LIST, CONF_TV_UUID,
    CONF_IP_CONTROL_TOKEN, CONF_MODEL, CONF_SW_VERSION,
    CONFIG_FLOW_REST_TIMEOUT, DEFAULT_NAME, DEFAULT_PORT,
    DEFAULT_UPDATE_INTERVAL, DEFAULT_SOURCE_LIST, REST_API_PORT,
    CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING,
    token_file_path,
)
from .samsungtvws.async_rest import SamsungTVAsyncRest

_LOGGER = logging.getLogger(__name__)

CONF_SKIP_IP_CONTROL = "skip_ip_control"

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


def _normalise_uuid(value: Any) -> str | None:
    """`uuid:1234-...` -> `1234-...`; None for anything unusable."""
    if not isinstance(value, str):
        return None
    uuid = value.strip()
    if uuid.lower().startswith("uuid:"):
        uuid = uuid[5:]
    uuid = uuid.strip().lower()
    return uuid or None


def _parse_rest_device_info(info: dict) -> dict[str, Any]:
    """Pull the fields we care about out of `GET http://<ip>:8001/api/v2/`."""
    device = info.get("device") or {}
    firmware = str(device.get("firmwareVersion") or "").strip()
    return {
        # The TV's own unique id (`duid`, also `device.id` / top-level `id`):
        # the identity root of entries created since v3.7.
        "uuid": _normalise_uuid(device.get("duid"))
        or _normalise_uuid(device.get("id"))
        or _normalise_uuid(info.get("id")),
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
    DIFFERENT Samsung TV (reconfigure).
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


async def _async_pair_ip_control(
    hass: HomeAssistant, host: str
) -> tuple[str | None, str | None]:
    """Ask the TV for an IP Control token. Returns (token, error_key).

    User-initiated only: the TV shows an Allow prompt and this waits for it
    (up to ~75 s). The token is never logged.
    """
    client = IPControlClient(async_get_clientsession(hass, verify_ssl=False), host)
    try:
        return await client.async_create_access_token(), None
    except IPControlUnreachable as err:
        _LOGGER.debug("IP Control pairing with %s got no answer: %s", host, err)
        return None, "ip_control_timeout"
    except IPControlError as err:
        _LOGGER.debug("IP Control pairing with %s failed: %s", host, err)
        return None, "ip_control_failed"


def _host_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
            vol.Optional(
                CONF_NAME, default=defaults.get(CONF_NAME, DEFAULT_NAME)
            ): str,
            vol.Optional(CONF_MAC, default=defaults.get(CONF_MAC) or ""): str,
            vol.Optional(CONF_PORT): int,
        }
    )


class SamsungFrameArtConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Samsung Frame Art Mode v2.

    v3.7: no SmartThings. The user enters the address, the TV's REST API
    supplies MAC/model/uuid, then the IP Control pairing step (skippable).
    The WebSocket pairs itself on its first connection (Allow prompt).
    """

    # 2: identity is a stable device id, not the IP (D4/P#4). Keep in step
    # with CONFIG_ENTRY_VERSION and async_migrate_entry in __init__.py.
    VERSION = 2
    MINOR_VERSION = 0

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._data: dict[str, Any] = {}
        self._pair_task: asyncio.Task | None = None
        self._pair_error: str | None = None
        self._token: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter the TV's address; read its identity from its REST API."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            name = (user_input.get(CONF_NAME) or "").strip()
            user_port = user_input.get(CONF_PORT)

            details, error = await _async_validate_host(self.hass, host, None)
            if error:
                errors["base"] = error
            elif details is not None:
                mac = _normalise_mac(user_input.get(CONF_MAC)) or details["mac"]
                uuid = details["uuid"] or mac
                if not uuid:
                    errors["base"] = "no_identity"
                else:
                    # Identity is claimed from the TV's own uuid, not from
                    # the IP (D4): the address is ordinary mutable data.
                    await self.async_set_unique_id(uuid)
                    self._abort_if_unique_id_configured(
                        updates={CONF_HOST: host}
                    )
                    self._abort_if_same_tv(host, mac)
                    self._data = {
                        CONF_HOST: host,
                        CONF_NAME: name or details["name"] or DEFAULT_NAME,
                        # The TV knows its own MAC; asking the user for it
                        # was why entries shipped with mac: null (P#15).
                        CONF_MAC: mac,
                        CONF_PORT: user_port or (
                            DEFAULT_PORT if details["token_auth"] else LEGACY_PORT
                        ),
                        CONF_TOKEN_FILE: token_file_path(self.hass, uuid),
                        CONF_TV_UUID: uuid,
                    }
                    if details["model"]:
                        self._data[CONF_MODEL] = details["model"]
                    if details["sw_version"]:
                        self._data[CONF_SW_VERSION] = details["sw_version"]
                    return await self.async_step_ip_control()

        return self.async_show_form(
            step_id="user",
            data_schema=_host_schema(user_input or {}),
            errors=errors,
        )

    def _abort_if_same_tv(self, host: str, mac: str | None) -> None:
        """Entries made before v3.7 are keyed on a SmartThings id, not the
        TV's uuid, so the unique_id check alone cannot see them."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.data.get(CONF_HOST) == host or (
                mac and _normalise_mac(entry.data.get(CONF_MAC)) == mac
            ):
                raise AbortFlow("already_configured")

    async def async_step_ip_control(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair Samsung IP Control (port 1516), or skip it."""
        errors: dict[str, str] = {}
        if self._pair_error:
            errors["base"] = self._pair_error
            self._pair_error = None
        if user_input is not None:
            if user_input.get(CONF_SKIP_IP_CONTROL):
                return self.async_create_entry(
                    title=self._data[CONF_NAME], data=self._data
                )
            return await self.async_step_ip_control_pair()

        return self.async_show_form(
            step_id="ip_control",
            data_schema=vol.Schema(
                {vol.Optional(CONF_SKIP_IP_CONTROL, default=False): cv.boolean}
            ),
            errors=errors,
            description_placeholders={"name": self._data.get(CONF_NAME, "")},
        )

    async def async_step_ip_control_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for Allow on the TV as a progress step (v3.7.1).

        A form POST held open for up to ~75 s can be dropped by the browser
        or a proxy; the TV would then have issued a token nobody received.
        """
        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(
                _async_pair_ip_control(self.hass, self._data[CONF_HOST])
            )
        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="ip_control_pair",
                progress_action="ip_control_pair",
                progress_task=self._pair_task,
                description_placeholders={"name": self._data.get(CONF_NAME, "")},
            )
        token, error = self._pair_task.result()
        self._pair_task = None
        if token:
            self._token = token
            return self.async_show_progress_done(next_step_id="ip_control_done")
        self._pair_error = error or "ip_control_failed"
        return self.async_show_progress_done(next_step_id="ip_control")

    async def async_step_ip_control_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the entry with the token the TV handed out."""
        return self.async_create_entry(
            title=self._data[CONF_NAME],
            data={**self._data, CONF_IP_CONTROL_TOKEN: self._token},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of the integration.

        Identity is NOT touched here: the entry keeps its identity root
        (SmartThings device id on v3.3-v3.6 entries, the TV uuid since
        v3.7), the device registry keeps its identifiers, and the entities
        keep their unique_ids. Changing the address is a data edit (D4).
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
                # wake the TV every time somebody edits the settings (W#30).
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
                    # from entry.data untouched. Re-deriving it from the new
                    # host orphaned the pairing token. Identity keys
                    # (smartthings_device_id / tv_uuid) likewise.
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

    A menu (v3.7): the settings form, or (re)pairing IP Control. No
    `__init__`: since HA 2024.11 the base class supplies `config_entry`,
    and assigning it in a subclass is deprecated (P#32).
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Options menu."""
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "pair_ip_control"]
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Polling interval, source list and the REST power read."""
        if user_input is not None:
            source_list = self._parse_source_list(user_input.get("source_list_text", ""))
            return self.async_create_entry(
                title="",
                data={
                    **self.config_entry.options,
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
            step_id="settings",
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
        )

    async def async_step_pair_ip_control(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """(Re)pair IP Control. Replaces any token the TV handed out before."""
        errors: dict[str, str] = {}
        if getattr(self, "_pair_error", None):
            errors["base"] = self._pair_error
            self._pair_error = None
        if user_input is not None:
            return await self.async_step_pair_ip_control_run()

        return self.async_show_form(
            step_id="pair_ip_control",
            data_schema=vol.Schema({}),
            errors=errors,
        )

    async def _async_pair_and_store(self) -> tuple[str | None, str | None]:
        """Pair and write the token into the entry AS SOON AS it arrives.

        The TV keeps one token: re-pairing revokes the working one, so the
        new token must survive even if this flow is abandoned (v3.7.1).
        Updating the entry data reloads it (update listener), which also
        drops the "re-pair IP Control" Repairs issue.
        """
        entry = self.config_entry
        token, error = await _async_pair_ip_control(self.hass, entry.data[CONF_HOST])
        if token:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_IP_CONTROL_TOKEN: token}
            )
        return token, error

    async def async_step_pair_ip_control_run(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for Allow on the TV as a progress step (v3.7.1)."""
        task = getattr(self, "_pair_task", None)
        if task is None:
            task = self._pair_task = self.hass.async_create_task(
                self._async_pair_and_store()
            )
        if not task.done():
            return self.async_show_progress(
                step_id="pair_ip_control_run",
                progress_action="ip_control_pair",
                progress_task=task,
            )
        token, error = task.result()
        self._pair_task = None
        if token:
            return self.async_show_progress_done(next_step_id="pair_ip_control_done")
        self._pair_error = error or "ip_control_failed"
        return self.async_show_progress_done(next_step_id="pair_ip_control")

    async def async_step_pair_ip_control_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The token is already stored (see `_async_pair_and_store`)."""
        return self.async_abort(reason="ip_control_paired")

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
