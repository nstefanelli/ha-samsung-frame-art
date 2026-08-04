"""v3.3.0 state-machine tests — tri-state power truth + lifecycle fixes.

Covers Task 1 of the v3.3 fix plan:
- D1 evidence-classification transition rows (`ST_SWITCH_ON`, `ST_ART_MODE`,
  `ST_SWITCH_OFF`, NEW `ST_SWITCH_OFF_AMBIGUOUS`).
- `TVPowerState.STANDBY` repurposed as a reachable, non-transitional
  "off-or-art, panel unknown" state (C#2, C#14).
- POWERING_OFF "command didn't work" escapes (C#13).
- `CONFIRMED_ON`/`CONFIRMED_OFF` resolution of both power transitions (C#14).
- `force_state()` lifecycle fixes (C#16).
- Timeout constants sourced from `const.py` (C#19).
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from samsung_frame_art_v2 import const
from samsung_frame_art_v2.core.state_machine import (
    StateEvent,
    TVPowerState,
    TVStateMachine,
)


def machine(state: TVPowerState | None = None) -> TVStateMachine:
    """Build a state machine parked in ``state``."""
    sm = TVStateMachine()
    if state is not None and state is not TVPowerState.UNKNOWN:
        sm.force_state(state, source="test")
    return sm


def powering_off_from(origin: TVPowerState) -> TVStateMachine:
    """Enter POWERING_OFF from a real stable state (sets previous_stable_state)."""
    sm = machine(origin)
    sm.process_event(StateEvent.CMD_POWER_OFF)
    assert sm.state is TVPowerState.POWERING_OFF
    assert sm.previous_stable_state is origin
    return sm


class TestStandbyIsReachableAndStable:
    """STANDBY now means 'off-or-art, panel state unknown' (D1, C#14)."""

    def test_standby_is_not_transitional(self) -> None:
        assert TVPowerState.STANDBY.is_transitional is False

    def test_standby_is_neither_on_nor_off(self) -> None:
        # It is genuinely unknown which side of the line the panel is on.
        assert TVPowerState.STANDBY.is_on is False
        assert TVPowerState.STANDBY.is_off is False
        assert TVPowerState.STANDBY.is_art_mode is False

    def test_standby_is_a_transition_target(self) -> None:
        sm = machine(TVPowerState.ON)
        sm.process_event(StateEvent.ST_SWITCH_OFF_AMBIGUOUS)
        assert sm.state is TVPowerState.STANDBY

    def test_standby_is_reported_not_masked(self) -> None:
        sm = machine(TVPowerState.ON)
        sm.process_event(StateEvent.ST_SWITCH_OFF_AMBIGUOUS)
        assert sm.reported_state is TVPowerState.STANDBY


class TestAmbiguousSwitchOff:
    """D1: `switch=off` with no corroborating evidence is AMBIGUOUS."""

    @pytest.mark.parametrize(
        ("origin", "expected"),
        [
            (TVPowerState.ART_MODE, TVPowerState.ART_MODE),
            (TVPowerState.ON, TVPowerState.STANDBY),
            (TVPowerState.OFF, TVPowerState.OFF),
            (TVPowerState.STANDBY, TVPowerState.STANDBY),
            (TVPowerState.UNKNOWN, TVPowerState.STANDBY),
        ],
    )
    def test_stable_state_rows(
        self, origin: TVPowerState, expected: TVPowerState
    ) -> None:
        sm = machine(origin)
        sm.process_event(StateEvent.ST_SWITCH_OFF_AMBIGUOUS)
        assert sm.state is expected

    def test_powering_on_ignores_ambiguous_off(self) -> None:
        """A stale `switch=off` during power-on must not abort the transition."""
        sm = machine(TVPowerState.OFF)
        sm.process_event(StateEvent.CMD_POWER_ON)
        assert sm.state is TVPowerState.POWERING_ON

        changed = sm.process_event(StateEvent.ST_SWITCH_OFF_AMBIGUOUS)

        assert changed is False
        assert sm.state is TVPowerState.POWERING_ON

    def test_powering_off_from_art_resolves_to_off(self) -> None:
        """Verified live: SmartThings switch.off from art mode goes dark."""
        sm = powering_off_from(TVPowerState.ART_MODE)
        sm.process_event(StateEvent.ST_SWITCH_OFF_AMBIGUOUS)
        assert sm.state is TVPowerState.OFF

    def test_powering_off_from_on_resolves_to_standby(self) -> None:
        """From ON the Frame usually drops to art — but we cannot know."""
        sm = powering_off_from(TVPowerState.ON)
        sm.process_event(StateEvent.ST_SWITCH_OFF_AMBIGUOUS)
        assert sm.state is TVPowerState.STANDBY

    def test_powering_off_resolver_runs_before_table_lookup(self) -> None:
        """The dynamic row must not be shadowed by a static one."""
        sm = TVStateMachine()
        assert (
            TVPowerState.POWERING_OFF,
            StateEvent.ST_SWITCH_OFF_AMBIGUOUS,
        ) not in sm._transitions

    def test_ambiguous_never_claims_on(self) -> None:
        """Ambiguity may never manufacture an OFF -> ON edge (v3.2.1 invariant)."""
        for origin in (
            TVPowerState.OFF,
            TVPowerState.ON,
            TVPowerState.ART_MODE,
            TVPowerState.STANDBY,
            TVPowerState.UNKNOWN,
            TVPowerState.POWERING_ON,
            TVPowerState.POWERING_OFF,
        ):
            sm = machine(origin)
            sm.process_event(StateEvent.ST_SWITCH_OFF_AMBIGUOUS)
            assert sm.state is not TVPowerState.ON


class TestArtModeEvidenceTargets:
    """D1 dispatches `ST_ART_MODE` for `switch=off` + fresh `tvChannelName=='art'`."""

    @pytest.mark.parametrize(
        "origin",
        [
            TVPowerState.OFF,
            TVPowerState.ON,
            TVPowerState.STANDBY,
            TVPowerState.UNKNOWN,
            TVPowerState.POWERING_ON,
            TVPowerState.POWERING_OFF,
            TVPowerState.ENTERING_ART_MODE,
        ],
    )
    def test_st_art_mode_resolves_to_art_mode(self, origin: TVPowerState) -> None:
        sm = machine(origin)
        sm.process_event(StateEvent.ST_ART_MODE)
        assert sm.state is TVPowerState.ART_MODE

    def test_st_art_mode_holds_art_mode(self) -> None:
        sm = machine(TVPowerState.ART_MODE)
        sm.process_event(StateEvent.ST_ART_MODE)
        assert sm.state is TVPowerState.ART_MODE


class TestConfirmedDark:
    """D1: `switch=off` + fresh power draw < 2W is a confirmed dark panel."""

    @pytest.mark.parametrize(
        "origin",
        [
            TVPowerState.ON,
            TVPowerState.ART_MODE,
            TVPowerState.STANDBY,
            TVPowerState.UNKNOWN,
            TVPowerState.POWERING_OFF,
            TVPowerState.POWERING_ON,
        ],
    )
    def test_st_switch_off_resolves_to_off(self, origin: TVPowerState) -> None:
        sm = machine(origin)
        sm.process_event(StateEvent.ST_SWITCH_OFF)
        assert sm.state is TVPowerState.OFF


class TestPoweringOffEscapes:
    """C#13 — a power-off command that plainly did not take must be escapable."""

    def test_switch_on_during_powering_off_returns_to_on(self) -> None:
        sm = powering_off_from(TVPowerState.ON)
        sm.process_event(StateEvent.ST_SWITCH_ON)
        assert sm.state is TVPowerState.ON

    def test_power_on_command_during_powering_off(self) -> None:
        sm = powering_off_from(TVPowerState.ON)
        sm.process_event(StateEvent.CMD_POWER_ON)
        assert sm.state is TVPowerState.POWERING_ON


class TestConfirmedEvidenceResolvesTransitions:
    """C#14 — REST-confirmed power truth outranks polling."""

    def test_confirmed_on_from_powering_on(self) -> None:
        sm = machine(TVPowerState.OFF)
        sm.process_event(StateEvent.CMD_POWER_ON)
        sm.process_event(StateEvent.CONFIRMED_ON)
        assert sm.state is TVPowerState.ON

    def test_confirmed_off_from_powering_on(self) -> None:
        sm = machine(TVPowerState.OFF)
        sm.process_event(StateEvent.CMD_POWER_ON)
        sm.process_event(StateEvent.CONFIRMED_OFF)
        assert sm.state is TVPowerState.OFF

    def test_confirmed_off_from_powering_off(self) -> None:
        sm = powering_off_from(TVPowerState.ON)
        sm.process_event(StateEvent.CONFIRMED_OFF)
        assert sm.state is TVPowerState.OFF

    def test_confirmed_on_from_powering_off(self) -> None:
        sm = powering_off_from(TVPowerState.ON)
        sm.process_event(StateEvent.CONFIRMED_ON)
        assert sm.state is TVPowerState.ON


class TestDeadEventsRemoved:
    """C#14/C#19 — members with no producer and no future role are deleted."""

    @pytest.mark.parametrize(
        "name",
        [
            "WS_GO_TO_STANDBY",
            "CONNECTION_LOST",
            "CONNECTION_RESTORED",
            "POLL_OFF",
            "CONFIRMED_ART_MODE",
        ],
    )
    def test_member_deleted(self, name: str) -> None:
        assert not hasattr(StateEvent, name)

    def test_no_transition_row_references_a_deleted_event(self) -> None:
        sm = TVStateMachine()
        live = set(StateEvent)
        assert all(event in live for _state, event in sm._transitions)

    def test_surviving_command_events_still_exist(self) -> None:
        # Producers land in later tasks; these members are intentionally kept.
        for name in (
            "CMD_ENTER_ART_MODE",
            "CMD_EXIT_ART_MODE",
            "CONFIRMED_ON",
            "CONFIRMED_OFF",
            "ST_ART_MODE",
            "ST_SWITCH_OFF_AMBIGUOUS",
        ):
            assert hasattr(StateEvent, name)


class TestForceStateLifecycle:
    """C#16 — force_state must not wedge a transition or grow history forever."""

    def test_force_transitional_arms_the_timeout_clock(self) -> None:
        sm = TVStateMachine()
        sm.force_state(TVPowerState.POWERING_OFF, source="test")
        assert sm._transition_start > 0

    def test_forced_transitional_state_can_still_time_out(self) -> None:
        sm = TVStateMachine()
        start = time.monotonic()
        with patch(
            "samsung_frame_art_v2.core.state_machine.time.monotonic",
            return_value=start,
        ):
            sm.force_state(TVPowerState.POWERING_OFF, source="test")

        with patch(
            "samsung_frame_art_v2.core.state_machine.time.monotonic",
            return_value=start + const.POWER_TRANSITION_TIMEOUT + 1,
        ):
            sm.check_transition_timeout()

        assert sm.state is TVPowerState.UNKNOWN

    def test_force_stable_state_clears_the_timeout_clock(self) -> None:
        sm = TVStateMachine()
        sm.force_state(TVPowerState.POWERING_OFF, source="test")
        sm.force_state(TVPowerState.OFF, source="test")
        assert sm._transition_start == 0

    def test_history_is_trimmed(self) -> None:
        sm = TVStateMachine()
        for i in range(TVStateMachine.HISTORY_MAX_SIZE * 2 + 5):
            sm.force_state(
                TVPowerState.ON if i % 2 == 0 else TVPowerState.OFF,
                source="test",
            )
        assert len(sm.get_history()) == TVStateMachine.HISTORY_MAX_SIZE


class TestTimeoutConstantsComeFromConst:
    """C#19 — tuning const.py must actually change behaviour."""

    def test_power_timeout(self) -> None:
        assert (
            TVStateMachine.POWER_TRANSITION_TIMEOUT
            is const.POWER_TRANSITION_TIMEOUT
        )

    def test_art_timeout(self) -> None:
        assert (
            TVStateMachine.ART_MODE_TRANSITION_TIMEOUT
            is const.ART_MODE_TRANSITION_TIMEOUT
        )

    def test_values_unchanged(self) -> None:
        assert TVStateMachine.POWER_TRANSITION_TIMEOUT == 45.0
        assert TVStateMachine.ART_MODE_TRANSITION_TIMEOUT == 10.0
