"""Regression tests for the 2026-07-26 bedroom false-wake incident."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.helpers.update_coordinator import UpdateFailed

from samsung_frame_art_v2.api.websocket import WebSocketConfig, WebSocketManager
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


def _timestamp(*, seconds_ago: float = 0) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    ).isoformat()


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
    """Missing cloud truth causes no local wake-capable traffic."""

    @pytest.mark.asyncio
    async def test_offline_health_from_off_never_probes_or_connects(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        coordinator._st_client.get_device_status = AsyncMock()
        coordinator._ws_manager = _disconnected_ws()

        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.open_connection",
            new=AsyncMock(),
        ) as open_connection:
            for _ in range(20):
                with pytest.raises(UpdateFailed):
                    await coordinator._async_update_data()

        open_connection.assert_not_awaited()
        coordinator._ws_manager.connect.assert_not_awaited()
        coordinator._st_client.get_device_status.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_unknown_health_cannot_authorize_stale_on(self) -> None:
        """v3.3: health None no longer blocks the status READ (C#6), but an
        untimestamped `switch=on` is still not evidence and still authorizes
        nothing. Refusing to probe is published, not raised (D3)."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={"switch": "on"}
        )
        coordinator._ws_manager = _disconnected_ws()

        data = await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF
        assert data["local_data_stale"] is True

    @pytest.mark.asyncio
    async def test_runtime_fallback_cannot_promote_off_or_connect(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(return_value=None)
        coordinator._get_status_from_runtime_data = MagicMock(
            return_value={"switch": "on", "tvChannelName": ""}
        )
        coordinator._ws_manager = _disconnected_ws()

        # v3.3 (D3): a known-OFF TV with unreadable cloud status keeps
        # reporting OFF instead of going unavailable (S#4) — it still opens
        # nothing.
        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_partial_direct_status_is_not_power_evidence(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={"volume": 7}
        )
        coordinator._ws_manager = _disconnected_ws()

        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_failed_edge_health_recheck_discards_on_candidate(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(
            side_effect=[True, OSError("health recheck failed")]
        )
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "on",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(),
            }
        )
        coordinator._ws_manager = _disconnected_ws()

        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_stale_art_hint_from_off_never_connects(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "off",
                "tvChannelName": "art",
                "_switch_timestamp": _timestamp(),
                "_tvChannelName_timestamp": _timestamp(seconds_ago=3600),
            }
        )
        coordinator._ws_manager = _disconnected_ws()

        # A months-stale art hint classifies as AMBIGUOUS, which from OFF
        # holds OFF — and opens nothing.
        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_online_health_rejects_stale_switch_on_edge(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "on",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(seconds_ago=3600),
            }
        )
        coordinator._ws_manager = _disconnected_ws()

        # The cold-start baseline (C#4) applies only from UNKNOWN; from a
        # CONFIRMED OFF a stale powered claim is still rejected.
        await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.OFF

    @pytest.mark.asyncio
    async def test_offline_health_closes_existing_unknown_session(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        manager = MagicMock()
        manager.is_connected = True
        manager.disconnect = AsyncMock()
        manager.connect = AsyncMock()
        coordinator._ws_manager = manager
        coordinator._async_discover_mac = AsyncMock()

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        manager.disconnect.assert_awaited_once_with(notify=False)
        coordinator._async_discover_mac.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_steady_on_forces_health_before_any_local_read(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.async_is_online = AsyncMock(
            side_effect=[True, False]
        )
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "on",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(seconds_ago=3600),
            }
        )
        manager = MagicMock()
        manager.is_connected = True
        manager.disconnect = AsyncMock()
        coordinator._ws_manager = manager
        coordinator._async_discover_mac = AsyncMock()

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        manager.disconnect.assert_awaited_once_with(notify=False)
        coordinator._async_discover_mac.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_powering_off_skips_all_local_reads(self) -> None:
        """A power-off in flight, with no evidence contradicting it, does no local I/O.

        v3.3 (task 1, C#13): this test used to feed `switch=on` here and rely
        on `(POWERING_OFF, ST_SWITCH_ON)` being absent from the transition
        table, i.e. on the machine wedging in POWERING_OFF while SmartThings
        said the TV was on. That escape now exists, so the case is covered by
        `test_powering_off_escapes_when_smartthings_says_the_tv_is_on` below
        and this test keeps the original wake-safety invariant with evidence
        that agrees with the pending power-off.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "off",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(),
            }
        )
        coordinator._ws_manager = _disconnected_ws()
        coordinator._async_discover_mac = AsyncMock()

        await coordinator._async_update_data()

        coordinator._async_discover_mac.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_powering_off_escapes_when_smartthings_says_the_tv_is_on(
        self,
    ) -> None:
        """C#13: a power-off that plainly did not take must not wedge for 45s.

        Local I/O is allowed on this path because the TV is confirmed ON by
        fresh cloud evidence — there is nothing left to wake.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "on",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(),
            }
        )
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._async_discover_mac = AsyncMock()

        await coordinator._async_update_data()

        assert coordinator._state_machine.state == TVPowerState.ON

    @pytest.mark.asyncio
    async def test_powering_on_reuses_one_session_across_polls(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        manager = MagicMock()
        manager.is_connected = False
        manager.disconnect = AsyncMock()

        async def _connect() -> bool:
            manager.is_connected = True
            return True

        manager.connect = AsyncMock(side_effect=_connect)
        coordinator._ws_manager = manager
        coordinator._async_confirm_powering_on = AsyncMock()
        coordinator._async_discover_mac = AsyncMock()
        coordinator._art_api = None

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        manager.connect.assert_awaited_once()
        manager.disconnect.assert_not_awaited()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON


class TestFreshEvidence:
    """Fresh cloud evidence gates local session creation and teardown."""

    @pytest.mark.asyncio
    async def test_fresh_off_closes_sessions_without_local_probe(self) -> None:
        """v3.3 (D1): an uncorroborated `switch=off` from ON resolves to
        STANDBY ("off-or-art"), not OFF — the panel may well be lit with
        artwork. The session teardown and the no-probe invariant are
        unchanged; only the published state is now honest.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "off",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(),
            }
        )
        manager = MagicMock()
        manager.is_connected = True
        manager.disconnect = AsyncMock()
        manager.connect = AsyncMock()
        coordinator._ws_manager = manager

        with patch(
            "samsung_frame_art_v2.coordinator.asyncio.open_connection",
            new=AsyncMock(),
        ) as open_connection:
            await coordinator._async_update_data()

        manager.disconnect.assert_awaited_once_with(notify=False)
        manager.connect.assert_not_awaited()
        open_connection.assert_not_awaited()
        assert coordinator.tv_state == TVState.STANDBY

    @pytest.mark.asyncio
    async def test_fresh_on_allows_exactly_one_connect(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "on",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(),
            }
        )
        coordinator._ws_manager = _disconnected_ws(connect_result=False)

        data = await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_awaited_once()
        assert coordinator.tv_state == TVState.ON
        assert data["tv_state"] == TVState.ON

    @pytest.mark.asyncio
    async def test_fresh_off_resolves_powering_on_immediately(self) -> None:
        """v3.3 (D1): only CONFIRMED dark aborts a power-on.

        The evidence carries the discriminator (fresh sub-2W draw) that this
        test previously got for free from a bare `switch=off`; an ambiguous
        off during POWERING_ON is a stale reading and is now ignored, which
        `test_state_machine_v33.py` covers.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "off",
                "tvChannelName": "",
                "_switch_timestamp": _timestamp(),
                "power_consumption": 0.4,
                "_power_consumption_timestamp": _timestamp(seconds_ago=10),
            }
        )
        coordinator._ws_manager = _disconnected_ws()

        await coordinator._async_update_data()

        assert coordinator._state_machine.state == TVPowerState.OFF
        assert coordinator.tv_state == TVState.OFF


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


class TestWebSocketEfficiency:
    """Quiet healthy sessions are not churned solely because time elapsed."""

    @pytest.mark.asyncio
    async def test_quiet_connected_session_is_not_reconnected(self) -> None:
        manager = WebSocketManager(
            _build_hass(),
            WebSocketConfig(host="192.168.1.100", stale_threshold=1),
        )
        manager._is_connected = True
        manager._last_activity = time.monotonic() - 60
        manager.reconnect = AsyncMock(return_value=True)

        assert manager.is_stale is True
        assert await manager.reconnect_if_stale() is True
        manager.reconnect.assert_not_awaited()
