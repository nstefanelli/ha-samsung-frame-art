"""v3.7.5: input switches are verified; turn_on on a lit TV is a no-op.

Live 2026-12-05 (LS03B): an AV script's turn_on (IP powerOn + 9 WoL packets
to an already-on TV) followed 1.6 s later by select_source made the TV
answer inputSourceControl "OK" and stay on the old input.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from samsung_frame_art_v2.core.errors import CommandError
from samsung_frame_art_v2.core.state_machine import TVPowerState

from .test_ip_control_v37 import _paired


class TestTurnOnWhenAlreadyOn:
    @pytest.mark.asyncio
    async def test_is_a_no_op(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        client.get_art_mode = AsyncMock(return_value=False)
        await coordinator.async_power_on()
        client.set_power.assert_not_awaited()
        coordinator.hass.async_add_executor_job.assert_not_awaited()
        assert coordinator._state_machine.state == TVPowerState.ON

    @pytest.mark.asyncio
    async def test_stale_on_is_rechecked_and_a_dark_tv_is_woken(self) -> None:
        """v3.7.6: cached ON can be a poll old (remote sent it to standby)."""
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._last_local_power_state = "on"
        coordinator._async_read_local_power_state = AsyncMock(return_value="standby")
        await coordinator.async_power_on()
        client.set_power.assert_awaited_once_with(True)
        coordinator.hass.async_add_executor_job.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fresh_art_reading_takes_the_art_exit(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        client.get_art_mode = AsyncMock(return_value=True)
        await coordinator.async_power_on()
        client.set_art_mode.assert_awaited_once_with(False)
        client.set_power.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ip_power_on_and_wol_go_out_together(self) -> None:
        """v3.7.6: WoL no longer waits behind a bounded IP powerOn."""
        import asyncio

        coordinator, client, _ws = _paired(TVPowerState.OFF)
        order: list[str] = []

        async def _slow_power(_on):
            order.append("ip-start")
            await asyncio.sleep(0)
            order.append("ip-end")

        async def _wol(*_a):
            order.append("wol")
            return 3

        client.set_power = AsyncMock(side_effect=_slow_power)
        coordinator.hass.async_add_executor_job = AsyncMock(side_effect=_wol)
        await coordinator.async_power_on()
        assert order.index("wol") < order.index("ip-end")

    @pytest.mark.asyncio
    async def test_standby_still_powers_on(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.OFF)
        coordinator._last_local_power_state = "standby"
        await coordinator.async_power_on()
        client.set_power.assert_awaited_once_with(True)


class TestPendingCommandPrecedence:
    def test_transition_wins_over_select_source(self) -> None:
        coordinator, _client, _ws = _paired(TVPowerState.ART_MODE)
        coordinator._state_machine.force_state(
            TVPowerState.EXITING_ART_MODE, source="test"
        )
        coordinator._source_switch_pending = 1
        assert coordinator.pending_command == "exit_art_mode"

    def test_overlapping_switches_keep_the_marker(self) -> None:
        coordinator, _client, _ws = _paired(TVPowerState.ON)
        coordinator._source_switch_pending = 2
        coordinator._source_switch_pending -= 1  # first switch finishes
        assert coordinator.pending_command == "select_source"


class TestVerifiedInputSwitch:
    @pytest.mark.asyncio
    async def test_a_failed_read_back_is_not_a_failed_switch(self) -> None:
        """v3.7.6: one slow read-back must not fail a switch that landed."""
        from samsung_frame_art_v2.api.ip_control import IPControlUnreachable

        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Apple TV": "HDMI3"}
        client.get_input = AsyncMock(
            side_effect=[IPControlUnreachable("timeout"), "HDMI3"]
        )
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            await coordinator.async_select_source("Apple TV")
        assert coordinator.current_source == "Apple TV"

    @pytest.mark.asyncio
    async def test_no_read_back_after_a_power_off_starts(self) -> None:
        from samsung_frame_art_v2.core.state_machine import StateEvent

        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Apple TV": "HDMI3"}

        async def _set(_t):
            coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)

        client.set_input = AsyncMock(side_effect=_set)
        client.get_input = AsyncMock(return_value="HDMI3")
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            with pytest.raises(CommandError, match="powering off"):
                await coordinator.async_select_source("Apple TV")
        client.get_input.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ignored_switch_is_resent_until_the_tv_reports_it(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Apple TV": "HDMI3"}
        reads = iter(["HDMI2", "HDMI2", "HDMI2", "HDMI2", "HDMI3"])
        client.get_input = AsyncMock(side_effect=lambda: next(reads))
        clock = iter(range(0, 1000))
        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()
        ), patch(
            "samsung_frame_art_v2.coordinator.time.monotonic",
            side_effect=lambda: float(next(clock)),
        ):
            await coordinator.async_select_source("Apple TV")
        assert client.set_input.await_count >= 2
        assert all(c.args == ("HDMI3",) for c in client.set_input.await_args_list)
        assert coordinator.current_source == "Apple TV"

    @pytest.mark.asyncio
    async def test_a_switch_that_never_lands_fails(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Apple TV": "HDMI3"}
        client.get_input = AsyncMock(return_value="HDMI2")
        clock = iter(range(0, 1000))
        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()
        ), patch(
            "samsung_frame_art_v2.coordinator.time.monotonic",
            side_effect=lambda: float(next(clock)),
        ):
            with pytest.raises(CommandError, match="stayed on HDMI2"):
                await coordinator.async_select_source("Apple TV")
        assert coordinator._source_switch_pending == 0

    @pytest.mark.asyncio
    async def test_pending_command_is_reported_during_the_switch(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Apple TV": "HDMI3"}
        seen: list = []

        async def _get_input():
            seen.append(coordinator.pending_command)
            return "HDMI3"

        client.get_input = AsyncMock(side_effect=_get_input)
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            await coordinator.async_select_source("Apple TV")
        assert seen == ["select_source"]
        assert coordinator.pending_command is None
