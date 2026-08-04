"""Tests for the Samsung Frame Art Mode v2 config flow.

The v3.3 rewrite (task 6) changed three things that this file pins down:

* identity is claimed from the SmartThings device id, not the IP (D4/P#4),
* the connection test is `SamsungTVAsyncRest.rest_device_info()` on port 8001
  instead of a raw TCP connect to 8002/8001 — it actually proves the address
  belongs to the TV that was selected, and it fills in the MAC/model/port
  the old flow asked the user for (P#15),
* reconfigure with an unchanged host does not touch the network at all, and
  never rewrites the pairing token path.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.data_entry_flow import AbortFlow, FlowResultType

from samsung_frame_art_v2.config_flow import (
    SamsungFrameArtConfigFlow,
    SamsungFrameArtOptionsFlow,
    _extract_st_mac,
    _get_smartthings_tv_devices,
    _normalise_mac,
    _parse_rest_device_info,
)
from samsung_frame_art_v2.const import (
    CONF_HOST,
    CONF_MAC,
    CONF_MODEL,
    CONF_PORT,
    CONF_SMARTTHINGS_DEVICE_ID,
    CONF_SW_VERSION,
    CONF_TOKEN_FILE,
)


ST_DEVICE_ID = "96a8b1c0-1111-2222-3333-444455556666"
TV_MAC = "aa:bb:cc:dd:ee:ff"
OTHER_MAC = "11:22:33:44:55:66"


def _rest_payload(mac: str = TV_MAC, token_auth: str = "true") -> dict:
    return {
        "device": {
            "wifiMac": mac.upper(),
            "name": "[TV] Living Room",
            "modelName": "QN65LS03B",
            "firmwareVersion": "T-PTMDEUC-1420.3",
            "TokenAuthSupport": token_auth,
            "PowerState": "on",
        },
        "id": "uuid:abc",
    }


def _build_flow(mac: str | None = TV_MAC) -> SamsungFrameArtConfigFlow:
    flow = SamsungFrameArtConfigFlow()
    flow.hass = MagicMock()
    flow.hass.config.path = lambda name: f"/config/{name}"
    flow.context = {"source": "user"}
    flow.hass.config_entries.async_entry_for_domain_unique_id.return_value = None
    flow._selected_device_id = ST_DEVICE_ID
    flow._selected_device_name = "Living Room TV"
    flow._selected_st_entry_id = "st-entry-1"
    flow._selected_device_mac = mac
    return flow


def _patch_rest(payload: dict | Exception):
    """Patch the vendored REST client used by the flow."""
    client = MagicMock()
    if isinstance(payload, Exception):
        client.rest_device_info = AsyncMock(side_effect=payload)
    else:
        client.rest_device_info = AsyncMock(return_value=payload)
    rest_cls = MagicMock(return_value=client)
    return (
        patch("samsung_frame_art_v2.config_flow.SamsungTVAsyncRest", rest_cls),
        patch(
            "samsung_frame_art_v2.config_flow.async_get_clientsession",
            MagicMock(),
        ),
        rest_cls,
    )


class TestSmartThingsDeviceDiscovery:
    """Test SmartThings device discovery helpers."""

    def test_get_smartthings_tv_devices_discovers_tv_objects(self) -> None:
        """Samsung TV devices are extracted from SmartThings runtime data."""
        tv_device = SimpleNamespace(
            device=SimpleNamespace(
                device_type_name="Samsung OCF TV",
                label="Living Room Frame",
            )
        )
        sensor_device = SimpleNamespace(
            device=SimpleNamespace(
                device_type_name="Motion Sensor",
                label="Hall Sensor",
            )
        )

        st_entry = MagicMock()
        st_entry.entry_id = "st-entry-1"
        st_entry.runtime_data = SimpleNamespace(
            devices={
                "tv-1": tv_device,
                "sensor-1": sensor_device,
            }
        )

        hass = MagicMock()
        hass.config_entries.async_entries.return_value = [st_entry]

        devices = _get_smartthings_tv_devices(hass)

        assert devices == {
            "tv-1": {
                "name": "Living Room Frame",
                "device_type": "Samsung OCF TV",
                "st_entry_id": "st-entry-1",
                # SmartThings rarely publishes one; None is the normal case.
                "mac": None,
            }
        }

    def test_get_smartthings_tv_devices_supports_dict_devices(self) -> None:
        """Device discovery handles dict-style SmartThings payloads."""
        st_entry = MagicMock()
        st_entry.entry_id = "st-entry-2"
        st_entry.runtime_data = SimpleNamespace(
            devices={
                "tv-2": {
                    "deviceTypeName": "TV",
                    "label": "Bedroom Frame",
                }
            }
        )

        hass = MagicMock()
        hass.config_entries.async_entries.return_value = [st_entry]

        devices = _get_smartthings_tv_devices(hass)

        assert devices["tv-2"]["name"] == "Bedroom Frame"
        assert devices["tv-2"]["device_type"] == "TV"
        assert devices["tv-2"]["st_entry_id"] == "st-entry-2"

    def test_smartthings_mac_is_extracted_when_present(self) -> None:
        device = SimpleNamespace(
            device=SimpleNamespace(ocf=SimpleNamespace(mac_address=TV_MAC.upper()))
        )
        assert _extract_st_mac(device) == TV_MAC

    def test_smartthings_mac_is_none_when_absent(self) -> None:
        assert _extract_st_mac(SimpleNamespace()) is None


class TestRestParsing:
    def test_parse_rest_device_info(self) -> None:
        details = _parse_rest_device_info(_rest_payload())
        assert details["mac"] == TV_MAC
        assert details["model"] == "QN65LS03B"
        assert details["sw_version"] == "T-PTMDEUC-1420.3"
        assert details["token_auth"] is True
        assert details["power_state"] == "on"

    def test_unknown_firmware_is_dropped(self) -> None:
        payload = _rest_payload()
        payload["device"]["firmwareVersion"] = "Unknown"
        assert _parse_rest_device_info(payload)["sw_version"] is None

    @pytest.mark.parametrize(
        "value",
        ["", None, "not-a-mac", "00:00:00:00:00:00", "aa:bb:cc:dd:ee"],
    )
    def test_normalise_mac_rejects_junk(self, value) -> None:
        assert _normalise_mac(value) is None

    def test_normalise_mac_accepts_dashes_and_case(self) -> None:
        assert _normalise_mac("AA-BB-CC-DD-EE-FF") == TV_MAC


class TestIdentityAndDuplicates:
    @pytest.mark.asyncio
    async def test_unique_id_is_the_smartthings_device_id(self) -> None:
        flow = _build_flow()
        flow._st_devices = {
            ST_DEVICE_ID: {
                "name": "Living Room TV",
                "device_type": "Samsung OCF TV",
                "st_entry_id": "st-entry-1",
                "mac": TV_MAC,
            }
        }

        result = await flow.async_step_select_device({"device": ST_DEVICE_ID})

        assert flow.unique_id == ST_DEVICE_ID
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "tv_network"

    @pytest.mark.asyncio
    async def test_duplicate_device_aborts(self) -> None:
        flow = _build_flow()
        flow._st_devices = {
            ST_DEVICE_ID: {
                "name": "Living Room TV",
                "device_type": "Samsung OCF TV",
                "st_entry_id": "st-entry-1",
                "mac": TV_MAC,
            }
        }
        flow.hass.config_entries.async_entry_for_domain_unique_id.return_value = (
            MagicMock()
        )

        with pytest.raises(AbortFlow) as err:
            await flow.async_step_select_device({"device": ST_DEVICE_ID})

        assert err.value.reason == "already_configured"


class TestRestValidation:
    @pytest.mark.asyncio
    async def test_happy_path_populates_mac_model_and_port(self) -> None:
        flow = _build_flow(mac=None)
        rest_patch, session_patch, rest_cls = _patch_rest(_rest_payload())

        with rest_patch, session_patch:
            result = await flow.async_step_tv_network(
                {CONF_HOST: "192.168.1.30", "name": "Living Room TV"}
            )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["version"] == 2
        data = result["data"]
        assert data[CONF_HOST] == "192.168.1.30"
        assert data[CONF_MAC] == TV_MAC
        assert data[CONF_PORT] == 8002
        assert data[CONF_MODEL] == "QN65LS03B"
        assert data[CONF_SW_VERSION] == "T-PTMDEUC-1420.3"
        assert data[CONF_SMARTTHINGS_DEVICE_ID] == ST_DEVICE_ID
        # Token path is derived from the device id, never the IP.
        assert "192_168_1_30" not in data[CONF_TOKEN_FILE]
        assert ST_DEVICE_ID.replace("-", "_") in data[CONF_TOKEN_FILE]
        # Validation goes to the REST port, not the WebSocket ports.
        assert rest_cls.call_args.kwargs["port"] == 8001

    @pytest.mark.asyncio
    async def test_legacy_tv_gets_port_8001(self) -> None:
        flow = _build_flow(mac=None)
        rest_patch, session_patch, _cls = _patch_rest(
            _rest_payload(token_auth="false")
        )

        with rest_patch, session_patch:
            result = await flow.async_step_tv_network({CONF_HOST: "192.168.1.31"})

        assert result["data"][CONF_PORT] == 8001

    @pytest.mark.asyncio
    async def test_unreachable_host_shows_cannot_connect(self) -> None:
        flow = _build_flow()
        rest_patch, session_patch, _cls = _patch_rest(OSError("no route"))

        with rest_patch, session_patch:
            result = await flow.async_step_tv_network({CONF_HOST: "192.168.1.99"})

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "cannot_connect"}

    @pytest.mark.asyncio
    async def test_mac_mismatch_is_rejected(self) -> None:
        """Typing the bedroom's IP for the living room's ST device fails."""
        flow = _build_flow(mac=OTHER_MAC)
        rest_patch, session_patch, _cls = _patch_rest(_rest_payload(mac=TV_MAC))

        with rest_patch, session_patch:
            result = await flow.async_step_tv_network({CONF_HOST: "192.168.1.32"})

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "wrong_device"}

    @pytest.mark.asyncio
    async def test_unknown_smartthings_mac_does_not_block_setup(self) -> None:
        flow = _build_flow(mac=None)
        rest_patch, session_patch, _cls = _patch_rest(_rest_payload())

        with rest_patch, session_patch:
            result = await flow.async_step_tv_network({CONF_HOST: "192.168.1.30"})

        assert result["type"] is FlowResultType.CREATE_ENTRY


class TestReconfigure:
    @staticmethod
    def _entry() -> MagicMock:
        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.data = {
            CONF_HOST: "192.168.1.30",
            "name": "Living Room TV",
            CONF_MAC: TV_MAC,
            CONF_PORT: 8002,
            CONF_TOKEN_FILE: "/config/.samsung_frame_v2_192_168_1_30_token",
            CONF_SMARTTHINGS_DEVICE_ID: ST_DEVICE_ID,
            "smartthings_entry_id": "st-entry-1",
        }
        entry.options = {}
        return entry

    def _flow(self, entry) -> SamsungFrameArtConfigFlow:
        flow = SamsungFrameArtConfigFlow()
        flow.hass = MagicMock()
        flow.hass.config.path = lambda name: f"/config/{name}"
        flow.context = {"source": "reconfigure"}
        flow._get_reconfigure_entry = lambda: entry
        return flow

    @pytest.mark.asyncio
    async def test_unchanged_host_skips_the_probe(self) -> None:
        entry = self._entry()
        flow = self._flow(entry)
        rest_patch, session_patch, rest_cls = _patch_rest(_rest_payload())

        with rest_patch, session_patch:
            result = await flow.async_step_reconfigure(
                {CONF_HOST: "192.168.1.30", "name": "Living Room TV"}
            )

        assert rest_cls.call_count == 0
        assert result["type"] is FlowResultType.ABORT
        data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert data[CONF_HOST] == "192.168.1.30"

    @pytest.mark.asyncio
    async def test_changed_host_is_validated_and_keeps_the_token_file(self) -> None:
        entry = self._entry()
        flow = self._flow(entry)
        rest_patch, session_patch, rest_cls = _patch_rest(_rest_payload())

        with rest_patch, session_patch:
            result = await flow.async_step_reconfigure({CONF_HOST: "192.168.1.44"})

        assert rest_cls.call_count == 1
        assert result["type"] is FlowResultType.ABORT
        data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert data[CONF_HOST] == "192.168.1.44"
        # The pairing token must NOT follow the IP - that forced a re-pair.
        assert data[CONF_TOKEN_FILE] == entry.data[CONF_TOKEN_FILE]
        # Identity is untouched: the flow no longer sets a unique_id at all,
        # so an IP change cannot orphan the entities any more.
        from homeassistant.helpers.typing import UNDEFINED

        assert (
            flow.hass.config_entries.async_update_entry.call_args.kwargs["unique_id"]
            is UNDEFINED
        )
        assert data[CONF_SMARTTHINGS_DEVICE_ID] == ST_DEVICE_ID

    @pytest.mark.asyncio
    async def test_changed_host_belonging_to_another_tv_is_rejected(self) -> None:
        entry = self._entry()
        flow = self._flow(entry)
        rest_patch, session_patch, _cls = _patch_rest(_rest_payload(mac=OTHER_MAC))

        with rest_patch, session_patch:
            result = await flow.async_step_reconfigure({CONF_HOST: "192.168.1.32"})

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "wrong_device"}
        flow.hass.config_entries.async_update_entry.assert_not_called()


class TestOptionsFlow:
    def test_options_flow_takes_no_constructor_argument(self) -> None:
        """P#32: the 2024.11+ base class provides `config_entry`."""
        flow = SamsungFrameArtOptionsFlow()
        assert flow is not None
        assert (
            SamsungFrameArtConfigFlow.async_get_options_flow(MagicMock())
            is not None
        )
