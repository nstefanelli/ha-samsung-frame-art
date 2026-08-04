"""TV State Machine for robust state management.

Implements an event-driven state machine that handles TV power states
and transitions. This replaces time-based protection windows with
proper state transitions that ignore invalid events.

Key benefit: During POWERING_OFF state, WebSocket art_mode_changed
events are ignored (not in transition table), eliminating false
"TV turned on" events during shutdown.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Callable, Any

from ..const import (
    ART_MODE_TRANSITION_TIMEOUT as _ART_MODE_TRANSITION_TIMEOUT,
    POWER_TRANSITION_TIMEOUT as _POWER_TRANSITION_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


class TVPowerState(Enum):
    """TV power states.

    Stable states:
        OFF: TV is confirmed dark (panel off)
        ON: TV is on, displaying content
        ART_MODE: TV is in art mode (displaying artwork)
        STANDBY: "off-or-art" — SmartThings reports the switch off, but we
            have no evidence saying whether the panel is dark or lit with
            artwork. Neither `is_on` nor `is_off` (v3.3 tri-state, D1/C#14).
        UNKNOWN: Initial state before first status update

    Transitional states:
        POWERING_ON: Power on command sent, waiting for confirmation
        POWERING_OFF: Power off command sent, waiting for confirmation
        ENTERING_ART_MODE: Switching to art mode
        EXITING_ART_MODE: Exiting art mode to normal display
    """

    # Stable states
    OFF = auto()
    ON = auto()
    ART_MODE = auto()
    STANDBY = auto()
    UNKNOWN = auto()

    # Transitional states
    POWERING_ON = auto()
    POWERING_OFF = auto()
    ENTERING_ART_MODE = auto()
    EXITING_ART_MODE = auto()

    @property
    def is_transitional(self) -> bool:
        """Check if this is a transitional state."""
        return self in (
            TVPowerState.POWERING_ON,
            TVPowerState.POWERING_OFF,
            TVPowerState.ENTERING_ART_MODE,
            TVPowerState.EXITING_ART_MODE,
        )

    @property
    def is_on(self) -> bool:
        """Check if TV is in any 'on' state (including transitional).

        STANDBY is deliberately excluded: the panel may be lit with artwork
        or dark, and claiming either would be a guess (D1).
        """
        return self in (
            TVPowerState.ON,
            TVPowerState.ART_MODE,
            TVPowerState.ENTERING_ART_MODE,
            TVPowerState.EXITING_ART_MODE,
            TVPowerState.POWERING_ON,  # Optimistically consider as "on"
        )

    @property
    def is_off(self) -> bool:
        """Check if TV is definitely off.

        STANDBY is excluded for the same reason as `is_on` — it means
        "off-or-art", not "confirmed dark".
        """
        return self == TVPowerState.OFF

    @property
    def is_art_mode(self) -> bool:
        """Check if TV is in art mode."""
        return self == TVPowerState.ART_MODE


class StateEvent(Enum):
    """Events that can trigger state transitions.

    Command events (user-initiated):
        CMD_POWER_ON: User requested power on
        CMD_POWER_OFF: User requested power off
        CMD_ENTER_ART_MODE: User requested art mode
        CMD_EXIT_ART_MODE: User requested exit art mode

    Confirmation events (direct, authoritative observation of the TV):
        CONFIRMED_ON: TV's own REST API confirmed it is on
        CONFIRMED_OFF: TV's own REST API confirmed it is off

    WebSocket events:
        WS_ART_MODE_ON: WebSocket reports art mode on
        WS_ART_MODE_OFF: WebSocket reports art mode off

    SmartThings events (D1 evidence classification):
        ST_SWITCH_ON: switch='on' — TV is on
        ST_ART_MODE: switch='off' + fresh tvChannelName='art' — panel lit
            with artwork
        ST_SWITCH_OFF: switch='off' + fresh power draw < 2W — confirmed dark
        ST_SWITCH_OFF_AMBIGUOUS: switch='off' with no corroboration — could
            be dark or art; resolves per current state, never to ON

    Polling events:
        POLL_ON: Polling detected TV is on
        POLL_ART_MODE: Polling detected art mode

    Timeout events:
        TRANSITION_TIMEOUT: Transitional state timed out

    Removed in v3.3.0 (no producer, no future role — C#14/C#19):
    `CONFIRMED_ART_MODE`, `WS_GO_TO_STANDBY`, `POLL_OFF`, `CONNECTION_LOST`,
    `CONNECTION_RESTORED`. Connection lifecycle must never move power state
    (v3.2.1 invariant), and `POLL_OFF` duplicated `ST_SWITCH_OFF` while
    inviting exactly the ambiguous-off claim D1 forbids.
    """

    # Command events
    CMD_POWER_ON = auto()
    CMD_POWER_OFF = auto()
    CMD_ENTER_ART_MODE = auto()
    CMD_EXIT_ART_MODE = auto()

    # Confirmation events
    CONFIRMED_ON = auto()
    CONFIRMED_OFF = auto()

    # WebSocket events
    WS_ART_MODE_ON = auto()
    WS_ART_MODE_OFF = auto()

    # SmartThings events
    ST_SWITCH_ON = auto()
    ST_SWITCH_OFF = auto()
    ST_SWITCH_OFF_AMBIGUOUS = auto()
    ST_ART_MODE = auto()

    # Polling events
    POLL_ON = auto()
    POLL_ART_MODE = auto()

    # Timeout events
    TRANSITION_TIMEOUT = auto()


@dataclass
class StateContext:
    """Context data for state transitions.

    Provides additional information about the event source
    and any associated data.
    """

    timestamp: float = field(default_factory=time.monotonic)
    source: str = ""
    data: dict = field(default_factory=dict)


@dataclass
class StateHistoryEntry:
    """Entry in the state history log."""

    timestamp: float
    from_state: TVPowerState
    to_state: TVPowerState
    event: StateEvent
    source: str


class TVStateMachine:
    """State machine for robust TV state management.

    Key features:
    - Transitional states prevent conflicting operations
    - Events are ignored if not valid for current state
    - No time-based protection windows needed
    - Audit trail for debugging

    The state machine automatically ignores WebSocket art mode events
    during power-off transitions, solving the issue of false "TV turned on"
    events during shutdown.

    Example:
        def on_state_change(old, new):
            if old.is_off and new.is_on:
                fire_trigger("tv_turned_on")

        sm = TVStateMachine(on_state_change=on_state_change)

        # User powers off TV
        sm.handle_event(StateEvent.CMD_POWER_OFF)
        # State is now POWERING_OFF

        # WebSocket sends art_mode_off during shutdown - IGNORED
        sm.handle_event(StateEvent.WS_ART_MODE_OFF)
        # State still POWERING_OFF (event not in transition table)

        # SmartThings confirms power off
        sm.handle_event(StateEvent.ST_SWITCH_OFF)
        # State is now OFF
    """

    # Transition timeouts (seconds) — sourced from const.py so tuning there
    # actually changes behaviour (C#19).
    POWER_TRANSITION_TIMEOUT = _POWER_TRANSITION_TIMEOUT  # 45.0
    ART_MODE_TRANSITION_TIMEOUT = _ART_MODE_TRANSITION_TIMEOUT  # 10.0
    HISTORY_MAX_SIZE = 50

    def __init__(
        self,
        on_state_change: Callable[[TVPowerState, TVPowerState], None] | None = None,
    ):
        """Initialize state machine.

        Args:
            on_state_change: Optional callback when state changes.
                            Called with (old_state, new_state).
        """
        self._state = TVPowerState.UNKNOWN
        self._previous_stable_state = TVPowerState.UNKNOWN
        self._transition_start: float = 0
        self._on_state_change = on_state_change
        self._history: list[StateHistoryEntry] = []
        self._transitions = self._build_transition_table()

    @property
    def state(self) -> TVPowerState:
        """Current state."""
        return self._state

    @property
    def is_transitioning(self) -> bool:
        """Check if in a transitional state."""
        return self._state.is_transitional

    @property
    def is_in_transition(self) -> bool:
        """Alias for is_transitioning."""
        return self._state.is_transitional

    @property
    def is_on(self) -> bool:
        """Check if TV is in any 'on' state."""
        return self._state.is_on

    @property
    def is_off(self) -> bool:
        """Check if TV is definitely off."""
        return self._state.is_off

    @property
    def in_art_mode(self) -> bool:
        """Check if TV is in art mode."""
        return self._state.is_art_mode

    @property
    def previous_stable_state(self) -> TVPowerState:
        """Last stable (non-transitional) state."""
        return self._previous_stable_state

    @property
    def reported_state(self) -> TVPowerState:
        """Last confirmed state suitable for exposing to Home Assistant.

        Command events express intent, not an observation from the TV. Keep
        reporting the state that was confirmed before a transition until an
        authoritative event resolves it.
        """
        if self._state.is_transitional:
            return self._previous_stable_state
        return self._state

    def _set_state(
        self,
        new_state: TVPowerState,
        event: StateEvent,
        source: str,
    ) -> None:
        """Internal state setter with logging and callbacks."""
        if new_state == self._state:
            return

        old_state = self._state

        # Track previous stable state for recovery
        if not old_state.is_transitional:
            self._previous_stable_state = old_state

        self._state = new_state
        if not new_state.is_transitional:
            self._transition_start = 0

        # Record in history
        entry = StateHistoryEntry(
            timestamp=time.monotonic(),
            from_state=old_state,
            to_state=new_state,
            event=event,
            source=source,
        )
        self._history.append(entry)
        if len(self._history) > self.HISTORY_MAX_SIZE:
            self._history.pop(0)

        _LOGGER.info(
            "TV state: %s -> %s (event: %s, source: %s)",
            old_state.name,
            new_state.name,
            event.name,
            source,
        )

        if self._on_state_change:
            try:
                self._on_state_change(old_state, new_state)
            except Exception as err:
                _LOGGER.error("Error in state change callback: %s", err)

    def handle_event(
        self,
        event: StateEvent,
        context: StateContext | None = None,
    ) -> bool:
        """Process a state event.

        Args:
            event: The event to process
            context: Optional context with source and data

        Returns:
            True if the event caused a state transition
        """
        ctx = context or StateContext()
        source = ctx.source or event.name

        # Check for transition timeout first
        if self.is_transitioning:
            self._check_transition_timeout(source)

        # Dynamic rows win over the static table (their target depends on
        # runtime context), then fall back to the table.
        new_state = self._resolve_dynamic_transition(event)
        if new_state is None:
            new_state = self._transitions.get((self._state, event))

        if new_state is None:
            # Event not valid for current state - ignore silently
            if self.is_transitioning:
                _LOGGER.debug(
                    "Ignoring event %s during %s transition",
                    event.name,
                    self._state.name,
                )
            return False

        # Track transition start time for timeout detection
        if new_state.is_transitional:
            self._transition_start = time.monotonic()

        self._set_state(new_state, event, source)
        return True

    def _resolve_dynamic_transition(
        self, event: StateEvent
    ) -> TVPowerState | None:
        """Resolve transitions whose target depends on runtime context.

        Only one such row exists: an uncorroborated `switch=off` seen while a
        power-off is in flight. Where the TV ends up depends on where it
        started (verified live, D1):

        - from ART_MODE, a SmartThings switch.off takes the panel dark -> OFF
        - from anything else the Frame usually falls back to art, but we have
          no evidence either way -> STANDBY ("off-or-art")

        Returns None when no dynamic row applies, so the caller falls through
        to the static transition table.
        """
        if (
            self._state is TVPowerState.POWERING_OFF
            and event is StateEvent.ST_SWITCH_OFF_AMBIGUOUS
        ):
            if self._previous_stable_state is TVPowerState.ART_MODE:
                return TVPowerState.OFF
            return TVPowerState.STANDBY
        return None

    def _check_transition_timeout(self, source: str) -> None:
        """Check if current transition has timed out."""
        if not self.is_transitioning or self._transition_start == 0:
            return

        elapsed = time.monotonic() - self._transition_start
        timeout = (
            self.POWER_TRANSITION_TIMEOUT
            if self._state
            in (TVPowerState.POWERING_ON, TVPowerState.POWERING_OFF)
            else self.ART_MODE_TRANSITION_TIMEOUT
        )

        if elapsed > timeout:
            _LOGGER.warning(
                "State transition timeout: %s after %.1fs",
                self._state.name,
                elapsed,
            )
            # Resolve through the transition table. Power-command timeouts
            # intentionally become UNKNOWN; a timer is not evidence that the
            # command succeeded or failed. Art-mode transitions can safely
            # roll back to their known origin.
            recovery_state = self._transitions.get(
                (self._state, StateEvent.TRANSITION_TIMEOUT),
                TVPowerState.UNKNOWN,
            )
            self._set_state(
                recovery_state,
                StateEvent.TRANSITION_TIMEOUT,
                f"timeout_recovery_{source}",
            )

    def force_state(self, state: TVPowerState, source: str = "force") -> None:
        """Force a specific state (for initialization or recovery).

        Use sparingly - prefer handle_event for normal operation.
        """
        if state == self._state:
            return

        old_state = self._state
        if not old_state.is_transitional:
            self._previous_stable_state = old_state

        self._state = state
        # Arm the timeout clock when forcing INTO a transitional state;
        # leaving it at 0 disabled timeout recovery forever (C#16).
        self._transition_start = time.monotonic() if state.is_transitional else 0

        _LOGGER.info(
            "TV state forced: %s -> %s (source: %s)",
            old_state.name,
            state.name,
            source,
        )

        # Record in history with a pseudo-event
        entry = StateHistoryEntry(
            timestamp=time.monotonic(),
            from_state=old_state,
            to_state=state,
            event=StateEvent.CONFIRMED_ON,  # Use generic event
            source=f"forced_{source}",
        )
        self._history.append(entry)
        if len(self._history) > self.HISTORY_MAX_SIZE:
            self._history.pop(0)

        if self._on_state_change:
            try:
                self._on_state_change(old_state, state)
            except Exception as err:
                _LOGGER.error("Error in state change callback: %s", err)

    def get_history(self) -> list[StateHistoryEntry]:
        """Get recent state history for debugging."""
        return list(self._history)

    def get_stats(self) -> dict[str, Any]:
        """Get state machine statistics for diagnostics."""
        return {
            "current_state": self._state.name,
            "is_transitioning": self.is_transitioning,
            "previous_stable_state": self._previous_stable_state.name,
            "history_size": len(self._history),
            "last_transition": (
                self._history[-1].timestamp if self._history else None
            ),
        }

    def get_state_info(self) -> dict[str, Any]:
        """Alias for get_stats()."""
        return self.get_stats()

    def process_event(self, event: StateEvent) -> bool:
        """Process a state event (alias for handle_event).

        Args:
            event: The event to process

        Returns:
            True if the event caused a state transition
        """
        return self.handle_event(event)

    def check_transition_timeout(self) -> None:
        """Public method to check for transition timeout."""
        self._check_transition_timeout("poll")

    def _build_transition_table(
        self,
    ) -> dict[tuple[TVPowerState, StateEvent], TVPowerState]:
        """Build the state transition table.

        Events not in this table for a given state are ignored.
        This is the key to preventing false state changes during
        power-off transitions.

        One transition is NOT in this table because its target depends on
        `previous_stable_state`: `(POWERING_OFF, ST_SWITCH_OFF_AMBIGUOUS)`.
        See `_resolve_dynamic_transition()`.
        """
        return {
            # === FROM OFF ===
            (TVPowerState.OFF, StateEvent.CMD_POWER_ON): TVPowerState.POWERING_ON,
            (TVPowerState.OFF, StateEvent.CONFIRMED_ON): TVPowerState.ON,
            (TVPowerState.OFF, StateEvent.ST_SWITCH_ON): TVPowerState.ON,
            (TVPowerState.OFF, StateEvent.WS_ART_MODE_ON): TVPowerState.ART_MODE,
            (TVPowerState.OFF, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            (TVPowerState.OFF, StateEvent.ST_SWITCH_OFF_AMBIGUOUS): TVPowerState.OFF,
            (TVPowerState.OFF, StateEvent.POLL_ON): TVPowerState.ON,
            (TVPowerState.OFF, StateEvent.POLL_ART_MODE): TVPowerState.ART_MODE,
            # === FROM ON ===
            (TVPowerState.ON, StateEvent.CMD_POWER_OFF): TVPowerState.POWERING_OFF,
            (TVPowerState.ON, StateEvent.CMD_ENTER_ART_MODE): TVPowerState.ENTERING_ART_MODE,
            (TVPowerState.ON, StateEvent.CONFIRMED_OFF): TVPowerState.OFF,
            (TVPowerState.ON, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            (TVPowerState.ON, StateEvent.WS_ART_MODE_ON): TVPowerState.ART_MODE,
            (TVPowerState.ON, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            # An uncorroborated switch=off from ON means the Frame dropped to
            # art OR went dark, per its own power-off-behavior setting (D1).
            (TVPowerState.ON, StateEvent.ST_SWITCH_OFF_AMBIGUOUS): TVPowerState.STANDBY,
            (TVPowerState.ON, StateEvent.POLL_ART_MODE): TVPowerState.ART_MODE,
            # === FROM ART_MODE ===
            (TVPowerState.ART_MODE, StateEvent.CMD_POWER_OFF): TVPowerState.POWERING_OFF,
            (TVPowerState.ART_MODE, StateEvent.CMD_EXIT_ART_MODE): TVPowerState.EXITING_ART_MODE,
            (TVPowerState.ART_MODE, StateEvent.CMD_POWER_ON): TVPowerState.EXITING_ART_MODE,
            (TVPowerState.ART_MODE, StateEvent.CONFIRMED_OFF): TVPowerState.OFF,
            (TVPowerState.ART_MODE, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            # art_mode=off alone is ambiguous: the panel may be on an input,
            # fully off, or in standby. It is only decisive while handling an
            # explicit EXITING_ART_MODE command below.
            (TVPowerState.ART_MODE, StateEvent.POLL_ON): TVPowerState.ON,
            # An uncorroborated switch=off while already in art mode is the
            # NORMAL steady-state reading for a Frame in art — hold (D1).
            (TVPowerState.ART_MODE, StateEvent.ST_SWITCH_OFF_AMBIGUOUS): TVPowerState.ART_MODE,
            (TVPowerState.ART_MODE, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            # === FROM STANDBY ("off-or-art", panel unknown) ===
            (TVPowerState.STANDBY, StateEvent.CMD_POWER_ON): TVPowerState.POWERING_ON,
            # Confirmation required: from STANDBY the panel may be lit with
            # art, so a power-off is not instantly "dark" (v3.3, D1).
            (TVPowerState.STANDBY, StateEvent.CMD_POWER_OFF): TVPowerState.POWERING_OFF,
            (TVPowerState.STANDBY, StateEvent.CONFIRMED_ON): TVPowerState.ON,
            (TVPowerState.STANDBY, StateEvent.CONFIRMED_OFF): TVPowerState.OFF,
            (TVPowerState.STANDBY, StateEvent.ST_SWITCH_ON): TVPowerState.ON,
            (TVPowerState.STANDBY, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            (TVPowerState.STANDBY, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            (TVPowerState.STANDBY, StateEvent.ST_SWITCH_OFF_AMBIGUOUS): TVPowerState.STANDBY,
            (TVPowerState.STANDBY, StateEvent.WS_ART_MODE_ON): TVPowerState.ART_MODE,
            (TVPowerState.STANDBY, StateEvent.POLL_ON): TVPowerState.ON,
            (TVPowerState.STANDBY, StateEvent.POLL_ART_MODE): TVPowerState.ART_MODE,
            # === FROM POWERING_ON ===
            (TVPowerState.POWERING_ON, StateEvent.CONFIRMED_ON): TVPowerState.ON,
            (TVPowerState.POWERING_ON, StateEvent.CONFIRMED_OFF): TVPowerState.OFF,
            (TVPowerState.POWERING_ON, StateEvent.ST_SWITCH_ON): TVPowerState.ON,
            (TVPowerState.POWERING_ON, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            (TVPowerState.POWERING_ON, StateEvent.WS_ART_MODE_ON): TVPowerState.ART_MODE,
            (TVPowerState.POWERING_ON, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            (TVPowerState.POWERING_ON, StateEvent.POLL_ON): TVPowerState.ON,
            (TVPowerState.POWERING_ON, StateEvent.POLL_ART_MODE): TVPowerState.ART_MODE,
            (TVPowerState.POWERING_ON, StateEvent.TRANSITION_TIMEOUT): TVPowerState.UNKNOWN,
            (TVPowerState.POWERING_ON, StateEvent.CMD_POWER_OFF): TVPowerState.POWERING_OFF,
            # === FROM POWERING_OFF ===
            # IMPORTANT: WS_ART_MODE_ON and WS_ART_MODE_OFF are NOT in this table
            # This means they are IGNORED during power-off, solving the false
            # "TV turned on" problem when art mode exits during shutdown
            (TVPowerState.POWERING_OFF, StateEvent.CONFIRMED_OFF): TVPowerState.OFF,
            (TVPowerState.POWERING_OFF, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            # Escapes for "the power-off plainly did not take" (C#13). Without
            # these the machine sat in POWERING_OFF for the full timeout while
            # the TV was demonstrably on.
            (TVPowerState.POWERING_OFF, StateEvent.CONFIRMED_ON): TVPowerState.ON,
            (TVPowerState.POWERING_OFF, StateEvent.ST_SWITCH_ON): TVPowerState.ON,
            (TVPowerState.POWERING_OFF, StateEvent.CMD_POWER_ON): TVPowerState.POWERING_ON,
            # A Frame powering off usually lands in art. Fresh cloud art
            # evidence (switch=off + tvChannelName='art') resolves the
            # transition truthfully; WS art events stay excluded above because
            # they fire mid-shutdown without corroboration.
            (TVPowerState.POWERING_OFF, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            # (POWERING_OFF, ST_SWITCH_OFF_AMBIGUOUS) is resolved dynamically
            # in _resolve_dynamic_transition() — it depends on where we came
            # from, so it cannot live in this static table.
            (TVPowerState.POWERING_OFF, StateEvent.TRANSITION_TIMEOUT): TVPowerState.UNKNOWN,
            # === FROM ENTERING_ART_MODE ===
            (TVPowerState.ENTERING_ART_MODE, StateEvent.WS_ART_MODE_ON): TVPowerState.ART_MODE,
            (TVPowerState.ENTERING_ART_MODE, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            (TVPowerState.ENTERING_ART_MODE, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            (TVPowerState.ENTERING_ART_MODE, StateEvent.POLL_ART_MODE): TVPowerState.ART_MODE,
            (TVPowerState.ENTERING_ART_MODE, StateEvent.TRANSITION_TIMEOUT): TVPowerState.ON,
            (TVPowerState.ENTERING_ART_MODE, StateEvent.CMD_POWER_OFF): TVPowerState.POWERING_OFF,
            # === FROM EXITING_ART_MODE ===
            (TVPowerState.EXITING_ART_MODE, StateEvent.WS_ART_MODE_OFF): TVPowerState.ON,
            (TVPowerState.EXITING_ART_MODE, StateEvent.ST_SWITCH_ON): TVPowerState.ON,
            (TVPowerState.EXITING_ART_MODE, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            (TVPowerState.EXITING_ART_MODE, StateEvent.POLL_ON): TVPowerState.ON,
            (TVPowerState.EXITING_ART_MODE, StateEvent.CONFIRMED_ON): TVPowerState.ON,
            (TVPowerState.EXITING_ART_MODE, StateEvent.TRANSITION_TIMEOUT): TVPowerState.ART_MODE,
            (TVPowerState.EXITING_ART_MODE, StateEvent.CMD_POWER_OFF): TVPowerState.POWERING_OFF,
            # === FROM UNKNOWN ===
            (TVPowerState.UNKNOWN, StateEvent.CONFIRMED_ON): TVPowerState.ON,
            (TVPowerState.UNKNOWN, StateEvent.CONFIRMED_OFF): TVPowerState.OFF,
            (TVPowerState.UNKNOWN, StateEvent.ST_SWITCH_ON): TVPowerState.ON,
            (TVPowerState.UNKNOWN, StateEvent.ST_SWITCH_OFF): TVPowerState.OFF,
            (TVPowerState.UNKNOWN, StateEvent.WS_ART_MODE_ON): TVPowerState.ART_MODE,
            (TVPowerState.UNKNOWN, StateEvent.ST_ART_MODE): TVPowerState.ART_MODE,
            # No prior state to lean on: "switch=off, panel unknown" is
            # exactly what STANDBY now means (D1).
            (TVPowerState.UNKNOWN, StateEvent.ST_SWITCH_OFF_AMBIGUOUS): TVPowerState.STANDBY,
            (TVPowerState.UNKNOWN, StateEvent.POLL_ON): TVPowerState.ON,
            (TVPowerState.UNKNOWN, StateEvent.POLL_ART_MODE): TVPowerState.ART_MODE,
            (TVPowerState.UNKNOWN, StateEvent.CMD_POWER_ON): TVPowerState.POWERING_ON,
            (TVPowerState.UNKNOWN, StateEvent.CMD_POWER_OFF): TVPowerState.POWERING_OFF,
        }
