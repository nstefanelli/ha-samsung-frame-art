"""v3.7: Samsung IP Control (port 1516) client and its coordinator wiring.

Covers the client's error mapping (incl. the bare `-32700` a stale token
gets), token hygiene, the art -> input select_source flow, power on/off
precedence and fallbacks, the current-source reverse map, and the transport
invariant that port 1516 is only polled right after REST said `on`.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

import pytest

from samsung_frame_art_v2.api.ip_control import (
    IPControlClient,
    IPControlCommandFailed,
    IPControlError,
    IPControlMethodUnavailable,
    IPControlUnauthorized,
    IPControlUnreachable,
    is_ip_control_input,
    parse_response,
)
from samsung_frame_art_v2.const import TVState
from samsung_frame_art_v2.core.errors import CommandError
from samsung_frame_art_v2.core.state_machine import StateEvent, TVPowerState

from .conftest import build_coordinator

FAKE_TOKEN = "fake-token-0123456789"


# =========================================================================
# Client
# =========================================================================


class _Response:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class _Session:
    """Records every POST and answers from a queue."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.in_flight = 0
        self.max_in_flight = 0

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        answer = self.answers.pop(0)
        session = self

        class _Ctx:
            async def __aenter__(self_inner):
                session.in_flight += 1
                session.max_in_flight = max(session.max_in_flight, session.in_flight)
                await asyncio.sleep(0)
                if isinstance(answer, BaseException):
                    session.in_flight -= 1
                    raise answer
                return answer

            async def __aexit__(self_inner, *exc):
                session.in_flight -= 1
                return None

        return _Ctx()


def _ok(result) -> _Response:
    return _Response(200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}))


class TestParseResponse:
    def test_result_is_returned(self) -> None:
        assert parse_response({"jsonrpc": "2.0", "result": {"power": "powerOn"}}) == {
            "power": "powerOn"
        }

    def test_bare_parse_error_is_unauthorized(self) -> None:
        """What the TV answers a missing/stale token: no JSON-RPC envelope."""
        with pytest.raises(IPControlUnauthorized):
            parse_response({"code": -32700, "message": "Parse error"})

    def test_enveloped_unauthorized_code(self) -> None:
        with pytest.raises(IPControlUnauthorized):
            parse_response(
                {"jsonrpc": "2.0", "error": {"code": -32010, "message": "x"}}
            )

    def test_method_not_found_is_unavailable(self) -> None:
        with pytest.raises(IPControlMethodUnavailable):
            parse_response(
                {
                    "jsonrpc": "2.0",
                    "error": {"code": -32601, "message": "Method not found"},
                }
            )

    def test_server_error_is_command_failed(self) -> None:
        with pytest.raises(IPControlCommandFailed) as err:
            parse_response(
                {
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32002,
                        "message": "Server error",
                        "data": "Failed",
                    },
                }
            )
        assert "Failed" in str(err.value)

    def test_other_codes_are_generic_errors(self) -> None:
        with pytest.raises(IPControlError) as err:
            parse_response({"jsonrpc": "2.0", "error": {"code": -1, "message": "?"}})
        assert type(err.value) is IPControlError

    def test_non_dict_is_an_error(self) -> None:
        with pytest.raises(IPControlError):
            parse_response(["nope"])

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("HDMI1", True), ("hdmi4", True), (" TV ", True), ("HDMI5", True),
         ("KEY_HDMI1", False), ("NOOP", False), ("", False), (None, False)],
    )
    def test_input_names(self, value, expected) -> None:
        assert is_ip_control_input(value) is expected


class TestClient:
    @pytest.mark.asyncio
    async def test_request_shape(self) -> None:
        session = _Session(_ok({"artMode": "artModeOn"}))
        client = IPControlClient(session, "192.168.1.100", FAKE_TOKEN)

        assert await client.get_art_mode() is True

        call = session.calls[0]
        assert call["url"] == "https://192.168.1.100:1516/"
        # Without Accept the TV answers HTTP 400 with an empty body.
        assert call["headers"]["Accept"] == "application/json"
        assert call["headers"]["Connection"] == "close"
        assert call["ssl"] is not None
        body = json.loads(call["data"])
        assert body["jsonrpc"] == "2.0"
        assert body["method"] == "artModeControl"
        # Omitting the value param is a read.
        assert body["params"] == {"AccessToken": FAKE_TOKEN}

    @pytest.mark.asyncio
    async def test_set_carries_the_value_and_the_token(self) -> None:
        session = _Session(_ok({}))
        client = IPControlClient(session, "192.168.1.100", FAKE_TOKEN)
        await client.set_input("hdmi2")
        body = json.loads(session.calls[0]["data"])
        assert body["method"] == "inputSourceControl"
        assert body["params"] == {"inputSource": "hdmi2", "AccessToken": FAKE_TOKEN}

    @pytest.mark.asyncio
    async def test_unpaired_client_sends_nothing(self) -> None:
        session = _Session()
        client = IPControlClient(session, "192.168.1.100")
        with pytest.raises(IPControlUnauthorized):
            await client.get_power()
        assert session.calls == []

    @pytest.mark.asyncio
    async def test_stale_token_answer_maps_to_unauthorized(self) -> None:
        session = _Session(
            _Response(200, json.dumps({"code": -32700, "message": "Parse error"}))
        )
        client = IPControlClient(session, "192.168.1.100", FAKE_TOKEN)
        with pytest.raises(IPControlUnauthorized) as err:
            await client.get_power()
        assert FAKE_TOKEN not in str(err.value)

    @pytest.mark.asyncio
    async def test_no_answer_is_unreachable(self) -> None:
        session = _Session(asyncio.TimeoutError())
        client = IPControlClient(session, "192.168.1.100", FAKE_TOKEN)
        with pytest.raises(IPControlUnreachable) as err:
            await client.set_power(False)
        assert FAKE_TOKEN not in str(err.value)

    @pytest.mark.asyncio
    async def test_http_400_is_an_error(self) -> None:
        session = _Session(_Response(400, ""))
        client = IPControlClient(session, "192.168.1.100", FAKE_TOKEN)
        with pytest.raises(IPControlError):
            await client.get_volume()

    @pytest.mark.asyncio
    async def test_pairing_returns_and_adopts_the_token(self) -> None:
        session = _Session(_ok({"AccessToken": FAKE_TOKEN}))
        client = IPControlClient(session, "192.168.1.100")
        assert await client.async_create_access_token() == FAKE_TOKEN
        body = json.loads(session.calls[0]["data"])
        assert body["method"] == "createAccessToken"
        assert body["params"] == {}
        # Pairing waits for a human at the TV.
        assert session.calls[0]["timeout"].total >= 60
        assert client.paired is True

    @pytest.mark.asyncio
    async def test_pairing_without_a_token_fails(self) -> None:
        session = _Session(_ok({}))
        client = IPControlClient(session, "192.168.1.100")
        with pytest.raises(IPControlError):
            await client.async_create_access_token()
        assert client.paired is False

    def test_repr_never_shows_the_token(self) -> None:
        client = IPControlClient(MagicMock(), "192.168.1.100", FAKE_TOKEN)
        assert FAKE_TOKEN not in repr(client)

    @pytest.mark.asyncio
    async def test_token_never_logged(self, caplog) -> None:
        caplog.set_level("DEBUG")
        session = _Session(_ok({"power": "powerOn"}))
        client = IPControlClient(session, "192.168.1.100", FAKE_TOKEN)
        await client.get_power()
        assert FAKE_TOKEN not in caplog.text

    @pytest.mark.asyncio
    async def test_one_request_in_flight_per_tv(self) -> None:
        session = _Session(_ok({"mute": "muteOn"}), _ok({"volume": 12}))
        client = IPControlClient(session, "192.168.1.100", FAKE_TOKEN)
        muted, volume = await asyncio.gather(client.get_mute(), client.get_volume())
        assert muted is True and volume == 12
        assert session.max_in_flight == 1

    @pytest.mark.asyncio
    async def test_tv_states(self) -> None:
        states = {
            "speakerSelect": "TV Speaker", "volume": 9, "mute": "muteOff",
            "pictureSize": "16:9", "pictureMode": "Ambient",
            "soundMode": "Standard", "inputSource": "HDMI2",
        }
        client = IPControlClient(_Session(_ok(states)), "192.168.1.100", FAKE_TOKEN)
        assert await client.get_tv_states() == states


class TestDiagnosticsRedaction:
    @pytest.mark.asyncio
    async def test_token_is_redacted(self) -> None:
        from samsung_frame_art_v2.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        hass = MagicMock()
        hass.data = {}
        entry = MagicMock()
        entry.entry_id = "entry-1"
        entry.version = 2
        entry.domain = "samsung_frame_art_v2"
        entry.title = "Frame"
        entry.data = {
            "host": "192.168.1.100",
            "ip_control_token": FAKE_TOKEN,
            "tv_uuid": "0a1b2c3d-0000-1111-2222-333344445555",
        }
        entry.options = {}
        result = await async_get_config_entry_diagnostics(hass, entry)
        assert FAKE_TOKEN not in json.dumps(result, default=str)
        assert result["config_entry"]["data"]["ip_control_token"] == "**REDACTED**"


# =========================================================================
# Coordinator wiring
# =========================================================================


def _client() -> MagicMock:
    client = MagicMock()
    for name in ("set_power", "set_art_mode", "set_input", "set_mute",
                 "set_volume", "get_art_mode", "get_tv_states"):
        setattr(client, name, AsyncMock())
    client.get_art_mode = AsyncMock(return_value=False)
    client.get_tv_states = AsyncMock(
        return_value={"inputSource": "HDMI2", "volume": 11, "mute": "muteOff"}
    )
    # v3.7.5 verifies a switch by reading it back: behave like the TV and
    # report whatever input was last set.
    client.current_input = "HDMI2"

    async def _get_input():
        args = client.set_input.await_args
        return args.args[0] if args else client.current_input

    client.get_input = AsyncMock(side_effect=_get_input)
    return client


def _paired(state: TVPowerState | None = None, client: MagicMock | None = None):
    client = client or _client()
    coordinator = build_coordinator(ip_control=client)
    coordinator._async_read_local_power_state = AsyncMock(return_value=None)
    coordinator._async_discover_mac = AsyncMock()
    coordinator._art_api = None
    coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
    coordinator.async_request_refresh = AsyncMock()
    ws = MagicMock()
    ws.is_connected = False
    ws.remote_connected = False
    ws.connect_in_progress = False
    ws.connect = AsyncMock(return_value=False)
    ws.disconnect = AsyncMock()
    ws.send_key = AsyncMock(return_value=True)
    ws.press_key = AsyncMock(return_value=True)
    ws.release_key = AsyncMock(return_value=True)
    coordinator._ws_manager = ws
    if state is not None:
        coordinator._state_machine.force_state(state, source="test")
    return coordinator, client, ws


class TestSelectSource:
    @pytest.mark.asyncio
    async def test_art_mode_is_left_then_the_input_retried(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.ART_MODE)
        coordinator._default_source_list = {"Art Mode": "ART_MODE", "Matrix": "HDMI2"}
        client.set_input = AsyncMock(
            side_effect=[
                IPControlMethodUnavailable("Method not found"),
                IPControlMethodUnavailable("Method not found"),
                None,
            ]
        )
        sleep = AsyncMock()
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", sleep):
            await coordinator.async_select_source("Matrix")

        client.set_art_mode.assert_awaited_once_with(False)
        assert client.set_input.await_count == 3
        client.set_input.assert_awaited_with("HDMI2")
        assert 0.5 in [c.args[0] for c in sleep.await_args_list]
        ws.send_key.assert_not_awaited()
        assert coordinator._current_source == "Matrix"

    @pytest.mark.asyncio
    async def test_unnoticed_art_mode_is_left_on_the_first_refusal(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"HDMI 1": "HDMI1"}
        client.set_input = AsyncMock(
            side_effect=[IPControlMethodUnavailable("Method not found"), None]
        )
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            await coordinator.async_select_source("HDMI 1")
        client.set_art_mode.assert_awaited_once_with(False)

    @pytest.mark.asyncio
    async def test_retry_gives_up(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ART_MODE)
        coordinator._default_source_list = {"HDMI 1": "HDMI1"}
        client.set_input = AsyncMock(
            side_effect=IPControlMethodUnavailable("Method not found")
        )
        clock = iter(float(n) for n in range(10_000))
        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()
        ), patch(
            "samsung_frame_art_v2.coordinator.time.monotonic",
            side_effect=lambda: next(clock),
        ):
            with pytest.raises(CommandError):
                await coordinator.async_select_source("HDMI 1")
        assert 2 <= client.set_input.await_count < 20

    @pytest.mark.asyncio
    async def test_unconnected_port_is_a_clear_error(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"HDMI 4": "HDMI4"}
        client.set_input = AsyncMock(
            side_effect=IPControlCommandFailed("Server error (Failed)")
        )
        with pytest.raises(CommandError, match="HDMI4"):
            await coordinator.async_select_source("HDMI 4")

    @pytest.mark.asyncio
    async def test_hdmi_value_without_a_token_fails_clearly(self) -> None:
        coordinator = build_coordinator()
        coordinator._default_source_list = {"HDMI 2": "HDMI2"}
        coordinator._ws_manager = MagicMock(send_key=AsyncMock(return_value=True))
        with pytest.raises(CommandError, match="IP Control"):
            await coordinator.async_select_source("HDMI 2")
        coordinator._ws_manager.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bare_input_name_is_accepted(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Art Mode": "ART_MODE"}
        await coordinator.async_select_source("HDMI3")
        client.set_input.assert_awaited_once_with("HDMI3")

    @pytest.mark.asyncio
    async def test_key_sequences_still_work_when_paired(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.ON)
        ws.remote_connected = True
        coordinator._default_source_list = {"Apple TV": "KEY_SOURCE+KEY_ENTER"}
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            await coordinator.async_select_source("Apple TV")
        assert [c.args[0] for c in ws.send_key.await_args_list] == [
            "KEY_SOURCE", "KEY_ENTER",
        ]
        client.set_input.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unauthorized_raises_the_repair_and_stops_using_the_token(
        self,
    ) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"HDMI 1": "HDMI1"}
        client.set_input = AsyncMock(side_effect=IPControlUnauthorized("x"))
        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_create_issue"
        ) as create_issue:
            with pytest.raises(CommandError, match="re-pair"):
                await coordinator.async_select_source("HDMI 1")
        assert create_issue.call_args.kwargs["translation_key"] == (
            "ip_control_unauthorized"
        )
        assert coordinator.ip_control_ready is False
        assert coordinator.ip_control_paired is True


class TestPowerOn:
    @pytest.mark.asyncio
    async def test_confirmed_art_panel_exits_art_over_ip_control(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.ART_MODE)
        coordinator._note_art_confirmed()
        await coordinator.async_power_on()
        client.set_art_mode.assert_awaited_once_with(False)
        client.set_power.assert_not_awaited()
        coordinator.hass.async_add_executor_job.assert_not_awaited()
        ws.send_key.assert_not_awaited()
        assert coordinator._state_machine.state == TVPowerState.EXITING_ART_MODE

    @pytest.mark.asyncio
    async def test_network_standby_gets_ip_power_on_and_wol(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.OFF)
        coordinator._last_local_power_state = "standby"
        await coordinator.async_power_on()
        client.set_power.assert_awaited_once_with(True)
        coordinator.hass.async_add_executor_job.assert_awaited_once_with(
            coordinator._send_wol, []
        )
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_silent_rest_still_tries_ip_control_then_wol(self) -> None:
        """v3.7.4: REST silent does not mean 1516 is down (2025 Frame goes
        REST-quiet for seconds after power-off with its network up). IP
        Control is tried, bounded, and WoL is still sent."""
        from samsung_frame_art_v2.api.ip_control import IPControlUnreachable

        coordinator, client, _ws = _paired(TVPowerState.OFF)
        coordinator._last_local_power_state = None
        client.set_power = AsyncMock(side_effect=IPControlUnreachable("asleep"))
        await coordinator.async_power_on()
        client.set_power.assert_awaited_once_with(True)
        coordinator.hass.async_add_executor_job.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failed_ip_power_on_still_sends_wol(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.OFF)
        coordinator._last_local_power_state = "standby"
        client.set_power = AsyncMock(side_effect=IPControlUnreachable("x"))
        await coordinator.async_power_on()
        coordinator.hass.async_add_executor_job.assert_awaited_once()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_ip_power_on_without_mac_is_enough(self) -> None:
        client = _client()
        coordinator, client, _ws = _paired(TVPowerState.OFF, client)
        coordinator._mac = None
        coordinator._last_local_power_state = "standby"
        await coordinator.async_power_on()
        client.set_power.assert_awaited_once_with(True)
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_nothing_to_send_raises(self) -> None:
        coordinator, _client_, _ws = _paired(TVPowerState.OFF)
        coordinator._ip_control = None
        coordinator._mac = None
        with pytest.raises(CommandError):
            await coordinator.async_power_on()


class TestPowerOff:
    @pytest.mark.asyncio
    async def test_ip_control_power_off_first(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.ART_MODE)
        ws.remote_connected = True
        await coordinator.async_power_off()
        client.set_power.assert_awaited_once_with(False)
        ws.press_key.assert_not_awaited()
        ws.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_falls_back_to_the_held_key(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.ON)
        ws.remote_connected = True
        client.set_power = AsyncMock(side_effect=IPControlUnreachable("x"))
        coordinator._async_read_local_power_state = AsyncMock(
            return_value="standby"
        )
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            await coordinator.async_power_off()
        ws.press_key.assert_awaited_once_with("KEY_POWER")
        ws.release_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unauthorized_falls_back_and_raises_the_repair(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.ON)
        ws.remote_connected = True
        client.set_power = AsyncMock(side_effect=IPControlUnauthorized("x"))
        coordinator._async_read_local_power_state = AsyncMock(
            return_value="standby"
        )
        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()
        ), patch(
            "samsung_frame_art_v2.coordinator.ir.async_create_issue"
        ) as create_issue:
            await coordinator.async_power_off()
        create_issue.assert_called_once()
        ws.press_key.assert_awaited_once_with("KEY_POWER")


class TestArtModeAndAudio:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("enabled", [True, False])
    async def test_art_mode_is_an_absolute_set_on_a_lit_panel(self, enabled) -> None:
        coordinator, client, ws = _paired(
            TVPowerState.ON if enabled else TVPowerState.ART_MODE
        )
        assert await coordinator.async_set_art_mode(enabled) is True
        client.set_art_mode.assert_awaited_once_with(enabled)
        ws.send_key.assert_not_awaited()
        assert coordinator._state_machine.state == (
            TVPowerState.ENTERING_ART_MODE if enabled else TVPowerState.EXITING_ART_MODE
        )

    @pytest.mark.asyncio
    async def test_art_mode_is_never_sent_to_an_unknown_panel(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.STANDBY)
        assert await coordinator.async_set_art_mode(True) is False
        client.set_art_mode.assert_not_awaited()
        ws.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_volume_and_mute(self) -> None:
        coordinator, client, ws = _paired(TVPowerState.ON)
        assert await coordinator.async_set_volume_level(33) is True
        client.set_volume.assert_awaited_once_with(33)
        assert coordinator.volume_level == 33
        await coordinator.async_set_mute(True)
        client.set_mute.assert_awaited_once_with(True)
        ws.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unpaired_volume_returns_false(self) -> None:
        coordinator = build_coordinator()
        assert await coordinator.async_set_volume_level(33) is False


class TestPolling:
    @pytest.mark.asyncio
    async def test_input_is_read_and_reverse_mapped(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {
            "Art Mode": "ART_MODE",
            "Matrix": "HDMI2",
        }
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        await coordinator._async_update_data()
        assert coordinator.current_source == "Matrix"
        assert coordinator.volume_level == 11
        assert coordinator.is_muted is False
        assert coordinator.tv_state == TVState.ON

    @pytest.mark.asyncio
    async def test_unmapped_input_is_reported_raw(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Art Mode": "ART_MODE", "PC": "NOOP"}
        client.get_tv_states = AsyncMock(return_value={"inputSource": "HDMI3"})
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        await coordinator._async_update_data()
        assert coordinator.current_source == "HDMI3"

    @pytest.mark.asyncio
    async def test_art_read_moves_the_panel_into_art_mode(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        client.get_art_mode = AsyncMock(return_value=True)
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        await coordinator._async_update_data()
        assert coordinator.tv_state == TVState.ART_MODE
        assert coordinator.art_panel_confirmed is True
        assert coordinator.current_source == "Art Mode"
        assert coordinator.power_source_of_truth == "ip_control"

    @pytest.mark.asyncio
    async def test_art_off_read_moves_the_panel_out_of_art_mode(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ART_MODE)
        coordinator._note_art_confirmed()
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        await coordinator._async_update_data()
        assert coordinator.tv_state == TVState.ON
        assert coordinator.art_panel_confirmed is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read", [None, "standby"])
    async def test_port_1516_is_never_polled_unless_rest_said_on(self, read) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._async_read_local_power_state = AsyncMock(return_value=read)
        for _ in range(3):
            await coordinator._async_update_data()
        client.get_art_mode.assert_not_awaited()
        client.get_tv_states.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_not_polled_mid_power_off(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        await coordinator._async_update_data()
        client.get_art_mode.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unauthorized_poll_raises_one_repair_then_stops(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        client.get_art_mode = AsyncMock(side_effect=IPControlUnauthorized("x"))
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_create_issue"
        ) as create_issue:
            for _ in range(3):
                await coordinator._async_update_data()
        create_issue.assert_called_once()
        assert client.get_art_mode.await_count == 1
        assert coordinator.tv_state == TVState.ON

    @pytest.mark.asyncio
    async def test_failed_reads_change_nothing(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._current_source = "PC"
        client.get_art_mode = AsyncMock(side_effect=IPControlUnreachable("x"))
        client.get_tv_states = AsyncMock(side_effect=IPControlUnreachable("x"))
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        await coordinator._async_update_data()
        assert coordinator.tv_state == TVState.ON
        assert coordinator.current_source == "PC"

    def test_unpaired_reports_the_last_selected_source(self) -> None:
        coordinator = build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._current_source = "PC"
        assert coordinator.current_source == "PC"


class TestVendoredTokenRedaction:
    """v3.7.1: the vendored samsungtvws logged the WebSocket pairing token."""

    def test_redact_tokens(self) -> None:
        from samsung_frame_art_v2.samsungtvws.helper import redact_tokens

        assert "83183558" not in redact_tokens("wss://h:8002/x?name=SEE&token=83183558")
        assert "83183558" not in redact_tokens({"data": {"token": "83183558"}})
        assert "12345678" not in redact_tokens(b'{"data":{"token":"12345678"}}')
        assert redact_tokens("no secrets") == "no secrets"

    def test_no_log_call_formats_a_raw_token(self) -> None:
        import pathlib
        import re

        root = pathlib.Path(__file__).parent.parent / "custom_components" / "samsung_frame_art_v2"
        offenders = []
        for path in root.rglob("*.py"):
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                if re.search(r"_LOG\w*\.\w+\(.*%s.*\btoken\b\)", line):
                    offenders.append(f"{path.name}:{lineno}: {line.strip()}")
        assert offenders == []


class TestStaleConnectionRetry:
    """v3.7.2: HA's shared session handed the TV's already-closed socket to
    the next request (live: artModeControl OK, then getTVStates ->
    ServerDisconnectedError). One retry on a fresh connection."""

    @staticmethod
    def _client(*answers):
        from samsung_frame_art_v2.api.ip_control import IPControlClient

        session = _Session(*answers)
        return IPControlClient(session, "192.168.1.30", token="t" * 49), session

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stale",
        [aiohttp.ServerDisconnectedError(), aiohttp.ClientOSError(104, "reset")],
    )
    async def test_retries_once_then_succeeds(self, stale) -> None:
        client, session = self._client(stale, _ok({"power": "powerOn"}))
        with patch("samsung_frame_art_v2.api.ip_control.asyncio.sleep", AsyncMock()):
            assert await client.get_power() is True
        assert len(session.calls) == 2

    @pytest.mark.asyncio
    async def test_gives_up_after_the_retry(self) -> None:
        client, session = self._client(
            aiohttp.ServerDisconnectedError(), aiohttp.ServerDisconnectedError()
        )
        with patch("samsung_frame_art_v2.api.ip_control.asyncio.sleep", AsyncMock()):
            with pytest.raises(IPControlUnreachable):
                await client.get_power()
        assert len(session.calls) == 2

    @pytest.mark.asyncio
    async def test_refused_connections_are_not_retried(self) -> None:
        """v3.7.6: never connected -> retrying only doubles the wait."""
        import os
        from aiohttp.client_reqrep import ConnectionKey

        key = ConnectionKey("192.168.1.30", 1516, True, True, None, None, None)
        refused = aiohttp.ClientConnectorError(key, OSError(111, os.strerror(111)))
        client, session = self._client(refused)
        with pytest.raises(IPControlUnreachable):
            await client.get_power()
        assert len(session.calls) == 1

    @pytest.mark.asyncio
    async def test_pairing_is_never_retried(self) -> None:
        """v3.7.6: a second createAccessToken would revoke the first token."""
        client, session = self._client(
            aiohttp.ServerDisconnectedError(), _ok({"AccessToken": "t" * 49})
        )
        with pytest.raises(IPControlUnreachable):
            await client.async_create_access_token()
        assert len(session.calls) == 1

    @pytest.mark.asyncio
    async def test_timeouts_are_not_retried(self) -> None:
        client, session = self._client(asyncio.TimeoutError())
        with pytest.raises(IPControlUnreachable):
            await client.get_power()
        assert len(session.calls) == 1


class TestInputNames:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [("HDMI1", True), ("hdmi5", True), (" HDMI9 ", True), ("TV", True),
         ("HDMI0", False), ("HDMI10", False), ("KEY_HDMI1", False),
         ("NOOP", False), ("", False), (None, False)],
    )
    def test_is_ip_control_input(self, value, expected) -> None:
        """v3.7.3: the 2025 Frame's panel port reports as HDMI5."""
        from samsung_frame_art_v2.api.ip_control import is_ip_control_input

        assert is_ip_control_input(value) is expected
