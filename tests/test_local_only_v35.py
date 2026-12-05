"""v3.5 local-only mode: running without SmartThings.

Covers the setup fallback, the REST PowerState evidence source, the held
KEY_POWER power-off, subnet-broadcast Wake-on-LAN, and the reload back onto
SmartThings once an account that owns the TV loads again.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryNotReady

from samsung_frame_art_v2.const import (
    POWER_SOURCE_CACHED,
    POWER_SOURCE_LOCAL,
    TVState,
    WOL_PACKET_REPEATS,
)
from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator
from samsung_frame_art_v2.core.state_machine import TVPowerState

from .conftest import build_entry, build_hass


def _local_coordinator(*, polling: bool = True) -> SamsungFrameCoordinator:
    entry = build_entry()
    entry.options = {"local_power_polling": polling}
    coordinator = SamsungFrameCoordinator(
        build_hass(), entry, st_data=None, st_entry_id=None
    )
    coordinator._async_discover_mac = AsyncMock()
    coordinator._art_api = None
    ws = MagicMock()
    ws.is_connected = False
    ws.remote_connected = False
    ws.connect_in_progress = False
    ws.disconnect = AsyncMock()
    ws.connect = AsyncMock(return_value=False)
    coordinator._ws_manager = ws
    return coordinator


def _reads(coordinator, *values) -> AsyncMock:
    reader = AsyncMock(side_effect=list(values))
    coordinator._async_read_local_power_state = reader
    return reader


def _force(coordinator, state: TVPowerState) -> None:
    coordinator._state_machine.force_state(state, source="test")


class TestModeSelection:
    def test_no_smartthings_data_is_local_only(self) -> None:
        coordinator = _local_coordinator()
        assert coordinator.local_only is True
        assert coordinator.smartthings_enabled is False
        assert coordinator.local_power_polling is True
        assert coordinator._st_client is None

    def test_polling_option_off(self) -> None:
        assert _local_coordinator(polling=False).local_power_polling is False


class TestSetupFallback:
    @staticmethod
    def _hass():
        hass = build_hass()
        hass.data = {}
        hass.config_entries.async_entries.return_value = []
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        hass.config_entries.async_update_entry = MagicMock()
        return hass

    @pytest.mark.asyncio
    async def test_unavailable_smartthings_sets_up_local_only(self) -> None:
        from samsung_frame_art_v2 import async_setup_entry

        hass = self._hass()
        with patch(
            "samsung_frame_art_v2._get_smartthings_data",
            return_value=(None, None, False),
        ), patch("samsung_frame_art_v2.SamsungFrameCoordinator") as cls:
            cls.return_value.async_config_entry_first_refresh = AsyncMock()
            assert await async_setup_entry(hass, build_entry()) is True

        args = cls.call_args.args
        assert args[2] is None and args[3] is None
        hass.config_entries.async_update_entry.assert_not_called()

    @pytest.mark.asyncio
    async def test_entry_without_smartthings_id_sets_up(self) -> None:
        from samsung_frame_art_v2 import async_setup_entry

        hass = self._hass()
        entry = build_entry()
        entry.data = {k: v for k, v in entry.data.items() if k != "smartthings_entry_id"}
        with patch("samsung_frame_art_v2.SamsungFrameCoordinator") as cls:
            cls.return_value.async_config_entry_first_refresh = AsyncMock()
            assert await async_setup_entry(hass, entry) is True

    @pytest.mark.asyncio
    async def test_smartthings_mid_setup_is_waited_for(self) -> None:
        from samsung_frame_art_v2 import async_setup_entry

        hass = self._hass()
        hass.config_entries.async_entries.return_value = [
            MagicMock(state=ConfigEntryState.SETUP_IN_PROGRESS)
        ]
        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(hass, build_entry())

    @pytest.mark.asyncio
    async def test_smartthings_in_retry_is_not_waited_for(self) -> None:
        """SETUP_RETRY can last forever (cloud down) — the old hang."""
        from samsung_frame_art_v2 import async_setup_entry

        hass = self._hass()
        hass.config_entries.async_entries.return_value = [
            MagicMock(state=ConfigEntryState.SETUP_RETRY)
        ]
        with patch(
            "samsung_frame_art_v2._get_smartthings_data",
            return_value=(None, None, False),
        ), patch("samsung_frame_art_v2.SamsungFrameCoordinator") as cls:
            cls.return_value.async_config_entry_first_refresh = AsyncMock()
            assert await async_setup_entry(hass, build_entry()) is True


class TestLocalPowerEvidence:
    @pytest.mark.asyncio
    async def test_on_from_unknown_is_on(self) -> None:
        coordinator = _local_coordinator()
        _reads(coordinator, "on")
        poll = await coordinator._async_poll_local_power()
        assert coordinator.tv_state == TVState.ON
        assert poll.state == TVState.ON and poll.established
        assert coordinator.power_source_of_truth == POWER_SOURCE_LOCAL

    @pytest.mark.asyncio
    async def test_on_holds_art_mode(self) -> None:
        """A Frame in art mode also reports PowerState 'on'."""
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)
        _reads(coordinator, "on")
        poll = await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        assert poll.state == TVState.ON and poll.established

    @pytest.mark.asyncio
    async def test_standby_is_off(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ON)
        _reads(coordinator, "standby")
        poll = await coordinator._async_poll_local_power()
        assert coordinator.tv_state == TVState.OFF
        assert poll.state == TVState.OFF and poll.established

    @pytest.mark.asyncio
    async def test_one_silent_poll_is_not_off(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)
        _reads(coordinator, None, None)
        poll = await coordinator._async_poll_local_power()
        assert poll.state is None
        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        poll = await coordinator._async_poll_local_power()
        assert poll.state == TVState.OFF
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_an_answer_resets_the_silence_count(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ON)
        _reads(coordinator, None, "on", None)
        for _ in range(3):
            await coordinator._async_poll_local_power()
        assert coordinator.tv_state == TVState.ON

    @pytest.mark.asyncio
    async def test_silence_next_to_a_live_session_is_noise(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)
        coordinator._ws_manager.is_connected = True
        _reads(coordinator, None, None, None)
        for _ in range(3):
            assert (await coordinator._async_poll_local_power()).state is None
        assert coordinator._state_machine.state == TVPowerState.ART_MODE

    @pytest.mark.asyncio
    async def test_dark_read_does_not_cancel_a_wake(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.POWERING_ON)
        _reads(coordinator, "standby", None, None)
        for _ in range(3):
            await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_on_read_does_not_cancel_a_power_off(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ON)
        _force(coordinator, TVPowerState.POWERING_OFF)
        _reads(coordinator, "on", "standby")
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.POWERING_OFF
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.OFF

    @pytest.mark.asyncio
    async def test_on_does_not_resolve_an_art_transition(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)
        _force(coordinator, TVPowerState.EXITING_ART_MODE)
        _reads(coordinator, "on")
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.EXITING_ART_MODE


class TestLocalUpdatePath:
    @pytest.mark.asyncio
    async def test_on_read_authorizes_a_session(self) -> None:
        coordinator = _local_coordinator()
        _reads(coordinator, "on")
        await coordinator._async_update_data()
        coordinator._ws_manager.connect.assert_awaited_once()
        assert coordinator.tv_state == TVState.ON

    @pytest.mark.asyncio
    async def test_off_read_opens_nothing(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ON)
        _reads(coordinator, "standby")
        data = await coordinator._async_update_data()
        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF
        assert data is not None

    @pytest.mark.asyncio
    async def test_one_silent_read_is_not_unavailable(self) -> None:
        """HA drops service calls to unavailable entities (lost a turn_on)."""
        coordinator = _local_coordinator()
        _reads(coordinator, None)
        data = await coordinator._async_update_data()
        assert data is not None
        assert coordinator.power_source_of_truth == POWER_SOURCE_CACHED

    @pytest.mark.asyncio
    async def test_polling_off_reads_nothing_and_stays_available(self) -> None:
        coordinator = _local_coordinator(polling=False)
        reader = _reads(coordinator)
        for _ in range(20):
            data = await coordinator._async_update_data()
        assert data is not None
        reader.assert_not_awaited()
        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.power_source_of_truth == POWER_SOURCE_CACHED
        assert coordinator._no_evidence_issue_active is False


    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("art_status", "expected"),
        [("off", TVPowerState.ON), ("on", TVPowerState.ART_MODE)],
    )
    async def test_art_channel_decides_art_vs_input(self, art_status, expected) -> None:
        """Art -> TV input switched on the physical remote must be seen."""
        from samsung_frame_art_v2.api.art_mode import ArtModeData

        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)
        coordinator._ws_manager.is_connected = True
        coordinator._art_api = MagicMock()
        coordinator._art_api.fetch_all = AsyncMock(
            return_value=ArtModeData(art_mode_status=art_status)
        )
        _reads(coordinator, "on")
        await coordinator._async_update_data()
        assert coordinator._state_machine.state == expected


class TestLocalPowerOff:
    @staticmethod
    def _armed(state, *reads):
        coordinator = _local_coordinator()
        _force(coordinator, state)
        ws = coordinator._ws_manager
        ws.remote_connected = True
        ws.press_key = AsyncMock(return_value=True)
        ws.release_key = AsyncMock(return_value=True)
        ws.send_key = AsyncMock(return_value=True)
        _reads(coordinator, *reads)
        return coordinator, ws

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [TVPowerState.ON, TVPowerState.ART_MODE])
    async def test_holds_until_standby_and_never_releases(self, state) -> None:
        """A release reaching a TV already in standby turns it back on."""
        # 3 reads drive the hold; the 4th is the post-command refresh.
        coordinator, ws = self._armed(state, "on", "on", "standby", "standby")
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            await coordinator.async_power_off()

        ws.press_key.assert_awaited_once_with("KEY_POWER")
        ws.release_key.assert_not_awaited()
        ws.send_key.assert_not_awaited()
        ws.disconnect.assert_awaited()
        assert coordinator._async_read_local_power_state.await_count == 4
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_silence_also_ends_the_hold(self) -> None:
        coordinator, ws = self._armed(TVPowerState.ART_MODE, None)
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            await coordinator.async_power_off()
        ws.release_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_hold_that_never_lands_is_released_and_fails(self) -> None:
        coordinator, ws = self._armed(TVPowerState.ON, *(["on"] * 100))
        clock = iter(range(0, 10_000))
        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()
        ), patch(
            "samsung_frame_art_v2.coordinator.time.monotonic",
            side_effect=lambda: float(next(clock)),
        ):
            with pytest.raises(Exception):
                await coordinator.async_power_off()
        ws.release_key.assert_awaited_once_with("KEY_POWER")
        # No click fallback: from ON a click only toggles into art mode.
        ws.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_never_holds_against_an_unknown_panel(self) -> None:
        coordinator, ws = self._armed(TVPowerState.STANDBY)
        with pytest.raises(Exception):
            await coordinator.async_power_off()
        ws.press_key.assert_not_awaited()


class TestWakeOnLan:
    @pytest.mark.asyncio
    async def test_subnet_broadcast_of_the_tvs_network(self) -> None:
        coordinator = _local_coordinator()
        adapters = [
            {"ipv4": [{"address": "10.0.0.5", "network_prefix": 24}]},
            {"ipv4": [{"address": "192.168.1.20", "network_prefix": 24}]},
        ]
        with patch(
            "homeassistant.components.network.async_get_adapters",
            AsyncMock(return_value=adapters),
        ):
            assert await coordinator._async_wol_broadcasts() == ["192.168.1.255"]

    @pytest.mark.asyncio
    async def test_no_adapter_on_the_tvs_network(self) -> None:
        coordinator = _local_coordinator()
        with patch(
            "homeassistant.components.network.async_get_adapters",
            AsyncMock(return_value=[{"ipv4": [{"address": "10.0.0.5", "network_prefix": 24}]}]),
        ):
            assert await coordinator._async_wol_broadcasts() == []

    def test_send_wol_targets_the_broadcast(self) -> None:
        coordinator = _local_coordinator()
        with patch("samsung_frame_art_v2.coordinator.wakeonlan") as wol, patch(
            "samsung_frame_art_v2.coordinator.time.sleep"
        ):
            coordinator._send_wol(["192.168.1.255"])
        targets = [c.kwargs.get("ip_address") for c in wol.send_magic_packet.call_args_list]
        assert targets == [None, "192.168.1.255", "192.168.1.100"] * WOL_PACKET_REPEATS

    @pytest.mark.asyncio
    async def test_dark_read_mid_wake_resends(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.POWERING_ON)
        coordinator._async_wol_broadcasts = AsyncMock(return_value=["192.168.1.255"])
        _reads(coordinator, "standby")
        await coordinator._async_poll_local_power()
        coordinator.hass.async_add_executor_job.assert_awaited_once_with(
            coordinator._send_wol, ["192.168.1.255"]
        )
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_power_on_wakes_with_the_broadcast(self) -> None:
        coordinator = _local_coordinator()
        coordinator._async_wol_broadcasts = AsyncMock(return_value=["192.168.1.255"])
        await coordinator.async_power_on()
        coordinator.hass.async_add_executor_job.assert_awaited_once_with(
            coordinator._send_wol, ["192.168.1.255"]
        )
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON


class TestRebindOntoSmartThings:
    @staticmethod
    def _owner(devices: dict, *, loaded: bool = True):
        owner = MagicMock()
        owner.entry_id = "st-new"
        owner.title = "My home"
        owner.state = ConfigEntryState.LOADED if loaded else ConfigEntryState.SETUP_ERROR
        owner.runtime_data = MagicMock(devices=devices)
        return owner

    def test_reloads_once_when_an_owning_account_loads(self) -> None:
        coordinator = _local_coordinator()
        coordinator.hass.async_create_task = MagicMock()
        coordinator.hass.config_entries.async_entries.return_value = [
            self._owner({"device-1": object()})
        ]
        coordinator._check_st_entry_binding()
        coordinator._check_st_entry_binding()
        coordinator.hass.async_create_task.assert_called_once()
        coordinator.hass.config_entries.async_reload.assert_called_once_with("entry-1")

    @pytest.mark.parametrize(
        "owner_kwargs",
        [
            {"devices": {"someone-elses-tv": object()}},
            {"devices": {"device-1": object()}, "loaded": False},
        ],
    )
    def test_no_reload_without_a_usable_owner(self, owner_kwargs) -> None:
        coordinator = _local_coordinator()
        coordinator.hass.async_create_task = MagicMock()
        coordinator.hass.config_entries.async_entries.return_value = [
            self._owner(**owner_kwargs)
        ]
        coordinator._check_st_entry_binding()
        coordinator.hass.async_create_task.assert_not_called()


class TestPressReleaseKey:
    @pytest.mark.asyncio
    async def test_press_and_release_commands(self) -> None:
        from samsung_frame_art_v2.api.websocket import WebSocketConfig, WebSocketManager

        manager = WebSocketManager(MagicMock(), WebSocketConfig(host="127.0.0.1"))
        manager._remote_transport_ready = MagicMock(return_value=True)
        sent = []

        async def _send(command, what):
            sent.append((command.params["Cmd"], command.params["DataOfCmd"]))
            return True

        manager._send_remote_command = _send
        assert await manager.press_key("KEY_POWER") is True
        assert await manager.release_key("KEY_POWER") is True
        assert sent == [("Press", "KEY_POWER"), ("Release", "KEY_POWER")]

    @pytest.mark.asyncio
    async def test_not_connected_sends_nothing(self) -> None:
        from samsung_frame_art_v2.api.websocket import WebSocketConfig, WebSocketManager

        manager = WebSocketManager(MagicMock(), WebSocketConfig(host="127.0.0.1"))
        manager._remote_transport_ready = MagicMock(return_value=False)
        manager._send_remote_command = AsyncMock()
        assert await manager.press_key("KEY_POWER") is False
        manager._send_remote_command.assert_not_awaited()


class TestSourceKeySequences:
    """v3.6: switch inputs by driving the source bar."""

    def test_parse(self) -> None:
        steps = SamsungFrameCoordinator.parse_key_sequence(
            "KEY_SOURCE+2000+KEY_LEFT*3+key_right*2+KEY_ENTER"
        )
        assert steps == [
            "KEY_SOURCE", 2.0, "KEY_LEFT", "KEY_LEFT", "KEY_LEFT",
            "KEY_RIGHT", "KEY_RIGHT", "KEY_ENTER",
        ]

    def test_single_key_is_a_sequence_of_one(self) -> None:
        assert SamsungFrameCoordinator.parse_key_sequence("KEY_HDMI1") == ["KEY_HDMI1"]

    @pytest.mark.parametrize(
        "spec",
        ["KEY_SOURCE++KEY_ENTER", "KEY_LEFT*0", "LEFT*3", "KEY_LEFT*x",
         "KEY_LEFT*99", "KEY_A; rm"],
    )
    def test_rejects_garbage(self, spec) -> None:
        with pytest.raises(ValueError):
            SamsungFrameCoordinator.parse_key_sequence(spec)

    @staticmethod
    def _coordinator(source_list: dict):
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ON)
        coordinator._default_source_list = source_list
        ws = coordinator._ws_manager
        ws.remote_connected = True
        ws.send_key = AsyncMock(return_value=True)
        return coordinator, ws

    @pytest.mark.asyncio
    async def test_select_source_sends_the_sequence_in_order(self) -> None:
        coordinator, ws = self._coordinator(
            {"Matrix": "KEY_SOURCE+2000+KEY_LEFT*2+KEY_RIGHT+KEY_ENTER"}
        )
        sleep = AsyncMock()
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", sleep):
            await coordinator.async_select_source("Matrix")
        assert [c.args[0] for c in ws.send_key.await_args_list] == [
            "KEY_SOURCE", "KEY_LEFT", "KEY_LEFT", "KEY_RIGHT", "KEY_ENTER",
        ]
        assert 2.0 in [c.args[0] for c in sleep.await_args_list]
        assert coordinator.current_source == "Matrix"

    @pytest.mark.asyncio
    async def test_noop_sends_nothing(self) -> None:
        coordinator, ws = self._coordinator({"PC": "NOOP"})
        await coordinator.async_select_source("PC")
        ws.send_key.assert_not_awaited()
        assert coordinator.current_source == "PC"

    @pytest.mark.asyncio
    async def test_a_failed_key_fails_the_switch(self) -> None:
        from samsung_frame_art_v2.core.errors import CommandError

        coordinator, ws = self._coordinator({"Matrix": "KEY_SOURCE+KEY_ENTER"})
        ws.send_key = AsyncMock(side_effect=[True, False])
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            with pytest.raises(CommandError):
                await coordinator.async_select_source("Matrix")
        assert coordinator.current_source != "Matrix"

    @pytest.mark.asyncio
    async def test_bad_spec_sends_nothing(self) -> None:
        from samsung_frame_art_v2.core.errors import CommandError

        coordinator, ws = self._coordinator({"Matrix": "KEY_SOURCE+KEY_LEFT*0"})
        with pytest.raises(CommandError):
            await coordinator.async_select_source("Matrix")
        ws.send_key.assert_not_awaited()
