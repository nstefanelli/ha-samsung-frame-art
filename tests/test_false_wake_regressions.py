"""Regression tests for the 2026-07-26 bedroom false-wake incident."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from samsung_frame_art_v2.const import ArtModeStatus, TVState
from samsung_frame_art_v2.core.state_machine import (
    StateEvent,
    TVPowerState,
    TVStateMachine,
)

from .conftest import build_coordinator, build_entry, build_hass

_build_entry = build_entry
_build_hass = build_hass
_build_coordinator = build_coordinator


def _disconnected_ws(*, connect_result: bool = False) -> MagicMock:
    manager = MagicMock()
    manager.is_connected = False
    manager.connect = AsyncMock(return_value=connect_result)
    manager.disconnect = AsyncMock()
    return manager


class TestTransportIsNotPower:
    """Connection lifecycle cannot manufacture a power cycle."""

    def test_repeated_disconnect_reconnect_keeps_confirmed_off(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")

        for _ in range(20):
            coordinator._on_connection_change(False)
            coordinator._on_connection_change(True)
            assert coordinator._state_machine.state == TVPowerState.OFF
            assert coordinator.tv_state == TVState.OFF

    def test_connection_loss_keeps_confirmed_on(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")

        coordinator._on_connection_change(False)

        assert coordinator._state_machine.state == TVPowerState.ON
        assert coordinator.tv_state == TVState.ON


class TestCommandIntentIsNotPower:
    """Pending commands retain the last confirmed externally visible state."""

    def test_power_transitions_do_not_publish_optimistic_edges(self) -> None:
        coordinator = _build_coordinator()

        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON
        assert coordinator.tv_state == TVState.OFF

        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        assert coordinator._state_machine.state == TVPowerState.POWERING_OFF
        assert coordinator.tv_state == TVState.ON

    def test_power_off_timeout_becomes_unknown_once(self) -> None:
        machine = TVStateMachine()
        machine.force_state(TVPowerState.ON, source="test")
        machine.process_event(StateEvent.CMD_POWER_OFF)
        assert machine.reported_state == TVPowerState.ON

        machine._transition_start = time.monotonic() - (
            machine.POWER_TRANSITION_TIMEOUT + 1
        )
        machine.check_transition_timeout()
        history_size = len(machine.get_history())

        assert machine.state == TVPowerState.UNKNOWN
        assert machine.reported_state == TVPowerState.UNKNOWN
        assert machine.get_history()[-1].event == StateEvent.TRANSITION_TIMEOUT

        machine.check_transition_timeout()
        assert len(machine.get_history()) == history_size


class TestNoWakePolling:
    """No local I/O beyond the sanctioned REST read without power evidence.

    v3.7: the SmartThings health/status cases this class held went away
    with SmartThings; the same invariants are pinned against the TV's REST
    PowerState, the only background evidence source left.
    """

    @staticmethod
    def _coordinator(*reads):
        coordinator = _build_coordinator()
        coordinator._async_read_local_power_state = AsyncMock(
            side_effect=list(reads)
        )
        coordinator._async_discover_mac = AsyncMock()
        coordinator._art_api = None
        return coordinator

    @pytest.mark.asyncio
    async def test_standby_from_off_never_connects(self) -> None:
        coordinator = self._coordinator("standby")
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._ws_manager = _disconnected_ws()

        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        coordinator._async_discover_mac.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_one_silent_read_from_unknown_never_connects(self) -> None:
        coordinator = self._coordinator(None)
        coordinator._ws_manager = _disconnected_ws()

        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.UNKNOWN

    @pytest.mark.asyncio
    async def test_powering_off_skips_all_local_reads(self) -> None:
        """An `on` read mid power-off is the panel still going down."""
        coordinator = self._coordinator("on")
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        coordinator._ws_manager = _disconnected_ws()

        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        coordinator._async_discover_mac.assert_not_awaited()
        assert coordinator._state_machine.state == TVPowerState.POWERING_OFF

    @pytest.mark.asyncio
    async def test_powering_on_reuses_one_session_across_polls(self) -> None:
        coordinator = self._coordinator(None, None)
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        manager = MagicMock()
        manager.is_connected = False
        manager.disconnect = AsyncMock()

        async def _connect() -> bool:
            manager.is_connected = True
            return True

        manager.connect = AsyncMock(side_effect=_connect)
        coordinator._ws_manager = manager
        coordinator._async_confirm_powering_on = AsyncMock()

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        manager.connect.assert_awaited_once()
        manager.disconnect.assert_not_awaited()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON


class TestFreshEvidence:
    """Fresh REST evidence gates local session creation and teardown."""

    @pytest.mark.asyncio
    async def test_fresh_standby_closes_sessions_without_local_probe(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._async_read_local_power_state = AsyncMock(
            return_value="standby"
        )
        manager = MagicMock()
        manager.is_connected = True
        manager.disconnect = AsyncMock()
        manager.connect = AsyncMock()
        coordinator._ws_manager = manager

        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.open_connection",
            new=AsyncMock(),
            create=True,
        ) as open_connection:
            await coordinator._async_update_data()

        manager.disconnect.assert_awaited_once_with(notify=False)
        manager.connect.assert_not_awaited()
        open_connection.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_fresh_on_allows_exactly_one_connect(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._async_read_local_power_state = AsyncMock(return_value="on")
        coordinator._ws_manager = _disconnected_ws(connect_result=False)

        data = await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_awaited_once()
        assert coordinator.tv_state == TVState.ON
        assert data["tv_state"] == TVState.ON


class TestArtEventHardening:
    """Ambiguous, duplicate, and queued art events cannot create edges."""

    def test_duplicate_art_on_fires_once(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._previous_art_mode_status = ArtModeStatus.OFF
        fired: list[str] = []
        coordinator._fire_trigger_event = fired.append
        coordinator.async_set_updated_data = MagicMock()

        coordinator._on_art_event("art_mode_changed", {"status": "on"})
        coordinator._on_art_event("art_mode_changed", {"status": "on"})

        assert fired == ["art_mode_on"]

    def test_stable_art_plus_art_off_remains_art(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._state_machine.force_state(TVPowerState.ART_MODE, source="test")
        fired: list[str] = []
        coordinator._fire_trigger_event = fired.append
        coordinator.async_set_updated_data = MagicMock()

        coordinator._on_art_event("art_mode_changed", {"status": "off"})

        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        assert fired == []

    def test_queued_event_after_disconnect_is_ignored(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = False
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")

        coordinator._on_art_event("art_mode_changed", {"status": "on"})

        assert coordinator._state_machine.state == TVPowerState.OFF

    def test_off_to_unknown_is_not_a_power_on_trigger(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._previous_tv_state = TVState.OFF
        fired: list[str] = []
        coordinator._fire_trigger_event = fired.append
        coordinator._state_machine.force_state(TVPowerState.UNKNOWN, source="test")

        coordinator._check_and_fire_triggers()

        assert fired == []
