"""Tests for the Samsung Frame Art Mode v2 config flow.

Pinned down here:

* identity is claimed from a stable device id, not the IP (D4/P#4) — since
  v3.7 (no SmartThings) the TV's own REST uuid for new entries, while
  existing entries keep their stored SmartThings device id,
* the IP Control pairing step (v3.7) and the options-flow re-pair item,
* the connection test is `SamsungTVAsyncRest.rest_device_info()` on port 8001
  instead of a raw TCP connect to 8002/8001 — it actually proves the address
  belongs to the TV that was selected, and it fills in the MAC/model/port
  the old flow asked the user for (P#15),
* reconfigure with an unchanged host does not touch the network at all, and
  never rewrites the pairing token path.
"""
from __future__ import annotations

import asyncio

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.data_entry_flow import AbortFlow, FlowResultType

from samsung_frame_art_v2.api.ip_control import (
    IPControlCommandFailed,
    IPControlUnreachable,
)
from samsung_frame_art_v2.config_flow import (
    SamsungFrameArtConfigFlow,
    SamsungFrameArtOptionsFlow,
    _normalise_mac,
    _parse_rest_device_info,
)
from samsung_frame_art_v2.const import (
    CONF_HOST,
    CONF_IP_CONTROL_TOKEN,
    CONF_MAC,
    CONF_MODEL,
    CONF_PORT,
    CONF_SMARTTHINGS_DEVICE_ID,
    CONF_SW_VERSION,
    CONF_TOKEN_FILE,
    CONF_TV_UUID,
)


ST_DEVICE_ID = "96a8b1c0-1111-2222-3333-444455556666"
TV_UUID = "0a1b2c3d-0000-1111-2222-333344445555"
FAKE_TOKEN = "fake-ip-control-token"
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
            "duid": f"uuid:{TV_UUID}",
        },
        "id": f"uuid:{TV_UUID}",
    }


def _build_flow(existing: list | None = None) -> SamsungFrameArtConfigFlow:
    flow = SamsungFrameArtConfigFlow()
    flow.hass = MagicMock()
    flow.hass.config.path = lambda name: f"/config/{name}"
    flow.context = {"source": "user"}
    flow.hass.config_entries.async_entry_for_domain_unique_id.return_value = None
    flow.hass.config_entries.async_entries.return_value = existing or []
    return flow


async def _drive_progress(flow, result):
    """Run a progress step to completion, as HA's flow manager would.

    v3.7.1: pairing is a progress step. Await the background task, re-enter
    the progress step, then follow progress_done to its next step.
    """
    assert result["type"] is FlowResultType.SHOW_PROGRESS, result
    step_id = result["step_id"]
    await flow._pair_task
    done = await getattr(flow, f"async_step_{step_id}")()
    assert done["type"] is FlowResultType.SHOW_PROGRESS_DONE, done
    return await getattr(flow, f"async_step_{done['step_id']}")()


def _real_tasks(flow) -> None:
    flow.hass.async_create_task = lambda coro, *a, **k: asyncio.ensure_future(coro)


def _patch_pairing(result):
    """Patch the IP Control client the flow pairs with."""
    client = MagicMock()
    if isinstance(result, Exception):
        client.async_create_access_token = AsyncMock(side_effect=result)
    else:
        client.async_create_access_token = AsyncMock(return_value=result)
    return patch(
        "samsung_frame_art_v2.config_flow.IPControlClient",
        MagicMock(return_value=client),
    ), client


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


class TestRestParsing:
    def test_parse_rest_device_info(self) -> None:
        details = _parse_rest_device_info(_rest_payload())
        assert details["mac"] == TV_MAC
        assert details["model"] == "QN65LS03B"
        assert details["sw_version"] == "T-PTMDEUC-1420.3"
        assert details["token_auth"] is True
        assert details["power_state"] == "on"
        assert details["uuid"] == TV_UUID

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


class TestUserStep:
    @pytest.mark.asyncio
    async def test_happy_path_reads_identity_and_goes_to_pairing(self) -> None:
        flow = _build_flow()
        rest_patch, session_patch, rest_cls = _patch_rest(_rest_payload())

        with rest_patch, session_patch:
            result = await flow.async_step_user(
                {CONF_HOST: "192.168.1.30", "name": "Living Room TV"}
            )

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "ip_control"
        # Identity is the TV's own uuid, never the IP.
        assert flow.unique_id == TV_UUID
        data = flow._data
        assert data[CONF_HOST] == "192.168.1.30"
        assert data[CONF_MAC] == TV_MAC
        assert data[CONF_PORT] == 8002
        assert data[CONF_MODEL] == "QN65LS03B"
        assert data[CONF_SW_VERSION] == "T-PTMDEUC-1420.3"
        assert data[CONF_TV_UUID] == TV_UUID
        assert CONF_SMARTTHINGS_DEVICE_ID not in data
        assert "192_168_1_30" not in data[CONF_TOKEN_FILE]
        assert TV_UUID.replace("-", "_") in data[CONF_TOKEN_FILE]
        # Validation goes to the REST port, not the WebSocket ports.
        assert rest_cls.call_args.kwargs["port"] == 8001

    @pytest.mark.asyncio
    async def test_mac_is_the_identity_when_the_tv_reports_no_uuid(self) -> None:
        payload = _rest_payload()
        del payload["device"]["duid"]
        del payload["id"]
        flow = _build_flow()
        rest_patch, session_patch, _cls = _patch_rest(payload)
        with rest_patch, session_patch:
            await flow.async_step_user({CONF_HOST: "192.168.1.30"})
        assert flow.unique_id == TV_MAC

    @pytest.mark.asyncio
    async def test_legacy_tv_gets_port_8001(self) -> None:
        flow = _build_flow()
        rest_patch, session_patch, _cls = _patch_rest(
            _rest_payload(token_auth="false")
        )
        with rest_patch, session_patch:
            await flow.async_step_user({CONF_HOST: "192.168.1.31"})
        assert flow._data[CONF_PORT] == 8001

    @pytest.mark.asyncio
    async def test_unreachable_host_shows_cannot_connect(self) -> None:
        flow = _build_flow()
        rest_patch, session_patch, _cls = _patch_rest(OSError("no route"))
        with rest_patch, session_patch:
            result = await flow.async_step_user({CONF_HOST: "192.168.1.99"})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        assert result["errors"] == {"base": "cannot_connect"}

    @pytest.mark.asyncio
    async def test_duplicate_uuid_aborts(self) -> None:
        flow = _build_flow()
        flow.hass.config_entries.async_entry_for_domain_unique_id.return_value = (
            MagicMock()
        )
        rest_patch, session_patch, _cls = _patch_rest(_rest_payload())
        with rest_patch, session_patch, pytest.raises(AbortFlow) as err:
            await flow.async_step_user({CONF_HOST: "192.168.1.30"})
        assert err.value.reason == "already_configured"

    @pytest.mark.asyncio
    async def test_tv_already_set_up_under_a_smartthings_id_aborts(self) -> None:
        """A v3.3-v3.6 entry is keyed on its SmartThings id, not the uuid."""
        old = MagicMock()
        old.data = {
            CONF_HOST: "192.168.1.77",
            CONF_MAC: TV_MAC,
            CONF_SMARTTHINGS_DEVICE_ID: ST_DEVICE_ID,
        }
        flow = _build_flow(existing=[old])
        rest_patch, session_patch, _cls = _patch_rest(_rest_payload())
        with rest_patch, session_patch, pytest.raises(AbortFlow) as err:
            await flow.async_step_user({CONF_HOST: "192.168.1.30"})
        assert err.value.reason == "already_configured"


class TestIpControlStep:
    @staticmethod
    async def _at_pairing_step() -> SamsungFrameArtConfigFlow:
        flow = _build_flow()
        rest_patch, session_patch, _cls = _patch_rest(_rest_payload())
        with rest_patch, session_patch:
            await flow.async_step_user({CONF_HOST: "192.168.1.30"})
        return flow

    @pytest.mark.asyncio
    async def test_pairing_stores_the_token(self) -> None:
        flow = await self._at_pairing_step()
        pairing, client = _patch_pairing(FAKE_TOKEN)
        with pairing, patch(
            "samsung_frame_art_v2.config_flow.async_get_clientsession",
            MagicMock(),
        ):
            _real_tasks(flow)
            result = await _drive_progress(flow, await flow.async_step_ip_control({}))
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["version"] == 2
        assert result["data"][CONF_IP_CONTROL_TOKEN] == FAKE_TOKEN
        assert result["data"][CONF_TV_UUID] == TV_UUID
        client.async_create_access_token.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skip_creates_the_entry_without_a_token(self) -> None:
        flow = await self._at_pairing_step()
        pairing, client = _patch_pairing(FAKE_TOKEN)
        with pairing:
            result = await flow.async_step_ip_control({"skip_ip_control": True})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert CONF_IP_CONTROL_TOKEN not in result["data"]
        client.async_create_access_token.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "key"),
        [
            (IPControlUnreachable("timeout"), "ip_control_timeout"),
            (IPControlCommandFailed("denied"), "ip_control_failed"),
        ],
    )
    async def test_failed_pairing_shows_the_form_again(self, error, key) -> None:
        flow = await self._at_pairing_step()
        pairing, _client = _patch_pairing(error)
        with pairing, patch(
            "samsung_frame_art_v2.config_flow.async_get_clientsession",
            MagicMock(),
        ):
            _real_tasks(flow)
            result = await _drive_progress(flow, await flow.async_step_ip_control({}))
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "ip_control"
        assert result["errors"] == {"base": key}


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
        # A v3.3-v3.6 entry keeps its SmartThings device id as its identity
        # root, and gets no tv_uuid that could re-root it.
        assert data[CONF_SMARTTHINGS_DEVICE_ID] == ST_DEVICE_ID
        assert CONF_TV_UUID not in data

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

    @pytest.mark.asyncio
    async def test_init_is_a_menu_with_settings_and_pairing(self) -> None:
        flow = SamsungFrameArtOptionsFlow()
        result = await flow.async_step_init()
        assert result["type"] is FlowResultType.MENU
        assert result["menu_options"] == ["settings", "pair_ip_control"]

    @pytest.mark.asyncio
    async def test_settings_keep_the_v36_source_syntax_and_ip_inputs(self) -> None:
        flow = SamsungFrameArtOptionsFlow()
        entry = MagicMock(options={})
        with patch.object(
            SamsungFrameArtOptionsFlow, "config_entry", entry, create=True
        ):
            result = await flow.async_step_settings(
                {
                    "update_interval": 30,
                    "source_list_text": (
                        "Matrix=HDMI2\nPC=NOOP\n"
                        "Apple TV=KEY_SOURCE+2000+KEY_LEFT*10+KEY_RIGHT*5+KEY_ENTER"
                    ),
                    "local_power_polling": True,
                }
            )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"]["source_list"] == {
            "Matrix": "HDMI2",
            "PC": "NOOP",
            "Apple TV": "KEY_SOURCE+2000+KEY_LEFT*10+KEY_RIGHT*5+KEY_ENTER",
            "Art Mode": "ART_MODE",
        }

    @pytest.mark.asyncio
    async def test_pair_ip_control_writes_the_token_into_entry_data(self) -> None:
        flow = SamsungFrameArtOptionsFlow()
        flow.hass = MagicMock()
        entry = MagicMock(options={})
        entry.data = {CONF_HOST: "192.168.1.30", CONF_IP_CONTROL_TOKEN: "old"}
        pairing, _client = _patch_pairing(FAKE_TOKEN)
        with pairing, patch(
            "samsung_frame_art_v2.config_flow.async_get_clientsession",
            MagicMock(),
        ), patch.object(
            SamsungFrameArtOptionsFlow, "config_entry", entry, create=True
        ):
            _real_tasks(flow)
            form = await flow.async_step_pair_ip_control()
            result = await _drive_progress(
                flow, await flow.async_step_pair_ip_control({})
            )
        assert form["type"] is FlowResultType.FORM
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "ip_control_paired"
        data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert data[CONF_IP_CONTROL_TOKEN] == FAKE_TOKEN
        assert data[CONF_HOST] == "192.168.1.30"

    @pytest.mark.asyncio
    async def test_pair_ip_control_failure_keeps_the_old_token(self) -> None:
        flow = SamsungFrameArtOptionsFlow()
        flow.hass = MagicMock()
        entry = MagicMock(options={})
        entry.data = {CONF_HOST: "192.168.1.30", CONF_IP_CONTROL_TOKEN: "old"}
        pairing, _client = _patch_pairing(IPControlUnreachable("timeout"))
        with pairing, patch(
            "samsung_frame_art_v2.config_flow.async_get_clientsession",
            MagicMock(),
        ), patch.object(
            SamsungFrameArtOptionsFlow, "config_entry", entry, create=True
        ):
            _real_tasks(flow)
            result = await _drive_progress(
                flow, await flow.async_step_pair_ip_control({})
            )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "ip_control_timeout"}
        flow.hass.config_entries.async_update_entry.assert_not_called()
