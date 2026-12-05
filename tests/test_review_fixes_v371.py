"""v3.7.1 regression tests for the v3.7.0 code review findings.

Each test pins a failure that was verified against v3.7.0 by reading (and,
for the stale-snapshot race, reproducing) the code.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from samsung_frame_art_v2.const import TVState
from samsung_frame_art_v2.core.errors import CommandError
from samsung_frame_art_v2.core.state_machine import StateEvent, TVPowerState

from .test_ip_control_v37 import _paired
from .test_local_only_v35 import _force, _local_coordinator


def _read_that_dispatches(coordinator, event: StateEvent, returns):
    """A REST read during which the user's command lands."""

    async def _read():
        coordinator._state_machine.process_event(event)
        return returns

    coordinator._async_read_local_power_state = AsyncMock(side_effect=_read)


class TestCommandDuringInFlightRead:
    """#2: the guards must judge the state AFTER the awaited read."""

    @pytest.mark.asyncio
    async def test_dark_read_does_not_cancel_a_power_on_issued_mid_read(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.OFF)
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        _read_that_dispatches(coordinator, StateEvent.CMD_POWER_ON, "standby")
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_silent_reads_do_not_cancel_a_power_on_issued_mid_read(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.OFF)
        coordinator._local_unreachable_polls = 1  # next silent read = "off"
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        _read_that_dispatches(coordinator, StateEvent.CMD_POWER_ON, None)
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_on_read_does_not_cancel_a_power_off_issued_mid_read(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ON)
        _read_that_dispatches(coordinator, StateEvent.CMD_POWER_OFF, "on")
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.POWERING_OFF

    @pytest.mark.asyncio
    async def test_ip_art_read_does_not_override_a_command_issued_mid_read(self) -> None:
        coordinator, client, _ws = _paired(TVPowerState.ON)

        async def _art():
            coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
            return True

        client.get_art_mode = AsyncMock(side_effect=_art)
        await coordinator._async_poll_ip_control()
        assert coordinator._state_machine.state == TVPowerState.POWERING_OFF
        # Nothing is read from a TV that is going down.
        client.get_tv_states.assert_not_awaited()


class TestWakeStaysAvailable:
    """#1: a pending power-on is a describable state, not UpdateFailed."""

    @pytest.mark.asyncio
    async def test_dark_polls_mid_wake_publish_and_never_handshake(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.POWERING_ON)
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        coordinator._async_read_local_power_state = AsyncMock(return_value=None)
        coordinator._async_confirm_powering_on = AsyncMock(return_value=False)
        for _ in range(3):
            data = await coordinator._async_update_data()
            assert data is not None
        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_failed_handshake_mid_command_is_still_describable(self) -> None:
        coordinator = _local_coordinator(polling=False)
        _force(coordinator, TVPowerState.POWERING_ON)
        coordinator._async_confirm_powering_on = AsyncMock(return_value=False)
        data = await coordinator._async_update_data()
        assert data is not None
        coordinator._ws_manager.connect.assert_awaited_once()


class TestPowerOnFromUnconfirmedArt:
    """#7: a remembered art state must not turn a wake into an art exit."""

    @pytest.mark.asyncio
    async def test_becomes_powering_on_and_dark_reads_resend_wol(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)  # not art_panel_confirmed
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        coordinator.hass.async_add_executor_job = AsyncMock(return_value=3)
        await coordinator.async_power_on()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON
        coordinator._async_read_local_power_state = AsyncMock(return_value="standby")
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON
        assert coordinator.hass.async_add_executor_job.await_count == 2


class TestWakeOnLanErrors:
    """#5: every send is guarded and counted."""

    def test_one_failing_target_does_not_stop_the_others(self) -> None:
        coordinator = _local_coordinator()

        def _send(mac, ip_address=None):
            if ip_address is None:
                raise OSError("network unreachable")

        with patch("samsung_frame_art_v2.coordinator.wakeonlan") as wol, patch(
            "samsung_frame_art_v2.coordinator.time.sleep"
        ):
            wol.send_magic_packet.side_effect = _send
            sent = coordinator._send_wol(["192.168.1.255"])
        assert sent == 6  # 3 repeats x (broadcast + directed); default failed

    @pytest.mark.asyncio
    async def test_nothing_sent_and_no_ip_control_fails_with_reasons(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.OFF)
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        coordinator.hass.async_add_executor_job = AsyncMock(return_value=0)
        with pytest.raises(CommandError, match="Wake-on-LAN send failed"):
            await coordinator.async_power_on()

    @pytest.mark.asyncio
    async def test_resend_error_never_fails_a_poll(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.POWERING_ON)
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        coordinator.hass.async_add_executor_job = AsyncMock(side_effect=OSError("x"))
        coordinator._async_read_local_power_state = AsyncMock(return_value="standby")
        await coordinator._async_poll_local_power()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON


class TestRefusedArtModeIsNotSuccess:
    """#4: a refused art toggle must fail the service call."""

    @pytest.mark.asyncio
    async def test_art_mode_source(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.STANDBY)  # not confirmed lit
        coordinator._default_source_list = {"Art Mode": "ART_MODE"}
        with pytest.raises(CommandError, match="refused"):
            await coordinator.async_select_source("Art Mode")
        assert coordinator.current_source != "Art Mode"

    @pytest.mark.asyncio
    async def test_launch_app_from_unexitable_art(self) -> None:
        coordinator = _local_coordinator()
        coordinator.async_set_art_mode = AsyncMock(return_value=False)
        with patch.object(
            type(coordinator), "art_mode_status", new_callable=lambda: property(
                lambda self: __import__(
                    "samsung_frame_art_v2.const", fromlist=["ArtModeStatus"]
                ).ArtModeStatus.ON
            )
        ):
            coordinator._ws_manager.run_app = AsyncMock(return_value=True)
            with pytest.raises(CommandError):
                await coordinator.async_launch_app("111")
            coordinator._ws_manager.run_app.assert_not_awaited()


class TestSelectSourceStopsOnPowerOff:
    """#9: the art->input retry stops when a power-off starts."""

    @pytest.mark.asyncio
    async def test_retry_aborts(self) -> None:
        from samsung_frame_art_v2.api.ip_control import IPControlMethodUnavailable

        coordinator, client, _ws = _paired(TVPowerState.ON)
        coordinator._default_source_list = {"Matrix": "HDMI2"}
        calls = 0

        async def _set_input(_target):
            nonlocal calls
            calls += 1
            if calls == 2:
                coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
            raise IPControlMethodUnavailable("Method not found")

        client.set_input = AsyncMock(side_effect=_set_input)
        with patch("samsung_frame_art_v2.coordinator.asyncio.sleep", AsyncMock()):
            with pytest.raises(CommandError, match="powering off"):
                await coordinator.async_select_source("Matrix")
        assert calls == 2


class TestPowerOffFailureRecovers:
    @pytest.mark.asyncio
    async def test_state_returns_and_reason_is_given(self) -> None:
        coordinator = _local_coordinator()
        _force(coordinator, TVPowerState.ON)
        coordinator.async_update_listeners = MagicMock()
        with pytest.raises(CommandError, match="remote channel down"):
            await coordinator.async_power_off()
        assert coordinator._state_machine.state == TVPowerState.ON
        assert coordinator.tv_state == TVState.ON
        coordinator.async_update_listeners.assert_called()
