"""v3.3 power-truth regression suite (task 4), trimmed for v3.7.

The D1 SmartThings classifier, health gating, evidence ordering and
SmartThings entry resolution that used to live here went away with
SmartThings support (v3.7). What is left is evidence-source independent:
policy is never an availability failure (D3), the published data contract,
the wake-safe command guards, art-panel confirmation and lifecycle.
"""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from samsung_frame_art_v2.const import (
    ART_CONFIRMATION_MAX_AGE,
    ArtModeStatus,
    TVState,
)
from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator
from samsung_frame_art_v2.core.state_machine import (
    StateEvent,
    TVPowerState,
)

from .conftest import build_entry as _build_entry, build_hass as _build_hass


def _build_coordinator() -> SamsungFrameCoordinator:
    coordinator = SamsungFrameCoordinator(_build_hass(), _build_entry())
    # Silent by default: no test may reach the network.
    coordinator._async_read_local_power_state = AsyncMock(return_value=None)
    coordinator._async_discover_mac = AsyncMock()
    coordinator._art_api = None
    return coordinator


def _ws(*, connected: bool = False, connect_result: bool = True) -> MagicMock:
    manager = MagicMock()
    manager.is_connected = connected
    manager.disconnect = AsyncMock()

    async def _connect() -> bool:
        manager.is_connected = connect_result
        return connect_result

    manager.connect = AsyncMock(side_effect=_connect)
    return manager


# =========================================================================
# D3 — policy is not an availability failure
# =========================================================================


class TestPolicyIsNotUpdateFailed:
    @pytest.mark.asyncio
    async def test_powering_off_publishes_pending_command(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        coordinator._ws_manager = _ws(connected=False)

        data = await coordinator._async_update_data()

        assert data["pending_command"] == "power_off"
        assert data["tv_state"] == TVState.ON  # last confirmed, not a guess
        coordinator._async_discover_mac.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transitional_states_clamp_the_poll_interval(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        coordinator._ws_manager = _ws(connected=False)

        await coordinator._async_update_data()

        assert coordinator.update_interval.total_seconds() <= 5
        assert (
            coordinator.update_interval.total_seconds()
            < coordinator._state_machine.POWER_TRANSITION_TIMEOUT
        )


# =========================================================================
# Data contract consumed by the entity platforms (task 5)
# =========================================================================


class TestPublishedDataContract:
    @pytest.mark.asyncio
    async def test_every_success_path_carries_the_new_attributes(self) -> None:
        coordinator = _build_coordinator()
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        coordinator._ws_manager = _ws(connected=False, connect_result=False)

        data = await coordinator._async_update_data()

        for key in (
            "tv_state",
            "art_mode_status",
            "local_data_stale",
            "pending_command",
            "panel_state",
            "power_source_of_truth",
        ):
            assert key in data

    def test_art_mode_status_is_unavailable_without_evidence(self) -> None:
        coordinator = _build_coordinator()
        assert coordinator.art_mode_status == ArtModeStatus.UNAVAILABLE

        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON
        assert coordinator.art_mode_status == ArtModeStatus.UNAVAILABLE

    def test_panel_state_never_claims_dark_from_standby(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        assert coordinator.panel_state == "unknown"
        assert coordinator.tv_state == TVState.STANDBY


# =========================================================================
# Commands
# =========================================================================


class TestCommandPaths:
    @pytest.mark.asyncio
    async def test_power_on_requests_refresh_on_both_branches(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        coordinator.async_request_refresh = AsyncMock()

        # Wake-on-LAN branch
        await coordinator.async_power_on()
        coordinator.async_request_refresh.assert_awaited_once()

        # IP Control + WoL branch (the TV's network answered REST)
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._ip_control = MagicMock(set_power=AsyncMock())
        coordinator._last_local_power_state = "standby"
        coordinator.async_request_refresh = AsyncMock()
        await coordinator.async_power_on()
        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_power_off_requests_refresh_after_success(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._ip_control = MagicMock(set_power=AsyncMock())
        coordinator._ws_manager = _ws(connected=True)
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_power_off()

        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_power_off_never_clicks_key_power_from_art_mode(self) -> None:
        """W#9: a KEY_POWER click from art mode turns the panel ON.

        (v3.5.2+: the held KEY_POWER is the only key path; here the remote
        channel is down, so nothing at all may be sent.)
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.remote_connected = False
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)

        from samsung_frame_art_v2.core.errors import CommandError

        with pytest.raises(CommandError):
            await coordinator.async_power_off()

        coordinator._ws_manager.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_power_off_never_sends_key_power_from_standby(self) -> None:
        """The ambiguous off-or-art state must not get a blind KEY_POWER.

        `art_mode_status` is UNAVAILABLE for STANDBY, so the old "skip only
        when art mode is ON" guard let KEY_POWER through — and if that panel
        happens to be showing art, KEY_POWER turns the TV fully on. This is
        reachable from the dashboard: the v3.3 toggle sends turn_off from
        STANDBY.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)
        coordinator._ws_manager.press_key = AsyncMock(return_value=True)

        from samsung_frame_art_v2.core.errors import CommandError

        with pytest.raises(CommandError):
            await coordinator.async_power_off()

        coordinator._ws_manager.send_key.assert_not_awaited()
        coordinator._ws_manager.press_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_art_enable_never_sends_key_power_from_standby(self) -> None:
        """The enable path has the same STANDBY hazard as power-off.

        Entering art mode is KEY_POWER on a fully-on panel, so a dark TV
        reporting STANDBY ("off-or-art") must not be toggled: KEY_POWER there
        turns the panel fully ON. Reachable from switch.art_mode turn_on,
        button.enter_art_mode and select_source("Art Mode").
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)

        await coordinator.async_set_art_mode(True)

        coordinator._ws_manager.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_art_enable_sends_key_power_from_a_confirmed_on_tv(
        self,
    ) -> None:
        """The one state where the art toggle is right: confirmed fully on."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)
        assert coordinator.art_mode_status == ArtModeStatus.OFF

        await coordinator.async_set_art_mode(True)

        coordinator._ws_manager.send_key.assert_awaited_once_with("KEY_POWER")

    @pytest.mark.asyncio
    async def test_art_enable_is_a_noop_when_already_in_art_mode(self) -> None:
        """Unchanged behaviour: enabling art mode from art mode does nothing."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)

        await coordinator.async_set_art_mode(True)

        coordinator._ws_manager.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_photo_filter_routes_through_art_api(self) -> None:
        coordinator = _build_coordinator()
        coordinator._art_api = MagicMock()
        coordinator._art_api.set_photo_filter = AsyncMock(return_value=True)
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_set_photo_filter("content-1", "ink")

        coordinator._art_api.set_photo_filter.assert_awaited_once_with(
            "content-1", "ink"
        )

    @pytest.mark.asyncio
    async def test_motion_sensitivity_routes_through_art_api(self) -> None:
        coordinator = _build_coordinator()
        coordinator._art_api = MagicMock()
        coordinator._art_api.set_motion_sensitivity = AsyncMock(return_value=True)
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_set_motion_sensitivity("high")

        coordinator._art_api.set_motion_sensitivity.assert_awaited_once_with("high")
        assert coordinator.motion_sensitivity == "high"


# =========================================================================
# Lifecycle
# =========================================================================


class TestUnload:
    @pytest.mark.asyncio
    async def test_unload_without_stored_coordinator_does_not_raise(self) -> None:
        from samsung_frame_art_v2 import async_unload_entry

        entry = _build_entry()
        hass = _build_hass()
        hass.data = {}
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        hass.services.async_remove = MagicMock()

        assert await async_unload_entry(hass, entry) is True


class TestShutdown:
    @pytest.mark.asyncio
    async def test_shutdown_calls_super_first_and_bounds_disconnect(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = _ws(connected=True)
        order: list[str] = []

        async def _never_returns() -> None:
            order.append("disconnect")
            raise TimeoutError

        coordinator._ws_manager.disconnect = AsyncMock(side_effect=_never_returns)

        with patch(
            "samsung_frame_art_v2.coordinator.DataUpdateCoordinator.async_shutdown",
            new=AsyncMock(side_effect=lambda: order.append("super")),
        ):
            with patch(
                "samsung_frame_art_v2.coordinator.ir.async_delete_issue"
            ) as delete_issue:
                await coordinator.async_shutdown()

        assert order == ["super", "disconnect"]
        assert delete_issue.call_count >= 1


# =========================================================================
# C1 — power-on may only aim exit-art-mode at a confirmed lit panel
# =========================================================================


class TestArtPanelConfirmation:
    @pytest.mark.asyncio
    async def test_confirmation_expires_when_polling_stops(self) -> None:
        """A confirmation with nothing to refresh it is not "right now"."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._art_confirmed_at = time.time() - (
            ART_CONFIRMATION_MAX_AGE + 1
        )

        assert coordinator.art_panel_confirmed is False

    @pytest.mark.asyncio
    async def test_remembered_art_sends_a_real_power_on(self) -> None:
        """A remembered (unconfirmed) ART_MODE may be a dark panel: the
        power-on must be a real one (WoL), not an exit-art KEY_POWER."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        assert coordinator.art_mode_status == ArtModeStatus.ON
        assert coordinator.art_panel_confirmed is False
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)
        coordinator._async_wol_broadcasts = AsyncMock(return_value=[])
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_power_on()

        coordinator._ws_manager.send_key.assert_not_awaited()
        coordinator.hass.async_add_executor_job.assert_awaited_once_with(
            coordinator._send_wol, []
        )
