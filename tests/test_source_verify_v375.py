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
        coordinator._last_local_power_state = "on"
        await coordinator.async_power_on()
        client.set_power.assert_not_awaited()
        coordinator.hass.async_add_executor_job.assert_not_awaited()
        assert coordinator._state_machine.state == TVPowerState.ON

    @pytest.mark.asyncio
    async def test_standby_still_powers_on(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.OFF)
        coordinator._last_local_power_state = "standby"
        await coordinator.async_power_on()
        client.set_power.assert_awaited_once_with(True)


class TestVerifiedInputSwitch:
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
        assert coordinator._source_switch_pending is False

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
