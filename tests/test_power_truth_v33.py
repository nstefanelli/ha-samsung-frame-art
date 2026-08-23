"""v3.3 power-truth regression suite (task 4).

Implements the "missing regression tests" list from
`docs/plans/data/2026-08-04-samsung-frame-e2e/05-test-suite.md` plus the
supporting coverage for the D1 evidence classifier, the cold-start baseline
(C#4), the refusal-loop repair (C#5), the known-OFF grace period (S#4) and
"policy is never an availability failure" (D3).

Every test in here is written against the *contract*, not the implementation:
the coordinator may only claim a panel is dark when something told it so.
"""
from __future__ import annotations

import contextlib
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.helpers.update_coordinator import UpdateFailed

from samsung_frame_art_v2.const import (
    ART_CONFIRMATION_MAX_AGE,
    ArtModeStatus,
    POWER_SOURCE_CACHED,
    POWER_SOURCE_SMARTTHINGS,
    TRIGGER_TV_TURNED_OFF,
    TVState,
)
from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator
from samsung_frame_art_v2.core.state_machine import (
    StateEvent,
    TVPowerState,
)

from .conftest import build_entry as _build_entry, build_hass as _build_hass


def _build_coordinator() -> SamsungFrameCoordinator:
    coordinator = SamsungFrameCoordinator(
        _build_hass(),
        _build_entry(),
        st_data=object(),
        st_entry_id="st-entry-1",
    )
    coordinator._st_client = MagicMock()
    coordinator._st_client.async_is_online = AsyncMock(return_value=True)
    coordinator._st_client.last_success_time = None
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


def _ts(*, seconds_ago: float = 0) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    ).isoformat()


def _status(**overrides) -> dict:
    """A realistic /status projection (Task 2 shape)."""
    status = {
        "switch": "off",
        "tvChannelName": "",
        "_switch_timestamp": _ts(),
    }
    status.update(overrides)
    return status


# =========================================================================
# D1 evidence classification
# =========================================================================


class TestD1Classifier:
    """`switch=off` is not an off switch; it is three different states."""

    @pytest.mark.asyncio
    async def test_switch_on_is_st_switch_on(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on")
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.ON
        assert evidence.event == StateEvent.ST_SWITCH_ON

    @pytest.mark.asyncio
    async def test_fresh_art_channel_is_st_art_mode(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=5),
            )
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.ART_MODE
        assert evidence.event == StateEvent.ST_ART_MODE

    @pytest.mark.asyncio
    async def test_stale_art_channel_is_ambiguous_not_art(self) -> None:
        """The bedroom TV's tvChannel has been stale since 2025-12-29."""
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=86_400),
            )
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.STANDBY
        assert evidence.event == StateEvent.ST_SWITCH_OFF_AMBIGUOUS

    @pytest.mark.asyncio
    async def test_low_power_draw_is_confirmed_dark(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                power_consumption=0.4,
                _power_consumption_timestamp=_ts(seconds_ago=30),
            )
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.OFF
        assert evidence.event == StateEvent.ST_SWITCH_OFF

    @pytest.mark.asyncio
    async def test_art_level_power_draw_is_not_dark(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                power_consumption=14.0,
                _power_consumption_timestamp=_ts(seconds_ago=30),
            )
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.STANDBY
        assert evidence.event == StateEvent.ST_SWITCH_OFF_AMBIGUOUS

    @pytest.mark.asyncio
    async def test_switch_off_without_discriminator_is_ambiguous(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status()
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.STANDBY
        assert evidence.event == StateEvent.ST_SWITCH_OFF_AMBIGUOUS

    @pytest.mark.asyncio
    async def test_ancient_power_report_cannot_confirm_dark(self) -> None:
        """powerConsumptionReport updates every ~15min; hours-old is not proof."""
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                power_consumption=0.4,
                _power_consumption_timestamp=_ts(seconds_ago=7200),
            )
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.STANDBY

    @pytest.mark.asyncio
    async def test_power_report_older_than_art_channel_cannot_confirm_dark(
        self,
    ) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=400),
                power_consumption=0.4,
                _power_consumption_timestamp=_ts(seconds_ago=600),
            )
        )

        evidence = await coordinator._async_update_smartthings_data()

        assert evidence.state == TVState.STANDBY


# =========================================================================
# Missing tests 1-3: art mode survives an ambiguous off
# =========================================================================


class TestArtModeResistsAmbiguousOff:
    """T#1/T#2/T#3 — the probe-confirmed live bug."""

    @pytest.mark.asyncio
    async def test_confirmed_art_mode_resists_stale_switch_off_without_art_hint(
        self,
    ) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._artwork_list = [{"content_id": "a"}]
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status()
        )
        coordinator._ws_manager = _ws(connected=True)

        data = await coordinator._async_update_data()

        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        assert coordinator.tv_state == TVState.ART_MODE
        assert data["tv_state"] == TVState.ART_MODE
        coordinator._ws_manager.disconnect.assert_not_awaited()
        assert coordinator.artwork_list == [{"content_id": "a"}]

    @pytest.mark.asyncio
    async def test_art_mode_switch_off_requires_art_hint_or_ws_corroboration(
        self,
    ) -> None:
        """Only a real discriminator (<2W) may take ART_MODE to OFF."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._artwork_list = [{"content_id": "a"}]
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                power_consumption=0.3,
                _power_consumption_timestamp=_ts(seconds_ago=20),
            )
        )
        coordinator._ws_manager = _ws(connected=True)

        data = await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.OFF
        assert data["panel_state"] == "dark"
        coordinator._ws_manager.disconnect.assert_awaited_once_with(notify=False)
        assert coordinator.artwork_list == []

    @pytest.mark.asyncio
    async def test_ambiguous_off_never_clears_art_caches(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._artwork_list = [{"content_id": "a"}]
        coordinator._current_artwork = {"content_id": "a"}
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status()
        )
        coordinator._ws_manager = _ws(connected=False)

        data = await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.STANDBY
        assert data["panel_state"] == "unknown"
        assert coordinator.artwork_list == [{"content_id": "a"}]

    @pytest.mark.asyncio
    async def test_dashboard_toggle_from_misclassified_off_does_not_force_full_wake(
        self,
    ) -> None:
        """T#3 — the UI chain that turned a lit art panel into a full wake."""
        from homeassistant.components.media_player import MediaPlayerState

        from samsung_frame_art_v2.media_player import FrameTVMediaPlayer

        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status()
        )
        coordinator._ws_manager = _ws(connected=True)

        await coordinator._async_update_data()

        coordinator.async_power_on = AsyncMock()
        coordinator.async_power_off = AsyncMock()
        player = FrameTVMediaPlayer(coordinator, _build_entry())

        assert player.state is not MediaPlayerState.OFF

        # Task 5 gave the entity a real `async_toggle` override (P#5), so the
        # dashboard chain is now exercised end to end instead of being
        # simulated with HA's default rule here.
        await player.async_toggle()

        coordinator.async_power_on.assert_not_awaited()
        coordinator.async_power_off.assert_awaited_once()


# =========================================================================
# Missing tests 4-5: health None is "unknown", not "offline"
# =========================================================================


class TestHealthNoneIsNotOffline:
    """T#4/T#5 — the 90-minute refusal-loop incident."""

    @pytest.mark.asyncio
    async def test_steady_on_survives_transient_unknown_health(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on", _switch_timestamp=_ts(seconds_ago=5))
        )
        coordinator._ws_manager = _ws(connected=True)

        for _ in range(5):
            data = await coordinator._async_update_data()
            assert data["tv_state"] == TVState.ON

        coordinator._ws_manager.disconnect.assert_not_awaited()
        assert coordinator.tv_state == TVState.ON

    @pytest.mark.asyncio
    async def test_unknown_health_from_on_recovers_without_permanent_unavailable(
        self,
    ) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.async_is_online = AsyncMock(
            side_effect=[None, None, None, True, True]
        )
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on", _switch_timestamp=_ts(seconds_ago=600))
        )
        coordinator._ws_manager = _ws(connected=True)
        fired: list[str] = []
        coordinator._fire_trigger_event = fired.append

        for _ in range(3):
            data = await coordinator._async_update_data()
            assert data is not None

        assert TRIGGER_TV_TURNED_OFF not in fired
        assert coordinator.tv_state == TVState.ON
        coordinator._ws_manager.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_confirmed_offline_still_tears_down(self) -> None:
        """Wake-safety: OFFLINE is decisive and must still close sessions."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        coordinator._st_client.get_device_status = AsyncMock()
        coordinator._ws_manager = _ws(connected=True)

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        coordinator._ws_manager.disconnect.assert_awaited_once_with(notify=False)
        coordinator._st_client.get_device_status.assert_not_awaited()


# =========================================================================
# Missing tests 6-8: POWERING_ON timeout, through the coordinator
# =========================================================================


class TestPoweringOnTimeout:
    """T#6/T#7/T#8."""

    @staticmethod
    def _expire(coordinator: SamsungFrameCoordinator) -> None:
        machine = coordinator._state_machine
        machine._transition_start = time.monotonic() - (
            machine.POWER_TRANSITION_TIMEOUT + 1
        )

    @pytest.mark.asyncio
    async def test_powering_on_timeout_resolves_to_unknown_via_coordinator(
        self,
    ) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        self._expire(coordinator)
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(return_value=None)
        coordinator._ws_manager = _ws(connected=False)

        with contextlib.suppress(UpdateFailed):
            await coordinator._async_update_data()

        assert coordinator._state_machine.state == TVPowerState.UNKNOWN
        coordinator._ws_manager.connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_powering_on_timeout_then_clean_st_evidence_recovers(
        self,
    ) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        self._expire(coordinator)
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(return_value=None)
        coordinator._ws_manager = _ws(connected=False)

        with contextlib.suppress(UpdateFailed):
            await coordinator._async_update_data()

        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on")
        )

        data = await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.ON
        assert data["tv_state"] == TVState.ON

    @pytest.mark.asyncio
    async def test_powering_on_timeout_with_flaky_health_does_not_wedge_forever(
        self,
    ) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        self._expire(coordinator)
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on", _switch_timestamp=_ts(seconds_ago=900))
        )
        coordinator._ws_manager = _ws(connected=False)

        for _ in range(4):
            with contextlib.suppress(UpdateFailed):
                await coordinator._async_update_data()

        assert coordinator._state_machine.state == TVPowerState.UNKNOWN
        # The recovery must not generate its own load: the forced health
        # re-read is rate limited while UNKNOWN (C#5).
        forced = [
            call
            for call in coordinator._st_client.async_is_online.await_args_list
            if call.kwargs.get("force")
        ]
        assert len(forced) <= 2

        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        data = await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.ON
        assert data["power_source_of_truth"] == "smartthings"


# =========================================================================
# Cold start (C#4)
# =========================================================================


class TestArtEvidenceAuthorizesASession:
    """P#3 — art mode was structurally unreachable (circular authorization)."""

    @pytest.mark.asyncio
    async def test_fresh_art_evidence_authorizes_a_new_connection(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=10),
            )
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=True)

        data = await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.ART_MODE
        assert data["panel_state"] == "art"
        coordinator._ws_manager.connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stale_art_evidence_authorizes_nothing(self) -> None:
        """Wake safety: the connect is authorized by FRESH art only."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=86_400),
            )
        )
        coordinator._ws_manager = _ws(connected=False)

        await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.STANDBY
        coordinator._ws_manager.connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ambiguous_poll_during_powering_on_still_confirms(self) -> None:
        """`tv_state` is the PREVIOUS stable state during a transition.

        A power-on issued from OFF used to take the confirmed-dark branch on
        every ambiguous poll — which is EVERY poll on a TV with no
        powerConsumptionReport and a stale art channel — so the REST
        confirmation never ran and the authorized connect was skipped.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        coordinator._artwork_list = [{"content_id": "a"}]
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status()
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=True)
        coordinator._async_confirm_powering_on = AsyncMock(return_value=False)

        await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.OFF  # reported: last confirmed
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON
        coordinator._async_confirm_powering_on.assert_awaited_once()
        coordinator._ws_manager.connect.assert_awaited_once()
        coordinator._ws_manager.disconnect.assert_not_awaited()
        assert coordinator.artwork_list == [{"content_id": "a"}]

    @pytest.mark.asyncio
    async def test_transitional_poll_bypasses_the_status_rate_limiter(
        self,
    ) -> None:
        """5s transitional polling is pointless if the read sleeps 5s (I1)."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status()
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=True)
        coordinator._async_confirm_powering_on = AsyncMock(return_value=False)

        await coordinator._async_update_data()

        assert (
            coordinator._st_client.get_device_status.await_args.kwargs["force"]
            is True
        )

    @pytest.mark.asyncio
    async def test_steady_state_poll_respects_the_rate_limiter(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on")
        )
        coordinator._ws_manager = _ws(connected=True)

        await coordinator._async_update_data()

        assert (
            coordinator._st_client.get_device_status.await_args.kwargs["force"]
            is False
        )

    @pytest.mark.asyncio
    async def test_rest_power_state_confirms_a_pending_power_on(self) -> None:
        """C#8/C#14: CONFIRMED_ON now has a producer, before the WS block."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(return_value=None)
        coordinator._ws_manager = _ws(connected=False, connect_result=False)

        with patch(
            "samsung_frame_art_v2.coordinator.SamsungTVAsyncRest"
        ) as rest_cls:
            rest_cls.return_value.rest_device_info = AsyncMock(
                return_value={"device": {"PowerState": "on"}}
            )
            await coordinator._async_update_data()

        assert coordinator._state_machine.state == TVPowerState.ON
        assert coordinator.power_source_of_truth == "websocket"


class TestColdStartBaseline:
    """A TV that has been on for hours must be recognisable after a restart."""

    @pytest.mark.asyncio
    async def test_long_running_on_is_accepted_from_unknown(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on", _switch_timestamp=_ts(seconds_ago=6000))
        )
        coordinator._ws_manager = _ws(connected=False)

        await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.ON

    @pytest.mark.asyncio
    async def test_untimestamped_powered_claim_still_rejected_from_unknown(
        self,
    ) -> None:
        """S#1 stays closed: no timestamp, no powered claim, no socket."""
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={"switch": "on", "tvChannelName": ""}
        )
        coordinator._ws_manager = _ws(connected=False)

        with contextlib.suppress(UpdateFailed):
            await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.UNKNOWN
        coordinator._ws_manager.connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_subsequent_edges_keep_strict_ordering(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._last_st_power_timestamp = time.time()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on", _switch_timestamp=_ts(seconds_ago=600))
        )
        coordinator._ws_manager = _ws(connected=False)

        with contextlib.suppress(UpdateFailed):
            await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.OFF
        coordinator._ws_manager.connect.assert_not_awaited()


# =========================================================================
# D3 — policy is not an availability failure
# =========================================================================


class TestPolicyIsNotUpdateFailed:
    @pytest.mark.asyncio
    async def test_powering_off_publishes_pending_command(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_OFF)
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(return_value=None)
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
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(return_value=None)
        coordinator._ws_manager = _ws(connected=False)

        await coordinator._async_update_data()

        assert coordinator.update_interval.total_seconds() <= 5
        assert (
            coordinator.update_interval.total_seconds()
            < coordinator._state_machine.POWER_TRANSITION_TIMEOUT
        )

    @pytest.mark.asyncio
    async def test_known_off_survives_three_unreadable_polls(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(return_value=None)
        coordinator._ws_manager = _ws(connected=False)

        for _ in range(3):
            data = await coordinator._async_update_data()
            assert data["tv_state"] == TVState.OFF
            assert data["local_data_stale"] is True
            assert data["power_source_of_truth"] == "cached"

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    @pytest.mark.asyncio
    async def test_refusal_streak_raises_a_repairs_issue(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        coordinator._st_client.get_device_status = AsyncMock()
        coordinator._ws_manager = _ws(connected=False)

        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_create_issue"
        ) as create_issue:
            for _ in range(12):
                with contextlib.suppress(UpdateFailed):
                    await coordinator._async_update_data()

        assert create_issue.call_count == 1
        assert (
            create_issue.call_args.kwargs["translation_key"]
            == "samsung_frame_no_power_evidence"
        )

    @pytest.mark.asyncio
    async def test_evidence_clears_the_refusal_issue(self) -> None:
        coordinator = _build_coordinator()
        coordinator._no_evidence_polls = 20
        coordinator._no_evidence_issue_active = True
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on")
        )
        coordinator._ws_manager = _ws(connected=False)

        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_delete_issue"
        ) as delete_issue:
            await coordinator._async_update_data()

        assert delete_issue.called
        assert coordinator._no_evidence_polls == 0


# =========================================================================
# Data contract consumed by the entity platforms (task 5)
# =========================================================================


class TestPublishedDataContract:
    @pytest.mark.asyncio
    async def test_every_success_path_carries_the_new_attributes(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.get_device_status = AsyncMock(
            return_value=_status(switch="on")
        )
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
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.power_on = AsyncMock(return_value=True)
        coordinator._st_client.invalidate_health_cache = MagicMock()
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_power_on()
        coordinator.async_request_refresh.assert_awaited_once()

        # WoL branch
        coordinator._st_client.power_on = AsyncMock(return_value=False)
        coordinator.async_request_refresh = AsyncMock()
        await coordinator.async_power_on()
        coordinator.async_request_refresh.assert_awaited_once()

    # `test_power_on_from_cached_art_sends_real_power_on` and
    # `test_power_on_from_confirmed_art_still_exits_art_mode` lived here.
    # Both hand-set `_power_truth_source` and so pinned the v3.3.1 proxy
    # rather than the property it stood for — neither could fail on C1's
    # arming path. Replaced 2026-08-23 by `TestPowerOnFromArtMode`, which
    # reaches the same states by running real poll sequences.

    @pytest.mark.asyncio
    async def test_power_off_requests_refresh_after_success(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.power_off = AsyncMock(return_value=True)
        coordinator._st_client.invalidate_health_cache = MagicMock()
        coordinator._ws_manager = _ws(connected=True)
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_power_off()

        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_power_off_never_sends_key_power_from_art_mode(self) -> None:
        """W#9: KEY_POWER from art mode turns the panel ON."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._st_client.power_off = AsyncMock(return_value=False)
        coordinator._ws_manager = _ws(connected=True)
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
        coordinator._st_client.power_off = AsyncMock(return_value=False)
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)

        from samsung_frame_art_v2.core.errors import CommandError

        with pytest.raises(CommandError):
            await coordinator.async_power_off()

        coordinator._ws_manager.send_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_power_off_still_sends_key_power_from_a_confirmed_on_tv(
        self,
    ) -> None:
        """The one state where KEY_POWER is right: WS-confirmed fully on."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.power_off = AsyncMock(return_value=False)
        coordinator._st_client.invalidate_health_cache = MagicMock()
        coordinator._ws_manager = _ws(connected=True)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_power_off()

        coordinator._ws_manager.send_key.assert_awaited_once_with("KEY_POWER")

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


class TestSmartThingsEntryResolution:
    """S#2 — the stale `smartthings_entry_id` cascade (twice in production)."""

    @staticmethod
    def _st_entry(entry_id: str, devices: dict, *, loaded: bool = True):
        from homeassistant.config_entries import ConfigEntryState

        entry = MagicMock()
        entry.entry_id = entry_id
        entry.title = f"SmartThings {entry_id}"
        entry.state = (
            ConfigEntryState.LOADED if loaded else ConfigEntryState.NOT_LOADED
        )
        entry.runtime_data = MagicMock(devices=devices, client=MagicMock())
        return entry

    def test_fallback_prefers_the_account_that_owns_the_device(self) -> None:
        from samsung_frame_art_v2 import _get_smartthings_data

        other = self._st_entry("st-other", {"someone-elses-tv": object()})
        ours = self._st_entry("st-current", {"device-1": object()})
        hass = _build_hass()
        hass.config_entries.async_get_entry.return_value = None
        hass.config_entries.async_entries.return_value = [other, ours]

        st_data, actual, owns_device = _get_smartthings_data(
            hass, "st-stale", "device-1"
        )

        assert actual == "st-current"
        assert st_data is ours.runtime_data
        assert owns_device is True

    def test_unloaded_stored_entry_falls_back(self) -> None:
        from samsung_frame_art_v2 import _get_smartthings_data

        stale = self._st_entry("st-stale", {"device-1": object()}, loaded=False)
        live = self._st_entry("st-current", {"device-1": object()})
        hass = _build_hass()
        hass.config_entries.async_get_entry.return_value = stale
        hass.config_entries.async_entries.return_value = [live]

        _, actual, _owns = _get_smartthings_data(hass, "st-stale", "device-1")

        assert actual == "st-current"

    @pytest.mark.asyncio
    async def test_setup_heals_a_stale_entry_id(self) -> None:
        from samsung_frame_art_v2 import async_setup_entry

        entry = _build_entry()
        hass = _build_hass()
        hass.data = {}
        hass.services.has_service = MagicMock(return_value=True)
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        hass.config_entries.async_update_entry = MagicMock()

        with patch(
            "samsung_frame_art_v2._get_smartthings_data",
            return_value=(MagicMock(devices={}), "st-current", True),
        ):
            with patch(
                "samsung_frame_art_v2.SamsungFrameCoordinator"
            ) as coordinator_cls:
                coordinator_cls.return_value.async_config_entry_first_refresh = (
                    AsyncMock()
                )
                assert await async_setup_entry(hass, entry) is True

        hass.config_entries.async_update_entry.assert_called_once()
        written = hass.config_entries.async_update_entry.call_args.kwargs["data"]
        assert written["smartthings_entry_id"] == "st-current"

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
# C1 / C2 — provenance honesty and transitional evidence ordering
# (2026-08-22 E2E review, fixed 2026-08-23)
# =========================================================================


def _arm_power_on(coordinator) -> None:
    """Wire the two mutually exclusive `async_power_on` branches."""
    coordinator._st_input_source = "HDMI3"
    coordinator._st_client.async_is_online = AsyncMock(return_value=True)
    coordinator._st_client.set_input_source = AsyncMock(return_value=True)
    coordinator._st_client.power_on = AsyncMock(return_value=True)
    coordinator._st_client.invalidate_health_cache = MagicMock()
    coordinator.async_request_refresh = AsyncMock()


async def _poll_with(coordinator, status: dict) -> None:
    """Run one real update cycle against a /status document."""
    coordinator._st_client.get_device_status = AsyncMock(return_value=status)
    await coordinator._async_update_data()


class TestPowerTruthProvenance:
    """C1 — `power_source_of_truth` must name what ESTABLISHED the state.

    The property's contract is "which source last established the reported
    power state". Evidence the state machine *ignored*, or merely *held* an
    existing state against, established nothing and must leave the prior
    provenance alone.
    """

    @pytest.mark.asyncio
    async def test_ambiguous_hold_leaves_prior_provenance_untouched(
        self,
    ) -> None:
        """C1(a): `switch=off` held as ART_MODE means "art OR dark".

        `(ART_MODE, ST_SWITCH_OFF_AMBIGUOUS) -> ART_MODE` is a hold, not an
        observation: the document is equally consistent with a lit art panel
        and a dark one. Relabelling truth `smartthings` there claims the
        cloud saw something it did not.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._power_truth_source = POWER_SOURCE_CACHED
        coordinator._ws_manager = _ws(connected=False, connect_result=False)

        await _poll_with(coordinator, _status())

        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        assert coordinator.power_source_of_truth == POWER_SOURCE_CACHED

    @pytest.mark.asyncio
    async def test_ignored_switch_on_does_not_relabel_provenance(self) -> None:
        """C1(b): `(ART_MODE, ST_SWITCH_ON)` has no row — it is discarded.

        `switch=on` seen while the machine sits in ART_MODE is powered ->
        powered, so it is not an edge and bypasses every freshness gate. The
        table has nothing to do with it, so the state is unchanged — yet the
        old code stamped `smartthings` anyway, re-arming the v3.3.1 guard.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._power_truth_source = POWER_SOURCE_CACHED
        coordinator._ws_manager = _ws(connected=False, connect_result=False)

        await _poll_with(coordinator, _status(switch="on"))

        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        assert coordinator.power_source_of_truth == POWER_SOURCE_CACHED

    @pytest.mark.asyncio
    async def test_positive_evidence_still_stamps_smartthings(self) -> None:
        """The honest case must keep working: ST really did establish ON."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._power_truth_source = POWER_SOURCE_CACHED
        coordinator._ws_manager = _ws(connected=False, connect_result=False)

        await _poll_with(coordinator, _status(switch="on"))

        assert coordinator.tv_state == TVState.ON
        assert coordinator.power_source_of_truth == POWER_SOURCE_SMARTTHINGS


class TestArtPanelConfirmation:
    """The v3.3.1 guard, rebuilt on positive confirmation instead of a label.

    `art_mode_status == ON` is the state machine's *memory*. The question
    `async_power_on` actually needs to answer is "is this panel confirmed lit
    right now?" — which only a positive art observation can answer, and which
    any subsequent ambiguous observation revokes.
    """

    @pytest.mark.asyncio
    async def test_fresh_art_evidence_confirms_the_panel(self) -> None:
        """A fresh `tvChannelName=art` document is a lit panel, observed."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=False)

        await _poll_with(
            coordinator,
            _status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=5),
            ),
        )

        assert coordinator.tv_state == TVState.ART_MODE
        assert coordinator.art_panel_confirmed is True

    @pytest.mark.asyncio
    async def test_ambiguous_poll_revokes_an_earlier_confirmation(
        self,
    ) -> None:
        """The bedroom LS03B incident, driven as a real poll sequence.

        Poll 1 positively confirms art. Poll 2 is the ordinary `switch=off`
        document that model serves for both art and dark — it is held as
        ART_MODE, but it is not a sighting of a lit panel, so the earlier
        confirmation must not survive it.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=False)

        await _poll_with(
            coordinator,
            _status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=5),
            ),
        )
        assert coordinator.art_panel_confirmed is True

        await _poll_with(coordinator, _status())

        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        assert coordinator.art_panel_confirmed is False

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


class TestPowerOnFromArtMode:
    """`turn_on` may only aim exit-art-mode at a confirmed lit panel."""

    @pytest.mark.asyncio
    async def test_confirmed_art_panel_takes_the_exit_art_path(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=False)
        await _poll_with(
            coordinator,
            _status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=5),
            ),
        )
        assert coordinator.tv_state == TVState.ART_MODE

        _arm_power_on(coordinator)
        await coordinator.async_power_on()

        coordinator._st_client.set_input_source.assert_awaited_once_with(
            "HDMI3"
        )
        coordinator._st_client.power_on.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_remembered_art_sends_a_real_power_on(self) -> None:
        """Replaces the v3.3.1 test that hand-set `_power_truth_source`.

        This is the 2026-08-22 16:22 incident state, reached the way the TV
        reaches it: art confirmed, then the panel goes dark behind an
        ambiguous `switch=off` the machine can only hold. `set_input_source`
        aimed there is an exit-art-mode command at a dark TV.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=False)
        await _poll_with(
            coordinator,
            _status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=5),
            ),
        )
        await _poll_with(coordinator, _status())
        assert coordinator.art_mode_status == ArtModeStatus.ON

        _arm_power_on(coordinator)
        await coordinator.async_power_on()

        coordinator._st_client.set_input_source.assert_not_awaited()
        coordinator._st_client.power_on.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_switch_on_poll_cannot_rearm_the_exit_art_path(self) -> None:
        """C1's arming path, end to end.

        A `switch=on` document observed while the machine is stuck in
        ART_MODE is ignored by the table but used to relabel provenance. With
        the guard built on that label, one such poll re-armed exactly the
        defect v3.3.1 shipped to fix.
        """
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(
            TVPowerState.STANDBY, source="test"
        )
        coordinator._ws_manager = _ws(connected=False, connect_result=False)
        await _poll_with(
            coordinator,
            _status(
                tvChannelName="art",
                _tvChannelName_timestamp=_ts(seconds_ago=5),
            ),
        )
        await _poll_with(coordinator, _status())
        await _poll_with(coordinator, _status(switch="on"))
        assert coordinator._state_machine.state == TVPowerState.ART_MODE

        _arm_power_on(coordinator)
        await coordinator.async_power_on()

        coordinator._st_client.set_input_source.assert_not_awaited()
        coordinator._st_client.power_on.assert_awaited_once()


class TestTransitionalEvidenceOrdering:
    """C2 — non-edge evidence was exempt from every ordering check.

    During POWERING_ON the reported state is still the previous stable OFF,
    so an OFF-classified document is "OFF vs OFF": not a power-class edge,
    and therefore waved through `_accepts_power_edge` with no freshness test
    at all — even though `(POWERING_ON, ST_SWITCH_OFF) -> OFF` resolves the
    transition. The post-command refresh lands inside SmartThings' shadow
    lag and can be served the pre-command document.
    """

    @staticmethod
    def _pre_command_dark_doc() -> dict:
        """A `switch=off` + <2W document from BEFORE the power-on."""
        return _status(
            switch="off",
            power_consumption=0.4,
            _switch_timestamp=_ts(seconds_ago=90),
            _power_consumption_timestamp=_ts(seconds_ago=90),
        )

    @pytest.mark.asyncio
    async def test_pre_command_evidence_cannot_resolve_powering_on(
        self,
    ) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._ws_manager = _ws(connected=False, connect_result=True)
        coordinator._async_confirm_powering_on = AsyncMock(return_value=False)
        _arm_power_on(coordinator)

        await coordinator.async_power_on()
        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

        await _poll_with(coordinator, self._pre_command_dark_doc())

        assert coordinator._state_machine.state == TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_post_command_evidence_still_resolves_powering_on(
        self,
    ) -> None:
        """The gate is ordering, not blanket refusal."""
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._ws_manager = _ws(connected=False, connect_result=True)
        coordinator._async_confirm_powering_on = AsyncMock(return_value=False)
        _arm_power_on(coordinator)

        await coordinator.async_power_on()

        await _poll_with(coordinator, _status(switch="on"))

        assert coordinator._state_machine.state == TVPowerState.ON


# =========================================================================
# Phase 3 — C7 + C15 (2026-08-22 review, fixed 2026-08-23)
# =========================================================================


def _st_account(entry_id: str, devices: dict, *, loaded: bool = True):
    """A stand-in for a SmartThings config entry holding `devices`."""
    from homeassistant.config_entries import ConfigEntryState

    entry = MagicMock()
    entry.entry_id = entry_id
    entry.title = f"SmartThings {entry_id}"
    entry.state = (
        ConfigEntryState.LOADED if loaded else ConfigEntryState.NOT_LOADED
    )
    entry.runtime_data = MagicMock(devices=devices, client=MagicMock())
    return entry


class TestOwnerlessEntryIsNeverPersisted:
    """C7 — a permanent binding to an account that does not own the TV.

    When the stored entry is unusable and no loaded candidate lists the
    device, the fallback picks `candidates[0]` — an account its own warning
    says does not contain the TV — and setup persisted that id before any
    device-presence validation. Once written the binding is permanent: the
    stored-entry path only checks usability, never ownership, so the correct
    account is never re-preferred even after its reauth is fixed. Only
    delete-and-re-add recovers.
    """

    def test_resolution_reports_that_the_fallback_is_ownerless(self) -> None:
        from samsung_frame_art_v2 import _get_smartthings_data

        stranger = _st_account("st-other", {"someone-elses-tv": object()})
        hass = _build_hass()
        hass.config_entries.async_get_entry.return_value = None
        hass.config_entries.async_entries.return_value = [stranger]

        st_data, actual, owns_device = _get_smartthings_data(
            hass, "st-stale", "device-1"
        )

        assert st_data is stranger.runtime_data  # usable for this session
        assert actual == "st-other"
        assert owns_device is False

    def test_usable_stored_entry_without_the_device_yields_to_the_owner(
        self,
    ) -> None:
        """The stored-entry path never checked ownership at all."""
        from samsung_frame_art_v2 import _get_smartthings_data

        stored = _st_account("st-other", {"someone-elses-tv": object()})
        owner = _st_account("st-owner", {"device-1": object()})
        hass = _build_hass()
        hass.config_entries.async_get_entry.return_value = stored
        hass.config_entries.async_entries.return_value = [stored, owner]

        _, actual, owns_device = _get_smartthings_data(
            hass, "st-other", "device-1"
        )

        assert actual == "st-owner"
        assert owns_device is True

    @pytest.mark.asyncio
    async def test_setup_does_not_persist_an_ownerless_fallback(self) -> None:
        from samsung_frame_art_v2 import async_setup_entry

        hass = _build_hass()
        hass.data = {}
        hass.services.has_service = MagicMock(return_value=True)
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        hass.config_entries.async_update_entry = MagicMock()

        with patch(
            "samsung_frame_art_v2._get_smartthings_data",
            return_value=(MagicMock(devices={}), "st-other", False),
        ), patch("samsung_frame_art_v2.SamsungFrameCoordinator") as cls:
            cls.return_value.async_config_entry_first_refresh = AsyncMock()
            assert await async_setup_entry(hass, _build_entry()) is True

        hass.config_entries.async_update_entry.assert_not_called()


class TestSmartThingsReconfiguredAtRuntime:
    """C15 — deleting and re-adding SmartThings stranded the coordinator.

    Token resolution and the runtime_data fallback both resolve the stored
    entry id, and the domain search that heals it ran only in
    `async_setup_entry`. `_request` deliberately returns None rather than
    raising `AuthenticationError`, so no reauth Repairs issue fires either:
    the user gets warn-once log lines and total loss of cloud evidence and
    commands until a restart.
    """

    def test_poll_reloads_us_when_the_account_moved(self) -> None:
        coordinator = _build_coordinator()
        owner = _st_account("st-new", {coordinator._st_device_id: object()})
        hass = coordinator.hass
        hass.config_entries.async_get_entry.return_value = None  # ours is gone
        hass.config_entries.async_entries.return_value = [owner]
        hass.config_entries.async_reload = AsyncMock()

        coordinator._check_st_entry_binding()

        hass.config_entries.async_reload.assert_called_once_with(
            coordinator.entry.entry_id
        )
        # ...and actually scheduled. Calling the coroutine function without
        # handing it to the loop leaves the reload undone, visible only as a
        # "coroutine was never awaited" warning.
        hass.async_create_task.assert_called_once()

    def test_no_reload_when_nothing_better_exists(self) -> None:
        """A missing account with no replacement must not loop on reloads."""
        coordinator = _build_coordinator()
        hass = coordinator.hass
        hass.config_entries.async_get_entry.return_value = None
        hass.config_entries.async_entries.return_value = []
        hass.config_entries.async_reload = AsyncMock()

        coordinator._check_st_entry_binding()

        hass.config_entries.async_reload.assert_not_called()

    def test_reload_is_scheduled_only_once(self) -> None:
        coordinator = _build_coordinator()
        owner = _st_account("st-new", {coordinator._st_device_id: object()})
        hass = coordinator.hass
        hass.config_entries.async_get_entry.return_value = None
        hass.config_entries.async_entries.return_value = [owner]
        hass.config_entries.async_reload = AsyncMock()

        coordinator._check_st_entry_binding()
        coordinator._check_st_entry_binding()

        assert hass.config_entries.async_reload.call_count == 1

    def test_a_healthy_binding_costs_one_lookup_and_does_nothing(self) -> None:
        coordinator = _build_coordinator()
        ours = _st_account(
            coordinator._st_entry_id, {coordinator._st_device_id: object()}
        )
        hass = coordinator.hass
        hass.config_entries.async_get_entry.return_value = ours
        hass.config_entries.async_reload = AsyncMock()

        coordinator._check_st_entry_binding()

        hass.config_entries.async_reload.assert_not_called()
        hass.config_entries.async_entries.assert_not_called()
