"""DataUpdateCoordinator for Samsung Frame TV v2.

Refactored to use modular architecture with:
- core/state_machine.py for event-driven state management
- core/retry.py for exponential backoff with jitter
- api/smartthings.py for SmartThings API with retries
- api/websocket.py for WebSocket connection management
- api/art_mode.py for Art Mode API with backoff
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import wakeonlan

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_DEVICE_ID, CONF_TYPE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .core.state_machine import TVStateMachine, TVPowerState, StateEvent
from .core.st_entry import (
    _get_smartthings_data,
    _is_usable_st_entry,
    _usable_st_entry_owning,
)
from .samsungtvws.async_rest import SamsungTVAsyncRest
from .core.retry import BackoffConfig
from .api.smartthings import SmartThingsClient, SmartThingsConfig
from .api.websocket import WebSocketManager, WebSocketConfig
from .api.art_mode import ArtModeAPI, ArtModeConfig

from .const import (
    CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING,
    LOCAL_POWER_TIMEOUT, LOCAL_UNREACHABLE_OFF_POLLS,
    SOURCE_SEQUENCE_KEY_INTERVAL, SOURCE_SEQUENCE_MAX_STEPS, SOURCE_NOOP,
    LOCAL_POWER_OFF_MAX_HOLD, LOCAL_POWER_OFF_POLL_INTERVAL, WOL_PACKET_REPEATS,
    POWER_SOURCE_LOCAL,
    DOMAIN, CONF_HOST, CONF_MAC, CONF_PORT, CONF_TOKEN_FILE,
    CONF_UPDATE_INTERVAL, CONF_SOURCE_LIST, CONF_SMARTTHINGS_DEVICE_ID,
    DEFAULT_PORT, DEFAULT_UPDATE_INTERVAL, DEFAULT_SOURCE_LIST,
    ST_SOURCE_MAP, ArtModeStatus, TVState,
    ART_CONFIRMATION_MAX_AGE,
    ATTR_ARTWORK_LIST, ATTR_CURRENT_ARTWORK, ATTR_ART_MODE_STATUS,
    ATTR_TV_STATE, ATTR_SLIDESHOW_STATUS,
    ATTR_LOCAL_DATA_STALE, ATTR_PENDING_COMMAND, ATTR_PANEL_STATE,
    ATTR_POWER_SOURCE_OF_TRUTH,
    PANEL_STATE_ON, PANEL_STATE_ART, PANEL_STATE_DARK, PANEL_STATE_UNKNOWN,
    POWER_SOURCE_SMARTTHINGS, POWER_SOURCE_WEBSOCKET, POWER_SOURCE_CACHED,
    REST_API_PORT, REST_API_TIMEOUT,
    MAX_CONNECTION_FAILURES, OFF_UPDATE_INTERVAL, TRANSITIONAL_UPDATE_INTERVAL,
    COMMAND_DEBOUNCE_SECONDS,
    DEFAULT_SLIDESHOW_DURATION, DEFAULT_SLIDESHOW_SHUFFLE, DEFAULT_SLIDESHOW_CATEGORY,
    TRIGGER_ART_MODE_ON, TRIGGER_ART_MODE_OFF, TRIGGER_ARTWORK_CHANGED,
    TRIGGER_TV_TURNED_ON, TRIGGER_TV_TURNED_OFF,
    BACKOFF_INITIAL_DELAY, BACKOFF_MAX_DELAY, BACKOFF_MULTIPLIER, BACKOFF_JITTER,
    ST_MAX_RETRIES, ST_MIN_STATUS_INTERVAL,
    ST_HEALTH_CACHE_TTL, MAC_DISCOVERY_RETRY_INTERVAL, MAC_DISCOVERY_TIMEOUT,
    ST_EVIDENCE_MAX_AGE, ST_POWER_REPORT_MAX_AGE, ST_DARK_POWER_THRESHOLD_W,
    FORCED_HEALTH_MIN_INTERVAL, FORCED_HEALTH_MIN_POLLS,
    ST_UNREADABLE_GRACE_POLLS, NO_EVIDENCE_ISSUE_THRESHOLD,
    WS_PAIRING_ISSUE_THRESHOLD, identity_root, token_file_path,
)
from .core.errors import CommandError, AuthenticationError

_LOGGER = logging.getLogger(__name__)
_ST_POWER_EDGE_MAX_AGE = max(120.0, ST_HEALTH_CACHE_TTL * 2)
# Bound on how long async_shutdown() waits for the WebSocket teardown. Since
# v3.3 `disconnect()` serialises on the manager's connect lock, so it can queue
# behind an in-flight connect (2 x connect_timeout = 30s) — wait a little
# longer than that, then give up rather than hanging HA's shutdown (W#4).
_SHUTDOWN_DISCONNECT_TIMEOUT = 35.0


@dataclass(frozen=True)
class _SmartThingsPowerEvidence:
    """A D1 classification of one SmartThings /status document.

    `state` is the panel state the evidence supports (`TVState.STANDBY` means
    "off-or-art, panel unknown"), `event` is the state-machine event that
    expresses it, and `observed_at` is the capability timestamp that decided
    the classification — used for edge ordering, never for the classification
    itself.
    """

    state: TVState
    observed_at: float | None
    event: StateEvent


@dataclass
class _PollEvidence:
    """What one SmartThings poll established.

    `state` is populated only for evidence that survived every freshness and
    health gate, i.e. evidence that was actually dispatched to the state
    machine. `established` is the narrower claim that the dispatch actually
    *decided* the reported state — an event the table ignored, or an
    ambiguous document merely held against an existing state, is dispatched
    but establishes nothing (C1). `cloud_contact` records that SmartThings
    answered at all — the difference between "we could not read the TV" and
    "we could not reach the cloud", which is what separates a describable
    state from `UpdateFailed` (D3).
    """

    state: TVState | None = None
    established: bool = False
    offline: bool = False
    cloud_contact: bool = False


class SamsungFrameCoordinator(DataUpdateCoordinator):
    """Coordinator for Samsung Frame TV data updates.

    Uses modular architecture with dedicated components for:
    - State management (TVStateMachine)
    - SmartThings API (SmartThingsClient)
    - WebSocket connections (WebSocketManager)
    - Art Mode API (ArtModeAPI)
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        st_data: Any,
        st_entry_id: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self.entry = entry
        self._host = entry.data[CONF_HOST]
        self._mac = entry.data.get(CONF_MAC)
        self._port = entry.data.get(CONF_PORT, DEFAULT_PORT)
        # Identity root (D4): what the device registry, the entity unique_ids
        # and — for entries created since v3.3 — the token filename hang off.
        self._identity_root = identity_root(entry.data)
        # Entries created before v3.3 carry a host-based token path and MUST
        # keep it (moving the file unpairs the WebSocket). Only an entry with
        # no stored path at all derives one, and it derives the new shape.
        self._token_file = entry.data.get(CONF_TOKEN_FILE) or token_file_path(
            hass, self._identity_root
        )

        # SmartThings configuration
        self._st_device_id = entry.data.get(CONF_SMARTTHINGS_DEVICE_ID)
        self._st_entry_id = st_entry_id
        # C15: set once we have asked HA to reload us onto a re-added
        # SmartThings account, so a later poll cannot queue a second reload.
        self._st_rebind_reload_scheduled = False
        self._st_enabled = bool(st_data and self._st_device_id and st_entry_id)

        # Local-only mode (v3.5): no SmartThings, so the TV's own REST
        # PowerState is the power evidence. This is a deliberate, opt-out
        # exception to the "no background 8001 read" rule — see CLAUDE.md.
        self._local_power_polling = bool(
            entry.options.get(CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING)
        )
        self._local_unreachable_polls = 0

        # Initialize state machine. The callback only notifies listeners
        # (C#17); it must never publish a data dict, because the dict for the
        # poll in progress does not exist yet.
        self._state_machine = TVStateMachine(
            on_state_change=self._on_state_change
        )

        # Initialize SmartThings client
        self._st_client: SmartThingsClient | None = None
        if self._st_enabled:
            self._st_client = SmartThingsClient(
                hass,
                SmartThingsConfig(
                    device_id=self._st_device_id,
                    entry_id=st_entry_id,
                    retry_config=BackoffConfig(
                        initial_delay=BACKOFF_INITIAL_DELAY,
                        max_delay=BACKOFF_MAX_DELAY,
                        multiplier=BACKOFF_MULTIPLIER,
                        jitter_factor=BACKOFF_JITTER,
                        max_retries=ST_MAX_RETRIES,
                    ),
                    min_status_interval=ST_MIN_STATUS_INTERVAL,
                    health_cache_ttl=ST_HEALTH_CACHE_TTL,
                ),
            )

        # Initialize WebSocket manager
        self._ws_manager = WebSocketManager(
            hass,
            WebSocketConfig(
                host=self._host,
                port=self._port,
                token_file=self._token_file,
                name="HomeAssistant",
            ),
            on_art_event=self._on_art_event,
            on_connection_change=self._on_connection_change,
            on_pairing_failure=self._on_ws_pairing_failure,
        )

        # Art Mode API is bound to the manager, not a client instance: it
        # resolves the live art client per call, so it survives reconnects
        # without rebinding (a cached client would drive the old, closed
        # connection forever).
        self._art_api = ArtModeAPI(
            self._ws_manager,
            ArtModeConfig(
                backoff_config=BackoffConfig(
                    initial_delay=BACKOFF_INITIAL_DELAY,
                    max_delay=BACKOFF_MAX_DELAY,
                    multiplier=BACKOFF_MULTIPLIER,
                    jitter_factor=BACKOFF_JITTER,
                )
            ),
        )

        # State cache (from old coordinator for compatibility)
        self._art_mode_supported: bool | None = None
        self._artwork_list: list[dict] = []
        # Whether `_artwork_list` reflects an actual read of the gallery.
        # Without this an empty list means both "nothing there" and "never
        # looked", and the count sensor published a confident 0 for both
        # (C10, and C17 for the connected-but-not-in-art case).
        self._artwork_list_observed = False
        self._current_artwork: dict | None = None
        self._slideshow_status: dict | None = None

        # Source tracking
        self._default_source_list = entry.options.get(CONF_SOURCE_LIST, DEFAULT_SOURCE_LIST.copy())
        self._st_source_list: list[str] = []
        self._st_source_map: dict[str, str] = {}
        self._current_source: str | None = None
        self._st_input_source: str | None = None

        # Additional state
        self._art_brightness: int | None = None
        self._motion_sensitivity: str | None = None
        self._ambient_brightness: int | None = None
        self._volume_level: int | None = None
        # None until mute is actually observed: False here rendered an
        # unknown mute state as "definitely not muted" (P#20).
        self._is_muted: bool | None = None

        # Polling intervals
        self._default_update_interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        self._off_update_interval = OFF_UPDATE_INTERVAL

        # Connection health
        self._last_successful_update: float = 0
        self._connection_failures: int = 0

        # SmartThings degradation tracking (log/repair once per streak)
        self._st_auth_failed = False
        self._st_using_runtime_fallback = False
        self._last_st_power_timestamp: float | None = None
        # Positive-evidence tracking for the auth Repairs issue (S#6): the
        # issue clears only when a SmartThings call actually succeeded, not
        # merely because nothing raised.
        self._last_st_success_seen: float | None = None

        # Forced-health rate limiting (C#5)
        self._last_forced_health_time: float = 0.0
        self._last_forced_health: bool | None = None
        self._polls_since_forced_health: int = 0

        # Evidence-loss accounting (S#4 grace + C#5 repairs issue)
        self._unreadable_polls: int = 0
        self._no_evidence_polls: int = 0
        self._no_evidence_issue_active = False

        # WebSocket pairing-loss Repairs issue (P#16)
        self._ws_pairing_issue_active = False

        # Where the currently reported power state came from (D2 attribute)
        self._power_truth_source: str = POWER_SOURCE_CACHED
        # When the panel was last POSITIVELY observed to be lit and showing
        # art. Distinct from the state machine's ART_MODE, which is a memory
        # that survives the panel going dark (C1).
        self._art_confirmed_at: float | None = None

        # Command debouncing (lock serializes the check-sleep-set sequence;
        # unlocked concurrent callers would all pass together)
        self._last_command_time: float = 0
        self._command_lock = asyncio.Lock()

        # MAC auto-discovery (for WoL when config entry has no MAC).
        # `None` (not 0) means "never attempted": `time.monotonic()`'s
        # reference point is undefined and can legitimately be small (e.g. a
        # freshly booted CI runner or container), so `0` would collide with
        # a real elapsed-time value and wrongly rate-limit the very first
        # attempt for the rest of MAC_DISCOVERY_RETRY_INTERVAL.
        self._last_mac_discovery_attempt: float | None = None

        # State tracking for triggers
        self._previous_tv_state: TVState | None = None
        self._previous_art_mode_status: ArtModeStatus | None = None
        self._previous_artwork_id: str | None = None
        self._device_id: str | None = None

        super().__init__(
            hass, _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{self._host}",
            update_interval=timedelta(seconds=self._default_update_interval),
        )

    # =========================================================================
    # Properties
    # =========================================================================

    @property
    def host(self) -> str:
        return self._host

    @property
    def mac(self) -> str | None:
        return self._mac

    @property
    def port(self) -> int:
        return self._port

    @property
    def art_mode_supported(self) -> bool:
        return self._art_mode_supported or False

    @property
    def art_mode_status(self) -> ArtModeStatus:
        """Art mode as an evidence-backed tri-state (C#15).

        Only a confirmed ART_MODE is `on` and only a confirmed ON is `off`.
        OFF, STANDBY ("off-or-art") and UNKNOWN all mean "we cannot say", and
        so does any transitional state whose previous stable state was
        UNKNOWN — `reported_state` already resolves those to UNKNOWN.
        """
        state = self._state_machine.reported_state
        if state == TVPowerState.ART_MODE:
            return ArtModeStatus.ON
        if state == TVPowerState.ON:
            return ArtModeStatus.OFF
        return ArtModeStatus.UNAVAILABLE

    @property
    def panel_state(self) -> str:
        """What the panel is physically doing: on | art | dark | unknown."""
        return {
            TVState.ON: PANEL_STATE_ON,
            TVState.ART_MODE: PANEL_STATE_ART,
            TVState.OFF: PANEL_STATE_DARK,
        }.get(self.tv_state, PANEL_STATE_UNKNOWN)

    @property
    def power_source_of_truth(self) -> str:
        """Which source last established the reported power state."""
        return self._power_truth_source

    @property
    def art_panel_confirmed(self) -> bool:
        """Is this panel confirmed lit and showing art *right now*?

        `art_mode_status == ON` is the state machine's memory: on a model
        that cannot separate art from dark (the LS03B reports no
        `powerConsumption` and its `tvChannelName` has been blank since
        2025-12-29) it survives the panel going dark, because every
        subsequent `switch=off` is ambiguous and can only be held. This
        property is the narrower question a wake-capable command has to ask,
        and only a positive sighting can answer it: entering art over the
        WebSocket, an art-API read, or a fresh `tvChannelName=art` document.
        Any later observation that does not see a lit art panel revokes it.
        """
        if self.tv_state != TVState.ART_MODE:
            return False
        if self._art_confirmed_at is None:
            return False
        return time.time() - self._art_confirmed_at <= ART_CONFIRMATION_MAX_AGE

    def _note_art_confirmed(self) -> None:
        """Record a positive sighting of a lit art panel."""
        self._art_confirmed_at = time.time()

    def _revoke_art_confirmation(self) -> None:
        """Forget an earlier sighting: this observation did not see art."""
        self._art_confirmed_at = None

    @property
    def pending_command(self) -> str | None:
        """The command whose confirmation the coordinator is waiting on."""
        return {
            TVPowerState.POWERING_ON: "power_on",
            TVPowerState.POWERING_OFF: "power_off",
            TVPowerState.ENTERING_ART_MODE: "enter_art_mode",
            TVPowerState.EXITING_ART_MODE: "exit_art_mode",
        }.get(self._state_machine.state)

    @property
    def tv_state(self) -> TVState:
        state = self._state_machine.reported_state
        state_map = {
            TVPowerState.OFF: TVState.OFF,
            TVPowerState.ON: TVState.ON,
            TVPowerState.ART_MODE: TVState.ART_MODE,
            TVPowerState.STANDBY: TVState.STANDBY,
            TVPowerState.UNKNOWN: TVState.UNKNOWN,
        }
        return state_map.get(state, TVState.UNKNOWN)

    @property
    def artwork_list(self) -> list[dict]:
        return self._artwork_list

    @property
    def current_artwork(self) -> dict | None:
        return self._current_artwork

    @property
    def artwork_count(self) -> int | None:
        """How many artworks are on the TV, or None if we have not looked.

        The gallery is only fetched while the panel is in art mode, so a
        powered TV sitting on an HDMI input has no gallery data even with a
        healthy WebSocket — measured live 2026-08-23 against a TV holding 41
        artworks (C17).
        """
        if not self._artwork_list_observed:
            return None
        return len(self._artwork_list)

    def _note_artwork_list(self, artwork_list: list[dict]) -> None:
        """Record a real observation of the gallery."""
        self._artwork_list = artwork_list
        self._artwork_list_observed = True

    @property
    def slideshow_status(self) -> dict | None:
        return self._slideshow_status

    @property
    def is_connected(self) -> bool:
        return self._ws_manager.is_connected

    @property
    def source_list(self) -> list[str]:
        if self._st_source_list:
            sources = ["Art Mode"]
            for source in self._st_source_list:
                if source not in sources:
                    sources.append(source)
            return sources
        return list(self._default_source_list.keys())

    @property
    def current_source(self) -> str | None:
        if self.art_mode_status == ArtModeStatus.ON:
            return "Art Mode"
        if self._st_enabled and self._st_input_source:
            if self._st_source_map and self._st_input_source in self._st_source_map:
                return self._st_source_map[self._st_input_source]
            return ST_SOURCE_MAP.get(self._st_input_source, self._st_input_source)
        return self._current_source

    @property
    def art_brightness(self) -> int | None:
        return self._art_brightness

    @property
    def motion_sensitivity(self) -> str | None:
        return self._motion_sensitivity

    @property
    def ambient_brightness(self) -> int | None:
        return self._ambient_brightness

    @property
    def smartthings_enabled(self) -> bool:
        return self._st_enabled

    @property
    def local_only(self) -> bool:
        """True when running without SmartThings (v3.5)."""
        return not self._st_enabled

    @property
    def local_power_polling(self) -> bool:
        """True when local-only mode reads the TV's REST PowerState."""
        return self.local_only and self._local_power_polling

    @property
    def connection_failures(self) -> int:
        return self._connection_failures

    @property
    def art_api_consecutive_errors(self) -> int:
        return self._art_api.failure_count if self._art_api else 0

    @property
    def art_api_backoff_active(self) -> bool:
        return self._art_api.is_in_backoff if self._art_api else False

    @property
    def last_successful_update(self) -> float:
        return self._last_successful_update

    @property
    def default_update_interval(self) -> int:
        return self._default_update_interval

    @property
    def off_update_interval(self) -> int:
        return self._off_update_interval

    @property
    def volume_level(self) -> int | None:
        return self._volume_level

    @property
    def is_muted(self) -> bool | None:
        """Mute state, or None while it has never been observed."""
        return self._is_muted

    # =========================================================================
    # Event Handlers
    # =========================================================================

    def _build_data(self, *, local_data_stale: bool = False) -> dict[str, Any]:
        """Build the published data dict from the current properties.

        Every success path returns this (C#18): before v3.3 several early
        returns published a dict that disagreed with the properties entities
        actually read, and diagnostics serialised whichever was wrong.
        """
        return {
            ATTR_TV_STATE: self.tv_state,
            ATTR_ART_MODE_STATUS: self.art_mode_status,
            ATTR_CURRENT_ARTWORK: self._current_artwork,
            ATTR_ARTWORK_LIST: self._artwork_list,
            ATTR_SLIDESHOW_STATUS: self._slideshow_status,
            ATTR_LOCAL_DATA_STALE: local_data_stale,
            ATTR_PENDING_COMMAND: self.pending_command,
            ATTR_PANEL_STATE: self.panel_state,
            ATTR_POWER_SOURCE_OF_TRUTH: self.power_source_of_truth,
        }

    def _on_state_change(
        self, old_state: TVPowerState, new_state: TVPowerState
    ) -> None:
        """Notify entities when the state machine moves (C#17).

        Deliberately `async_update_listeners()` and not
        `async_set_updated_data()`: the latter would republish a stale dict
        and flip `last_update_success` to True without a successful poll.
        """
        try:
            self.async_update_listeners()
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.debug("Listener notification failed: %s", err)

    def _on_art_event(self, event: str, data: dict) -> None:
        """Handle art mode events from WebSocket."""
        # Thread-dispatched callbacks can already be queued when an orderly
        # disconnect starts. Never let a dead session mutate current state.
        if not self._ws_manager.is_connected:
            _LOGGER.debug("Ignoring queued art event after disconnect: %s", event)
            return

        _LOGGER.debug("Art event: %s, data: %s", event, data)

        if event == "art_mode_changed":
            status = str(data.get("status") or "").lower()
            previous = self._state_machine.state
            if status == "on":
                # Use state machine - it will ignore if in transitional state
                self._state_machine.process_event(StateEvent.WS_ART_MODE_ON)
                if (
                    previous != TVPowerState.ART_MODE
                    and self._state_machine.state == TVPowerState.ART_MODE
                ):
                    # Reset art API backoff so next poll does full fetch
                    if self._art_api:
                        self._art_api.reset_backoff()
                    self._power_truth_source = POWER_SOURCE_WEBSOCKET
                    self._note_art_confirmed()
                    self._fire_trigger_event(TRIGGER_ART_MODE_ON)
            elif status == "off":
                self._state_machine.process_event(StateEvent.WS_ART_MODE_OFF)
                if (
                    previous != TVPowerState.ON
                    and self._state_machine.state == TVPowerState.ON
                ):
                    self._power_truth_source = POWER_SOURCE_WEBSOCKET
                    self._revoke_art_confirmation()
                    self._fire_trigger_event(TRIGGER_ART_MODE_OFF)
            # Sync the trigger baseline: without this the next poll's
            # _check_and_fire_triggers re-derives the same transition and
            # fires the identical trigger a second time.
            self._previous_art_mode_status = self.art_mode_status
            # Property-only notification: never republish a stale dict (C#9).
            self.async_update_listeners()

        elif event == "content_changed":
            content_id = data.get("content_id")
            if content_id:
                previous_id = self._previous_artwork_id
                self._current_artwork = {"content_id": content_id}
                changed = previous_id is not None and content_id != previous_id
                # Advance the baseline only when the trigger actually fired.
                # Suppressing the event during a transition while advancing
                # the baseline anyway meant the poll-side detector then saw
                # no delta either, and `artwork_changed` was dropped rather
                # than deferred (C12).
                if not changed or self._fire_trigger_event(
                    TRIGGER_ARTWORK_CHANGED
                ):
                    self._previous_artwork_id = content_id
                self.async_update_listeners()

    def _on_ws_pairing_failure(self, streak: int) -> None:
        """Surface a lost Samsung WebSocket pairing as a Repairs issue (P#16).

        Nothing in Home Assistant could previously tell the user that the TV
        is refusing the handshake: art data just froze and the WS sensors sat
        at "disconnected" forever. There is no fixable flow — deleting the
        token file and re-pairing needs someone standing in front of the TV to
        accept the prompt — so this is an instructions-only issue.
        """
        if streak < WS_PAIRING_ISSUE_THRESHOLD or self._ws_pairing_issue_active:
            return
        self._ws_pairing_issue_active = True
        _LOGGER.warning(
            "The TV at %s has refused the WebSocket handshake %d times in a "
            "row (ms.channel.timeOut/unauthorized); art-mode features are "
            "unavailable until it is re-paired",
            self._host,
            streak,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"websocket_unauthorized_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="websocket_unauthorized",
            translation_placeholders={
                "host": str(self._host),
                "token_file": str(self._token_file),
            },
        )

    def _clear_ws_pairing_issue(self) -> None:
        """Drop the pairing issue once the TV accepts us again."""
        if not self._ws_pairing_issue_active:
            return
        self._ws_pairing_issue_active = False
        ir.async_delete_issue(
            self.hass, DOMAIN, f"websocket_unauthorized_{self.entry.entry_id}"
        )

    def _on_connection_change(self, connected: bool) -> None:
        """Handle WebSocket connection state changes."""
        if connected:
            self._art_mode_supported = True
            # A completed handshake is proof the pairing is good again.
            self._clear_ws_pairing_issue()
        else:
            # The art WS is the only source for artwork data; without it the
            # cached values would be presented as fresh indefinitely.
            self._clear_art_caches()
        # A live socket proves transport reachability, not panel power. Power
        # state changes only from SmartThings or art-status observations.
        _LOGGER.debug("WebSocket connection changed: connected=%s", connected)

    def _clear_art_caches(self) -> None:
        """Drop art-mode data that can no longer be trusted."""
        self._artwork_list = []
        self._artwork_list_observed = False
        self._current_artwork = None
        self._slideshow_status = None
        self._art_brightness = None

    @staticmethod
    def _parse_st_timestamp(value: Any) -> float | None:
        """Convert a SmartThings ISO capability timestamp to epoch seconds."""
        if not isinstance(value, str) or not value:
            return None
        try:
            observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        return observed.timestamp()

    @staticmethod
    def _is_recent_observation(
        observed_at: float | None, max_age: float
    ) -> bool:
        """Is a capability timestamp recent enough to be a discriminator?

        Used for the D1 corroborators (`tvChannelName`, `powerConsumption`),
        which report the time of the last CHANGE — a value whose timestamp is
        months old says nothing about the panel right now.
        """
        if observed_at is None:
            return False
        age = time.time() - observed_at
        return -300.0 <= age <= max_age

    def _is_fresh_st_power_edge(
        self, evidence: _SmartThingsPowerEvidence
    ) -> bool:
        """Require an ordered or recent capability observation for an edge."""
        if evidence.observed_at is None:
            return False
        if self._last_st_power_timestamp is not None:
            return evidence.observed_at > self._last_st_power_timestamp
        age = time.time() - evidence.observed_at
        return -300.0 <= age <= _ST_POWER_EDGE_MAX_AGE

    def _is_ordered_after_command(
        self, evidence: _SmartThingsPowerEvidence
    ) -> bool:
        """May this evidence resolve the transition now in flight? (C2)

        The confirm/escape rows — `(POWERING_ON, ST_SWITCH_OFF) -> OFF` and
        `(POWERING_OFF, ST_SWITCH_ON) -> ON` — are non-edge dispatches:
        during POWERING_ON the reported state is still the previous stable
        OFF, so an OFF-classified document is "OFF vs OFF" and used to sail
        through every freshness check. The post-command refresh lands ~1-2s
        after the cloud command, inside SmartThings' shadow-propagation lag,
        and can be served the identical pre-command document — which then
        resolves the transition straight back to where it started.

        A transition entered by any route other than a dispatched event has
        no command instant to order against; leave those alone.
        """
        started_at = self._state_machine.transition_started_at
        if started_at is None:
            return True
        if evidence.observed_at is None:
            return False
        return evidence.observed_at > started_at

    def _accepts_power_edge(
        self, evidence: _SmartThingsPowerEvidence, *, power_edge: bool
    ) -> bool:
        """Decide whether a power-class change may be applied (C#4).

        While a transition is in flight the ordering rule below applies to
        ALL evidence, edge or not (C2).

        From UNKNOWN there is nothing to order against: the first observation
        is a BASELINE, not an edge, so its age is irrelevant (a TV that has
        been on for ten minutes carries a ten-minute-old switch timestamp and
        was previously unrecognisable forever after an HA restart). A powered
        claim still needs *a* timestamp — untimestamped data, i.e.
        runtime_data, may never create a powered state (S#1).
        """
        if self._state_machine.is_transitioning:
            return self._is_ordered_after_command(evidence)
        if not power_edge:
            return True
        if self.tv_state == TVState.UNKNOWN:
            if evidence.state in (TVState.ON, TVState.ART_MODE):
                return evidence.observed_at is not None
            return True
        return self._is_fresh_st_power_edge(evidence)

    def _should_force_health(
        self, *, candidate_powered: bool, power_edge: bool
    ) -> bool:
        """Whether to spend an uncached, backoff-bypassing health read.

        Wake safety is unchanged: any powered candidate or power-class edge
        always forces a fresh ONLINE check. What is rate limited (C#5) is the
        *recovery* re-read taken while stuck in UNKNOWN/STANDBY with unpowered
        evidence — that one used to fire on every poll and generated exactly
        the API load that kept recovery from happening.
        """
        if candidate_powered or power_edge:
            return True
        if self.tv_state not in (TVState.UNKNOWN, TVState.STANDBY):
            return False
        self._polls_since_forced_health += 1
        if (
            time.monotonic() - self._last_forced_health_time
            < FORCED_HEALTH_MIN_INTERVAL
        ):
            return False
        return self._polls_since_forced_health >= FORCED_HEALTH_MIN_POLLS

    async def _async_forced_health(self) -> bool | None:
        """Uncached, backoff-bypassing health read — at most one per 15s.

        The result of a real forced read is reused inside that window (C#5).
        Wake safety is unaffected: the value still came from a read that
        bypassed both the health cache and the failure backoff, it is just
        allowed to be a few seconds old instead of being re-fetched on every
        poll of a TV that keeps failing to resolve.
        """
        now = time.monotonic()
        if (
            self._last_forced_health_time
            and now - self._last_forced_health_time < FORCED_HEALTH_MIN_INTERVAL
        ):
            return self._last_forced_health
        result = await self._st_client.async_is_online(force=True)
        self._last_forced_health_time = time.monotonic()
        self._last_forced_health = result
        self._polls_since_forced_health = 0
        return result

    def _note_st_success(self) -> bool:
        """Did a SmartThings call actually succeed during this poll? (S#6)

        `last_success_time` only advances on a parseable 2xx, so this is
        positive evidence — unlike "no exception was raised", which is also
        true when every call short-circuited on backoff and runtime_data
        supplied the answer.
        """
        if not self._st_client:
            return False
        latest = getattr(self._st_client, "last_success_time", None)
        if not isinstance(latest, (int, float)):
            return False
        if (
            self._last_st_success_seen is not None
            and latest <= self._last_st_success_seen
        ):
            return False
        self._last_st_success_seen = latest
        return True

    def _remember_st_power_evidence(
        self, evidence: _SmartThingsPowerEvidence
    ) -> None:
        """Retain the newest accepted capability observation for ordering."""
        if evidence.observed_at is None:
            return
        if (
            self._last_st_power_timestamp is None
            or evidence.observed_at > self._last_st_power_timestamp
        ):
            self._last_st_power_timestamp = evidence.observed_at

    # =========================================================================
    # Trigger Events
    # =========================================================================

    def _get_device_id(self) -> str | None:
        """Get the device registry ID for this TV.

        Looked up by the identity root, not the host: `async_migrate_entry`
        rewrote the identifiers, and a host lookup here would silently return
        None afterwards — which means every device trigger stops firing (the
        events carry this device_id).
        """
        if self._device_id is not None:
            return self._device_id
        device_registry = dr.async_get(self.hass)
        device = device_registry.async_get_device(
            identifiers={(DOMAIN, self._identity_root)}
        )
        if device:
            self._device_id = device.id
        return self._device_id

    def _fire_trigger_event(self, trigger_type: str) -> bool:
        """Fire a device trigger event. Returns whether it actually fired.

        Callers that keep a "last announced" baseline must not advance it on
        a False return, or suppression turns into permanent loss (C12).
        """
        # Don't fire events during transitional states
        if self._state_machine.is_transitioning:
            _LOGGER.debug("Suppressing %s trigger during transition", trigger_type)
            return False

        device_id = self._get_device_id()
        if not device_id:
            return False
        event_data = {
            CONF_DEVICE_ID: device_id,
            CONF_TYPE: trigger_type,
        }
        self.hass.bus.async_fire(f"{DOMAIN}_event", event_data)
        return True

    def _check_and_fire_triggers(self) -> None:
        """Check for state changes and fire trigger events."""
        current_tv_state = self.tv_state
        current_art_status = self.art_mode_status

        powered_states = (TVState.ON, TVState.ART_MODE)
        if self._previous_tv_state is not None:
            # Asymmetric on purpose. "Turned on" fires only from a CONFIRMED
            # dark panel: a STANDBY -> ART_MODE step is usually us learning
            # what was already true, and a false tv_turned_on is the trigger
            # that drove the original incident. "Turned off" may also fire
            # from STANDBY, because arriving at a confirmed-dark panel is a
            # real transition however we got there.
            if (
                self._previous_tv_state == TVState.OFF
                and current_tv_state in powered_states
            ):
                self._fire_trigger_event(TRIGGER_TV_TURNED_ON)
            elif (
                self._previous_tv_state in (*powered_states, TVState.STANDBY)
                and current_tv_state == TVState.OFF
            ):
                self._fire_trigger_event(TRIGGER_TV_TURNED_OFF)

        if self._previous_art_mode_status is not None:
            if self._previous_art_mode_status != ArtModeStatus.ON and current_art_status == ArtModeStatus.ON:
                self._fire_trigger_event(TRIGGER_ART_MODE_ON)
            elif self._previous_art_mode_status == ArtModeStatus.ON and current_art_status != ArtModeStatus.ON:
                self._fire_trigger_event(TRIGGER_ART_MODE_OFF)

        if current_art_status == ArtModeStatus.ON and self._current_artwork:
            current_artwork_id = self._current_artwork.get("content_id")
            if self._previous_artwork_id is not None and current_artwork_id != self._previous_artwork_id:
                self._fire_trigger_event(TRIGGER_ARTWORK_CHANGED)
            self._previous_artwork_id = current_artwork_id

        self._previous_tv_state = current_tv_state
        self._previous_art_mode_status = current_art_status

    # =========================================================================
    # Data Update
    # =========================================================================

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from the TV.

        v3.3 shape (D1/D3):
        1. resolve timed-out transitions,
        2. classify SmartThings evidence (the cloud is a complete source),
        3. publish a describable state — `UpdateFailed` is reserved for total
           evidence loss, never for "we are deliberately not probing".
        """
        # Check for timed-out transitions
        self._state_machine.check_transition_timeout()

        self._check_st_entry_binding()

        if self.local_power_polling:
            poll = await self._async_poll_local_power()
        else:
            poll = await self._async_poll_smartthings()

        st_power_on = poll.state == TVState.ON
        fresh_art = poll.state == TVState.ART_MODE

        if poll.state is not None:
            if poll.established and self._st_client:
                self._power_truth_source = POWER_SOURCE_SMARTTHINGS
            self._note_evidence_recovered()

        raw_state = self._state_machine.state

        # A refresh can overlap the command's SmartThings/KEY_POWER fallback.
        # Never issue local reads during POWERING_OFF — but a pending command
        # is a describable condition, not a broken entity (C#7).
        if raw_state == TVPowerState.POWERING_OFF:
            self._apply_update_interval()
            self._last_successful_update = time.time()
            self._check_and_fire_triggers()
            return self._build_data(local_data_stale=True)

        # Confirmed dark (fresh <2W draw, or a resolved power-off). Close both
        # scarce TV sessions and perform zero local I/O; queued callbacks are
        # ignored by _on_art_event.
        #
        # `tv_state` is `reported_state`, which during a transition is the
        # PREVIOUS stable state — so without the transitional guard a
        # power-on issued from OFF took this branch on every ambiguous poll
        # (the common case on a TV with no powerConsumptionReport), skipping
        # both the REST confirmation and the authorized connect, and leaving
        # the command to resolve only via ST_SWITCH_ON or the 45s timeout.
        if (
            self.tv_state == TVState.OFF
            and poll.state is not None
            and not raw_state.is_transitional
        ):
            await self._ws_manager.disconnect(notify=False)
            self._clear_art_caches()
            self._apply_update_interval()
            self._last_successful_update = time.time()
            self._check_and_fire_triggers()
            return self._build_data()

        # All *new* local I/O requires fresh cloud evidence that the panel is
        # lit, or an explicit pending power-on. An already-open session on an
        # already-confirmed powered TV may keep being used: reading over an
        # existing socket wakes nothing, and tearing it down on every health
        # blip is what made a confirmed-ON TV unavailable for 90 minutes
        # (C#6). Confirmed OFFLINE still overrides everything except a
        # power-on the user just asked for.
        powered_and_connected = (
            self.tv_state in (TVState.ON, TVState.ART_MODE)
            and self._ws_manager.is_connected
        )
        local_io_authorized = raw_state == TVPowerState.POWERING_ON or (
            not poll.offline
            and (
                st_power_on
                or fresh_art
                or powered_and_connected
                or (
                    raw_state
                    in (
                        TVPowerState.ENTERING_ART_MODE,
                        TVPowerState.EXITING_ART_MODE,
                    )
                    and self._ws_manager.is_connected
                )
            )
        )

        if not local_io_authorized:
            return await self._async_publish_without_local_io(poll)

        # Cheap, authoritative and strictly better than a WebSocket handshake:
        # resolve the pending power-on from the TV's own REST PowerState
        # BEFORE trying to connect, so a TV that refuses inbound TCP in art
        # mode can still confirm (C#8).
        locally_confirmed_on = False
        if raw_state == TVPowerState.POWERING_ON:
            locally_confirmed_on = bool(await self._async_confirm_powering_on())
            raw_state = self._state_machine.state
            if raw_state == TVPowerState.OFF:
                await self._ws_manager.disconnect(notify=False)
                self._clear_art_caches()
                self._apply_update_interval()
                self._last_successful_update = time.time()
                self._check_and_fire_triggers()
                return self._build_data()

        # Never use reachability probes as power detection. A new connection
        # is authorized only by fresh cloud evidence of a lit panel or an
        # explicit power-on command already in progress.
        if not self._ws_manager.is_connected:
            connection_authorized = (
                st_power_on
                or fresh_art
                # The TV answering "PowerState: on" over its own REST API is
                # the strongest evidence there is that it is awake.
                or locally_confirmed_on
                or raw_state == TVPowerState.POWERING_ON
            )
            if not connection_authorized:
                return await self._async_publish_without_local_io(poll)
            connected = await self._ws_manager.connect()
            if not connected:
                # The REST PowerState read is an evidence source in its own
                # right: if it just answered, the entity is not blind (D3).
                if poll.state is not None or locally_confirmed_on:
                    _LOGGER.debug(
                        "WebSocket to %s failed; publishing cloud truth",
                        self._host,
                    )
                    self._apply_update_interval()
                    self._last_successful_update = time.time()
                    self._check_and_fire_triggers()
                    return self._build_data(local_data_stale=True)
                self._clear_art_caches()
                self._connection_failures += 1
                raise UpdateFailed(
                    f"Authorized WebSocket connection to {self._host} failed "
                    "without fresh SmartThings power data"
                )

        self._apply_update_interval()

        # TV is reachable here - good moment to backfill a missing MAC for WoL
        await self._async_discover_mac()

        try:
            art_stale = await self._async_update_art_data(poll)

            self._last_successful_update = time.time()
            self._connection_failures = 0
            self._check_and_fire_triggers()

            return self._build_data(local_data_stale=art_stale)

        except Exception as err:
            self._connection_failures += 1
            _LOGGER.debug("Error updating TV data: %s", err)
            if self._connection_failures >= MAX_CONNECTION_FAILURES:
                await self._ws_manager.disconnect()
                self._connection_failures = 0
            if poll.state is not None:
                # Art data is unavailable; power truth is not (D3).
                self._last_successful_update = time.time()
                self._check_and_fire_triggers()
                return self._build_data(local_data_stale=True)
            raise UpdateFailed(f"Error communicating with TV: {err}") from err

    async def _async_update_art_data(self, poll: _PollEvidence) -> bool:
        """Refresh art-mode data over the live session.

        Returns True when the art data being published could not be refreshed
        (backoff replay), so callers can mark it stale instead of presenting a
        cached read as a live observation (C#10).
        """
        if (
            not self._art_api
            or self.tv_state not in (TVState.ON, TVState.ART_MODE)
            or self._state_machine.state == TVPowerState.POWERING_OFF
        ):
            return False

        if self.tv_state == TVState.ART_MODE:
            # In art mode: fetch full data (artwork, brightness, etc.)
            art_data = await self._art_api.fetch_all()
        else:
            # TV is ON but not in art mode: only check art mode status.
            # Full art API calls timeout when TV is on a regular input.
            art_data = await self._art_api.check_status_only()

        if art_data.from_cache:
            # A backoff replay of an earlier fetch is not an observation: it
            # may not drive the power state machine and must not overwrite
            # the caches it came from.
            return True

        if self.tv_state == TVState.ART_MODE:
            self._note_artwork_list(art_data.artwork_list)
            self._current_artwork = art_data.current_artwork
            self._slideshow_status = art_data.slideshow_status
            self._art_brightness = art_data.brightness
            if art_data.motion_sensitivity is not None:
                self._motion_sensitivity = art_data.motion_sensitivity

        # Update state from art mode status
        if art_data.art_mode_status == "on":
            # A live art read is the strongest sighting there is: the panel
            # answered over its own art socket.
            self._note_art_confirmed()
            if self._state_machine.process_event(StateEvent.POLL_ART_MODE):
                self._power_truth_source = POWER_SOURCE_WEBSOCKET
            # If we just discovered art mode via status check,
            # do a full fetch on next cycle
            if self.tv_state == TVState.ART_MODE and not art_data.artwork_list:
                self._art_api.reset_backoff()
        elif art_data.art_mode_status == "off" and (
            poll.state == TVState.ON
            or self._state_machine.state == TVPowerState.EXITING_ART_MODE
        ):
            # art_mode=off alone is ambiguous. Combine it with fresh
            # SmartThings-on truth, or explicit exit-art intent.
            self._revoke_art_confirmation()
            if self._state_machine.process_event(StateEvent.POLL_ON):
                self._power_truth_source = POWER_SOURCE_WEBSOCKET
        return False

    async def _async_publish_without_local_io(
        self, poll: _PollEvidence
    ) -> dict[str, Any]:
        """Close local sessions and publish whatever truth we do have.

        Refusing to probe is a policy, not a failure (D3). `UpdateFailed` is
        raised only when nothing worked at all: no cloud, no runtime_data and
        no live session.
        """
        # Reap clients even when _mark_dead() already flipped the public
        # flag; otherwise half-dead sessions can survive indefinitely.
        await self._ws_manager.disconnect(notify=False)
        if self.tv_state == TVState.OFF:
            # Only a CONFIRMED dark panel invalidates art data. An ambiguous
            # off may well be a lit art panel — clearing there was what
            # destroyed the only source that could contradict the misread.
            self._clear_art_caches()
        self._apply_update_interval()

        if poll.state is not None:
            self._note_evidence_recovered()
            self._last_successful_update = time.time()
            self._check_and_fire_triggers()
            return self._build_data(local_data_stale=True)

        if self.local_only and not self._local_power_polling:
            # The user turned the only evidence source off. Not probing is
            # then the configured behaviour, not an outage: serve the last
            # state (commands still resolve it) and raise no Repairs issue.
            self._power_truth_source = POWER_SOURCE_CACHED
            self._last_successful_update = time.time()
            return self._build_data(local_data_stale=True)

        # No usable power evidence this poll. Counted before the grace period
        # so the streak is measured from the first blind poll, not from the
        # end of the grace (otherwise the Repairs issue appears at 13).
        self._note_no_evidence_poll()

        if not poll.offline and self._state_machine.state in (
            TVPowerState.OFF,
            TVPowerState.STANDBY,
        ):
            # A stable off-ish state plus a merely unreadable cloud is not an
            # outage: keep serving the last confirmed state briefly (S#4).
            self._unreadable_polls += 1
            if self._unreadable_polls <= ST_UNREADABLE_GRACE_POLLS:
                self._power_truth_source = POWER_SOURCE_CACHED
                self._last_successful_update = time.time()
                return self._build_data(local_data_stale=True)

        if (
            poll.cloud_contact
            # Local-only: a single unanswered REST read is not yet "off"
            # (LOCAL_UNREACHABLE_OFF_POLLS), but it is not an outage either.
            # Going unavailable here made HA drop the user's turn_on.
            or self.local_power_polling
            or self._get_status_from_runtime_data()
        ):
            # SmartThings answered, just not with anything that resolves the
            # panel. That is a describable condition, not an unavailable
            # entity (D3).
            self._power_truth_source = POWER_SOURCE_CACHED
            self._last_successful_update = time.time()
            return self._build_data(local_data_stale=True)

        raise UpdateFailed(
            f"No power evidence for TV {self._host} from any source; "
            "refusing all wake-capable local I/O"
        )

    def _apply_update_interval(self) -> None:
        """Pick the poll interval for the state we are now in (C#3).

        A power command must be polled fast enough to resolve before the
        state machine times it out — the OFF interval (60s) was longer than
        POWER_TRANSITION_TIMEOUT (45s), so a power-on issued while OFF was
        guaranteed to time out before it was ever polled.
        """
        if self._state_machine.state.is_transitional:
            seconds = TRANSITIONAL_UPDATE_INTERVAL
        elif self.tv_state == TVState.OFF:
            seconds = self._off_update_interval
        else:
            seconds = self._default_update_interval
        self.update_interval = timedelta(seconds=seconds)

    async def _async_read_local_power_state(self) -> str | None:
        """Read PowerState from the TV's REST API; None when it does not answer.

        Never raises. A Frame that is fully off has its network stack down
        and answers nothing (no ARP even), so it cannot be woken by this
        read; a powered one answers in milliseconds.
        """
        try:
            rest = SamsungTVAsyncRest(
                host=self._host,
                port=REST_API_PORT,
                session=async_get_clientsession(self.hass),
                timeout=LOCAL_POWER_TIMEOUT,
            )
            info = await asyncio.wait_for(
                rest.rest_device_info(), timeout=LOCAL_POWER_TIMEOUT + 1
            )
        except Exception as err:  # noqa: BLE001 - any failure is "no answer"
            _LOGGER.debug("Local power read for %s got no answer: %s", self._host, err)
            return None
        if not isinstance(info, dict):
            return None
        power_state = str((info.get("device") or {}).get("PowerState") or "")
        return power_state.strip().lower() or None

    async def _async_poll_local_power(self) -> _PollEvidence:
        """Local-only power evidence from the TV's REST PowerState (v3.5).

        - `on`: the panel is lit — with artwork or an input. Dispatched as
          CONFIRMED_ON, which the table ignores from ART_MODE, so a lit art
          panel is held; the art step then pairs `on` with the art channel's
          status to move between ART_MODE and ON.
        - `standby` (or any other value), or no answer for
          LOCAL_UNREACHABLE_OFF_POLLS polls in a row: confirmed dark.

        Neither is applied against intent it cannot judge: during POWERING_ON
        a dark read is expected for the length of the wake (the state
        machine's timeout resolves a wake that never lands), and during
        POWERING_OFF an `on` read is the panel still going down.
        """
        poll = _PollEvidence()
        raw_state = self._state_machine.state
        power_state = await self._async_read_local_power_state()

        if power_state is None:
            if self._ws_manager.is_connected:
                # A live session contradicts "the TV is gone"; a missed REST
                # answer next to it is noise, not evidence.
                self._local_unreachable_polls = 0
                return poll
            self._local_unreachable_polls += 1
            if self._local_unreachable_polls < LOCAL_UNREACHABLE_OFF_POLLS:
                return poll
        else:
            self._local_unreachable_polls = 0

        if power_state == "on":
            if raw_state == TVPowerState.POWERING_OFF:
                return poll
            before = self._state_machine.state
            if raw_state not in (
                TVPowerState.ENTERING_ART_MODE,
                TVPowerState.EXITING_ART_MODE,
            ):
                # Art transitions run between two lit states, so `on` cannot
                # judge them; the art channel's own events resolve those.
                self._state_machine.process_event(StateEvent.CONFIRMED_ON)
            # "Powered", like SmartThings' switch=on: the art step pairs it
            # with the art channel's status, which is what moves a panel
            # between ART_MODE and ON (art=off alone is ambiguous).
            poll.state = TVState.ON
            poll.established = self._state_machine.state != before or (
                self.tv_state in (TVState.ON, TVState.ART_MODE)
            )
            if poll.established:
                self._power_truth_source = POWER_SOURCE_LOCAL
            return poll

        # Dark: `standby`, or silent long enough to count.
        if raw_state == TVPowerState.POWERING_ON:
            # Still dark mid-wake: the magic packet may simply not have
            # landed (a half-awake Frame ignored a single one). Resend; the
            # state machine's timeout still bounds the whole attempt.
            if self._mac:
                broadcasts = await self._async_wol_broadcasts()
                await self.hass.async_add_executor_job(self._send_wol, broadcasts)
            return poll
        poll.state = TVState.OFF
        self._state_machine.process_event(StateEvent.CONFIRMED_OFF)
        poll.established = self.tv_state == TVState.OFF
        if poll.established:
            self._power_truth_source = POWER_SOURCE_LOCAL
            self._revoke_art_confirmation()
        return poll

    async def _async_poll_smartthings(self) -> _PollEvidence:
        """Read SmartThings and apply whatever it establishes."""
        if not self._st_client:
            return _PollEvidence()
        try:
            poll = await self._async_smartthings_evidence()
        except AuthenticationError as err:
            # A dead OAuth grant must be user-visible, not a debug line:
            # warn once per streak and raise a Repairs issue, then degrade
            # to local-only operation like any other SmartThings failure.
            self._note_st_auth_failure(err)
            return _PollEvidence()
        except Exception as err:
            _LOGGER.debug("SmartThings update failed: %s", err)
            return _PollEvidence()

        if self._note_st_success():
            self._clear_st_auth_failure()
        return poll

    async def _async_smartthings_evidence(self) -> _PollEvidence:
        """Classify this poll's SmartThings data (D1) and dispatch it."""
        poll = _PollEvidence()

        # Health first: SmartThings keeps serving the last-known status
        # (e.g. switch=on) while the device is cloud-OFFLINE, so status data
        # is stale and must be ignored. `None` means UNKNOWN, not offline —
        # the status read still happens (C#6).
        health = await self._st_client.async_is_online()
        if health is True:
            # Only a cloud that can see the device counts as a working
            # evidence source; OFFLINE means the cloud has nothing either.
            poll.cloud_contact = True
        if health is False:
            poll.offline = True
            _LOGGER.debug(
                "SmartThings reports %s OFFLINE; ignoring stale cloud state",
                self._host,
            )
            return poll

        # While a power command is in flight the coordinator polls every 5s,
        # which is shorter than ST_MIN_STATUS_INTERVAL — without the bypass
        # the status read parks inside the rate limiter and the effective
        # cadence stays at 10s, half of it asleep. Bypass the limiter (not
        # the backoff) for transitional polls only.
        evidence = await self._async_update_smartthings_data(
            force=self._state_machine.state.is_transitional
        )
        if evidence is None:
            return poll
        poll.cloud_contact = True

        # A capability timestamp younger than the health TTL is itself proof
        # that the cloud has recent contact with the TV (C#6).
        effective_health = health
        if effective_health is None and self._is_recent_observation(
            evidence.observed_at, ST_HEALTH_CACHE_TTL
        ):
            effective_health = True

        candidate_powered = evidence.state in (TVState.ON, TVState.ART_MODE)
        current_powered = self.tv_state in (TVState.ON, TVState.ART_MODE)
        power_edge = current_powered != candidate_powered

        if not self._accepts_power_edge(evidence, power_edge=power_edge):
            _LOGGER.debug(
                "Rejecting stale/untimestamped SmartThings power edge for %s",
                self._host,
            )
            return poll

        if self._should_force_health(
            candidate_powered=candidate_powered, power_edge=power_edge
        ):
            forced = await self._async_forced_health()
            if forced is False:
                poll.offline = True
                # The cloud can no longer see the TV: whatever it just served
                # is last-known, not evidence.
                poll.cloud_contact = False
                _LOGGER.debug(
                    "Rejecting SmartThings evidence for %s: device is OFFLINE",
                    self._host,
                )
                return poll
            if forced is not None:
                effective_health = forced
            # forced is None: fall back to the cached/derived health rather
            # than nulling perfectly good evidence (C#6).

        if effective_health is not True:
            _LOGGER.debug(
                "Discarding SmartThings evidence for %s: health unproven",
                self._host,
            )
            return poll

        poll.state = evidence.state
        self._remember_st_power_evidence(evidence)
        before = self._state_machine.state
        self._state_machine.process_event(evidence.event)
        # Provenance names what ESTABLISHED the reported state (C1). Two
        # dispatches decide nothing and must not claim to: an event the
        # table has no row for (e.g. `switch=on` arriving while the machine
        # sits in ART_MODE — powered->powered, so not even an edge), and an
        # ambiguous `switch=off` held against a remembered ART_MODE, which
        # is equally consistent with a lit art panel and a dark one.
        poll.established = self._state_machine.state != before or (
            evidence.state is not TVState.STANDBY
            and self.tv_state == evidence.state
        )
        if evidence.state is TVState.ART_MODE:
            self._note_art_confirmed()
        else:
            self._revoke_art_confirmation()
        return poll

    def _note_evidence_recovered(self) -> None:
        """Reset the evidence-loss counters after a usable observation."""
        self._unreadable_polls = 0
        self._no_evidence_polls = 0
        if self._no_evidence_issue_active:
            self._no_evidence_issue_active = False
            ir.async_delete_issue(
                self.hass, DOMAIN, f"no_power_evidence_{self.entry.entry_id}"
            )

    def _note_no_evidence_poll(self) -> None:
        """Count a poll that established nothing; surface a long streak (C#5)."""
        self._no_evidence_polls += 1
        if (
            self._no_evidence_polls < NO_EVIDENCE_ISSUE_THRESHOLD
            or self._no_evidence_issue_active
        ):
            return
        self._no_evidence_issue_active = True
        _LOGGER.warning(
            "No power evidence for %s in %d consecutive updates; the TV is "
            "neither readable via SmartThings nor over an existing session",
            self._host,
            self._no_evidence_polls,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"no_power_evidence_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="samsung_frame_no_power_evidence",
        )

    async def _async_confirm_powering_on(self) -> bool:
        """Confirm explicit power-on from the TV's REST PowerState.

        Returns True when the TV itself reported it is on.
        """
        try:
            rest = SamsungTVAsyncRest(
                host=self._host,
                port=REST_API_PORT,
                session=async_get_clientsession(self.hass),
                timeout=REST_API_TIMEOUT,
            )
            info = await asyncio.wait_for(
                rest.rest_device_info(), timeout=REST_API_TIMEOUT + 1
            )
        except Exception as err:
            _LOGGER.debug(
                "Local power-on confirmation failed for %s: %s",
                self._host,
                err,
            )
            return False

        if not isinstance(info, dict):
            return False
        power_state = str(
            (info.get("device") or {}).get("PowerState") or ""
        ).lower()
        # The TV's own "on" is stronger than a poll inference, so it gets
        # CONFIRMED_ON (C#14). An "off"/"standby" read, however, resolves
        # NOTHING here: this probe only runs while a power-on is pending, and
        # a SmartThings cloud power-on takes ~25-60s to land — the panel is
        # EXPECTED to read dark for most of that window. Emitting
        # CONFIRMED_OFF from such a read cancelled the POWERING_ON intent
        # within 150ms (observed live 2026-08-26) and made HA report "off"
        # through the whole in-flight wake. Failure resolution belongs to
        # the state machine's 45s transition timeout.
        if power_state == "on":
            self._power_truth_source = POWER_SOURCE_WEBSOCKET
            self._state_machine.process_event(StateEvent.CONFIRMED_ON)
            return True
        return False

    async def _async_discover_mac(self) -> None:
        """Backfill a missing MAC from the TV's REST device info.

        Older config entries store mac: null, which silently disables the WoL
        power-on fallback. The TV's own REST API (port 8001) reports wifiMac
        and works cross-subnet, unlike ARP. Never raises; retries are spaced
        out so a failing REST API doesn't add a call to every poll.
        """
        if self._mac:
            return
        now = time.monotonic()
        if (
            self._last_mac_discovery_attempt is not None
            and now - self._last_mac_discovery_attempt < MAC_DISCOVERY_RETRY_INTERVAL
        ):
            return
        self._last_mac_discovery_attempt = now

        try:
            rest = SamsungTVAsyncRest(
                host=self._host,
                port=REST_API_PORT,
                session=async_get_clientsession(self.hass),
                timeout=MAC_DISCOVERY_TIMEOUT,
            )
            info = await asyncio.wait_for(
                rest.rest_device_info(), timeout=MAC_DISCOVERY_TIMEOUT + 5
            )
        except Exception as err:
            _LOGGER.debug("MAC discovery via REST failed for %s: %s", self._host, err)
            return

        if not isinstance(info, dict):
            _LOGGER.debug("MAC discovery for %s returned no device info", self._host)
            return

        mac = (info.get("device") or {}).get("wifiMac") or ""
        mac = mac.strip().lower()
        parts = mac.split(":")
        valid_mac = len(parts) == 6 and all(
            len(part) == 2
            and all(char in "0123456789abcdef" for char in part)
            for part in parts
        )
        if not valid_mac or mac == "00:00:00:00:00:00":
            _LOGGER.debug("MAC discovery for %s returned unusable value: %r", self._host, mac)
            return

        self._mac = mac
        _LOGGER.info("Discovered MAC %s for %s via TV REST API", mac, self._host)

        # Persist so WoL survives restarts. Skip while the entry is still
        # setting up (first refresh): updating entry data fires the update
        # listener, which reloads the entry - not allowed mid-setup. The next
        # poll persists it once the entry is LOADED.
        if self.entry.state is ConfigEntryState.LOADED:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_MAC: mac}
            )

    def _check_st_entry_binding(self) -> None:
        """Notice a SmartThings account that was re-added under a new id (C15).

        Deleting and re-adding SmartThings while we are loaded strands us on
        the removed entry id: both token resolution and the runtime_data
        fallback look it up, and `_request` deliberately returns None rather
        than raising `AuthenticationError`, so not even a reauth Repairs
        issue fires. The domain search that heals this ran only in
        `async_setup_entry`, so the user lost all cloud evidence and every
        cloud command until the next restart.

        Only a *better* binding triggers the reload: if nothing usable owns
        the device there is nothing to re-bind onto, and reloading anyway
        would loop.
        """
        if self._st_rebind_reload_scheduled:
            return
        if not self._st_enabled:
            # Local-only (v3.5): reload onto SmartThings the moment an
            # account that lists this TV is loaded again (e.g. after a
            # reauth), so cloud evidence returns without a restart.
            owner = _usable_st_entry_owning(self.hass, self._st_device_id)
            if owner is None:
                return
            self._st_rebind_reload_scheduled = True
            _LOGGER.warning(
                "SmartThings entry %s (%s) is loaded and owns %s; reloading "
                "to leave local-only mode",
                owner.entry_id,
                owner.title,
                self._host,
            )
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(self.entry.entry_id)
            )
            return
        st_entry = self.hass.config_entries.async_get_entry(self._st_entry_id)
        if st_entry is not None and _is_usable_st_entry(st_entry):
            return

        _, resolved_id, owns_device = _get_smartthings_data(
            self.hass, self._st_entry_id, self._st_device_id
        )
        if not owns_device or resolved_id == self._st_entry_id:
            return

        self._st_rebind_reload_scheduled = True
        _LOGGER.warning(
            "SmartThings entry %s no longer resolves for %s; entry %s now "
            "owns the device. Reloading this integration to re-bind.",
            self._st_entry_id,
            self._host,
            resolved_id,
        )
        # `async_reload` is a coroutine function: calling it without
        # scheduling would leave the reload undone and only surface as an
        # "coroutine was never awaited" warning.
        self.hass.async_create_task(
            self.hass.config_entries.async_reload(self.entry.entry_id)
        )

    def _get_status_from_runtime_data(self) -> dict | None:
        """Read device status from SmartThings runtime_data (in-memory, webhook-updated).

        This is a fallback when direct REST calls fail (e.g. stale OAuth token).
        Returns a flattened dict matching the REST API response shape.
        """
        if not self._st_entry_id or not self._st_device_id:
            return None
        st_entry = self.hass.config_entries.async_get_entry(self._st_entry_id)
        if not st_entry or not hasattr(st_entry, "runtime_data") or st_entry.runtime_data is None:
            return None
        devices = getattr(st_entry.runtime_data, "devices", {})
        full_device = devices.get(self._st_device_id)
        if not full_device:
            return None
        device_status = getattr(full_device, "status", None)
        if not device_status:
            return None
        components = getattr(device_status, "components", None)
        if not isinstance(components, dict):
            return None
        main = components.get("main", {})

        def _get(cap, attr):
            return main.get(cap, {}).get(attr, {}).get("value")

        def _get_first(attr, *capabilities):
            for capability in capabilities:
                value = _get(capability, attr)
                if value is not None:
                    return value
            return None

        status = {}
        switch_val = _get("switch", "switch")
        if switch_val is not None:
            status["switch"] = switch_val
        # `mediaInputSource.inputSource` is a permanently-null decoy on these
        # TVs; the real value lives under samsungvd (S#5).
        input_source = _get_first(
            "inputSource", "samsungvd.mediaInputSource", "mediaInputSource"
        )
        if input_source is not None:
            status["inputSource"] = input_source
        sources_map = _get_first(
            "supportedInputSourcesMap",
            "samsungvd.mediaInputSource",
            "mediaInputSource",
        )
        if sources_map is not None:
            status["supportedInputSourcesMap"] = sources_map
        volume = _get("audioVolume", "volume")
        if volume is not None:
            status["volume"] = volume
        mute = _get("audioMute", "mute")
        if mute is not None:
            status["mute"] = mute
        tv_channel_name = _get("tvChannel", "tvChannelName")
        if tv_channel_name is not None:
            status["tvChannelName"] = tv_channel_name

        return status if status else None

    async def _async_update_smartthings_data(
        self, *, force: bool = False
    ) -> _SmartThingsPowerEvidence | None:
        """Update auxiliary data and return fresh SmartThings power evidence.

        Only the direct REST response can supply power evidence. The built-in
        integration's runtime_data remains useful for source/volume metadata,
        but it has no trustworthy freshness timestamp and must never move the
        power state or authorize a local connection.

        Args:
            force: bypass the client's min-interval rate limiter (used while
                a power command is in flight). The failure backoff still
                applies.
        """
        if not self._st_client:
            return None

        direct_status = await self._st_client.get_device_status(force=force)
        status = direct_status
        if not direct_status:
            # REST call failed (e.g. stale token). Fall back to runtime_data.
            status = self._get_status_from_runtime_data()
            if status and not self._st_using_runtime_fallback:
                # Warn on the transition into the fallback: runtime_data is a
                # webhook-fed in-memory snapshot with no staleness bound, so
                # running on it silently would mask a dead REST path.
                self._st_using_runtime_fallback = True
                _LOGGER.warning(
                    "SmartThings REST status unavailable for %s; using "
                    "in-memory runtime_data fallback (may be stale)",
                    self._host,
                )
        elif self._st_using_runtime_fallback:
            self._st_using_runtime_fallback = False
            _LOGGER.info("SmartThings REST status recovered for %s", self._host)
        if not status:
            return None

        # Parse source list
        sources_map = status.get('supportedInputSourcesMap')
        if sources_map and isinstance(sources_map, list):
            self._st_source_list = []
            self._st_source_map = {}
            for source_entry in sources_map:
                if isinstance(source_entry, dict):
                    source_id = source_entry.get('id')
                    source_name = source_entry.get('name', source_id)
                    if source_id and source_name:
                        if source_name not in self._st_source_list:
                            self._st_source_list.append(source_name)
                        self._st_source_map[source_id] = source_name

        # Current input source
        source = status.get('inputSource')
        if source:
            self._st_input_source = str(source)

        # Volume and mute
        vol = status.get('volume')
        if vol is not None:
            try:
                self._volume_level = int(vol)
            except (ValueError, TypeError):
                pass

        mute_val = status.get('mute')
        if mute_val is not None:
            self._is_muted = mute_val in ("muted", True, "on")

        # Untimestamped runtime_data is never power evidence.
        if not direct_status:
            return None

        return self._classify_power_evidence(status)

    def _classify_power_evidence(
        self, status: dict
    ) -> _SmartThingsPowerEvidence | None:
        """D1: turn one /status document into a panel claim.

        `switch=off` is the NORMAL reading for a Frame showing artwork, so it
        is never dark on its own. Three discriminators, in order:

        * `switch=on` — the TV is on an input. Note that art mode also reports
          `switch=on` while an HDMI source is selected, so art detection when
          the switch is on stays with the (authoritative) WebSocket art API.
        * fresh `tvChannelName='art'` — panel lit with artwork.
        * fresh `powerConsumption < 2W` — confirmed dark.
        * anything else — AMBIGUOUS: "off-or-art", resolved by the state
          machine against where the TV already was.
        """
        switch_val = status.get("switch")
        switch_at = self._parse_st_timestamp(status.get("_switch_timestamp"))

        if switch_val == "on":
            return _SmartThingsPowerEvidence(
                TVState.ON, switch_at, StateEvent.ST_SWITCH_ON
            )
        if switch_val != "off":
            return None

        tv_channel_name = str(status.get("tvChannelName") or "").lower()
        art_at = self._parse_st_timestamp(
            status.get("_tvChannelName_timestamp")
        )
        art_is_current = tv_channel_name == "art" and self._is_recent_observation(
            art_at, ST_EVIDENCE_MAX_AGE
        )
        if art_is_current:
            observed_at = max(
                (value for value in (art_at, switch_at) if value is not None),
                default=None,
            )
            return _SmartThingsPowerEvidence(
                TVState.ART_MODE, observed_at, StateEvent.ST_ART_MODE
            )

        power = status.get("power_consumption")
        power_at = self._parse_st_timestamp(
            status.get("_power_consumption_timestamp")
        )
        if (
            isinstance(power, (int, float))
            and not isinstance(power, bool)
            and power < ST_DARK_POWER_THRESHOLD_W
            and self._is_recent_observation(power_at, ST_POWER_REPORT_MAX_AGE)
            # A stale 'art' channel name that changed AFTER the last power
            # report means the panel may have lit since; don't call it dark.
            and (tv_channel_name != "art" or art_at is None or power_at >= art_at)
        ):
            observed_at = max(
                (value for value in (power_at, switch_at) if value is not None),
                default=None,
            )
            return _SmartThingsPowerEvidence(
                TVState.OFF, observed_at, StateEvent.ST_SWITCH_OFF
            )

        return _SmartThingsPowerEvidence(
            TVState.STANDBY, switch_at, StateEvent.ST_SWITCH_OFF_AMBIGUOUS
        )

    # =========================================================================
    # Power Control
    # =========================================================================

    def _note_st_auth_failure(self, err: Exception) -> None:
        """Surface a SmartThings auth failure once per streak (+ Repairs issue)."""
        if self._st_auth_failed:
            return
        self._st_auth_failed = True
        _LOGGER.warning(
            "SmartThings authentication failed for %s; cloud features degraded "
            "until the SmartThings integration is reauthorized: %s",
            self._host,
            err,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"st_auth_failed_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="smartthings_auth_failed",
        )

    def _clear_st_auth_failure(self) -> None:
        """Clear the auth-failure streak on POSITIVE evidence only (S#6)."""
        if not self._st_auth_failed:
            return
        self._st_auth_failed = False
        ir.async_delete_issue(
            self.hass, DOMAIN, f"st_auth_failed_{self.entry.entry_id}"
        )

    async def _async_st_online(self, force: bool = False) -> bool | None:
        """Check SmartThings device health; None means unknown."""
        if not self._st_client:
            return None
        try:
            return await self._st_client.async_is_online(force=force)
        except Exception as err:
            _LOGGER.debug("SmartThings health check failed: %s", err)
            return None

    async def _async_wol_broadcasts(self) -> list[str]:
        """Broadcast addresses of HA's own subnets that contain the TV.

        255.255.255.255 leaves through the default-route interface, which on
        a multi-homed host is often not the TV's network; the subnet
        broadcast is sent out of the interface that is (v3.5). Empty when
        the host is not an IP or HA has no adapter on the TV's subnet.
        """
        try:
            from homeassistant.components.network import async_get_adapters

            target = ipaddress.ip_address(self._host)
            adapters = await async_get_adapters(self.hass)
        except Exception as err:  # noqa: BLE001 - best effort only
            _LOGGER.debug("No WoL subnet broadcast for %s: %s", self._host, err)
            return []
        broadcasts: set[str] = set()
        for adapter in adapters:
            for ipv4 in adapter.get("ipv4") or []:
                try:
                    network = ipaddress.ip_network(
                        f"{ipv4['address']}/{ipv4['network_prefix']}", strict=False
                    )
                except (KeyError, TypeError, ValueError):
                    continue
                if target in network and network.prefixlen < 31:
                    broadcasts.add(str(network.broadcast_address))
        return sorted(broadcasts)

    def _send_wol(self, broadcasts: list[str] | None = None) -> None:
        """Send WoL magic packets (runs in executor).

        Sends the default broadcast, the broadcast of every HA subnet that
        contains the TV (the only one that reaches a TV whose network stack
        is fully down — it answers no ARP, so a unicast packet never leaves
        the host), and a packet directed at the TV's IP for a TV routed from
        another VLAN whose NIC is still up.
        """
        for attempt in range(WOL_PACKET_REPEATS):
            if attempt:
                time.sleep(0.2)
            wakeonlan.send_magic_packet(self._mac)
            for broadcast in broadcasts or ():
                try:
                    wakeonlan.send_magic_packet(self._mac, ip_address=broadcast)
                except OSError as err:
                    _LOGGER.debug("WoL broadcast to %s failed: %s", broadcast, err)
            try:
                wakeonlan.send_magic_packet(self._mac, ip_address=self._host)
            except OSError as err:
                _LOGGER.debug("Directed WoL to %s failed: %s", self._host, err)

    async def async_power_on(self) -> None:
        """Turn on the TV."""
        # Force a fresh health check for command paths: a cloud command to an
        # OFFLINE device is accepted by the API but silently dropped.
        st_online = await self._async_st_online(force=True)

        # A remembered ART_MODE is not licence to dispatch exit-art-mode. On
        # `switch=off` the LS03B cannot separate art from dark (no
        # powerConsumption, tvChannelName stale), so the machine can sit in
        # ART_MODE while the panel is physically dark — and sending
        # set_input_source there aims an exit-art-mode command at a dark TV
        # instead of powering it on.
        #
        # v3.3.1 gated this on `_power_truth_source != cached`, which is the
        # wrong signal: that field is bookkeeping written by nine sites
        # across four unrelated concerns, and a single `switch=on` document
        # observed while the machine is stuck in ART_MODE re-armed the very
        # defect the guard shipped to fix (C1). Ask the panel-state question
        # directly instead. An unconfirmed panel simply falls through to the
        # real power-on below, which reaches a lit art panel just as well.
        if self.art_panel_confirmed:
            # Exit art mode
            if self._st_client and st_online is not False and self._st_input_source:
                st_ok = False
                try:
                    st_ok = await self._st_client.set_input_source(self._st_input_source)
                except AuthenticationError as err:
                    _LOGGER.warning(
                        "SmartThings auth failed exiting art mode on %s; "
                        "falling back to KEY_POWER: %s",
                        self._host,
                        err,
                    )
                if st_ok:
                    self._state_machine.process_event(StateEvent.CMD_POWER_ON)
                    await asyncio.sleep(2)
                    await self.async_request_refresh()
                    return
                # Command failed - the TV is still in art mode; fall through
                # to the WebSocket KEY_POWER path instead of claiming success.

            # remote_connected, not is_connected: KEY_POWER needs only the
            # remote channel, which can be alive while the art channel — and
            # therefore the full session — is down (C18).
            if self._ws_manager.remote_connected:
                if await self._ws_manager.send_key("KEY_POWER"):
                    self._state_machine.process_event(StateEvent.CMD_POWER_ON)
                    await asyncio.sleep(1)
                    await self.async_request_refresh()
                    return
                _LOGGER.warning(
                    "KEY_POWER failed while exiting art mode on %s",
                    self._host,
                )

        # Normal power on
        if self._st_client:
            if st_online is False:
                _LOGGER.warning(
                    "SmartThings reports %s offline; skipping cloud power-on "
                    "(would be dropped), falling back to Wake-on-LAN",
                    self._host,
                )
            else:
                st_ok = False
                try:
                    st_ok = await self._st_client.power_on()
                except AuthenticationError as err:
                    # An expired grant must trigger the WoL fallback, not
                    # escape and kill the whole power-on.
                    _LOGGER.warning(
                        "SmartThings auth failed for power-on of %s; "
                        "falling back to Wake-on-LAN: %s",
                        self._host,
                        err,
                    )
                if st_ok:
                    self._st_client.invalidate_health_cache()
                    self._state_machine.process_event(StateEvent.CMD_POWER_ON)
                    # Without this the next poll is up to OFF_UPDATE_INTERVAL
                    # (60s) away, and the transition times out at 45s before
                    # anything ever tries to confirm it (C#3).
                    await self.async_request_refresh()
                    return

        if self._mac:
            broadcasts = await self._async_wol_broadcasts()
            await self.hass.async_add_executor_job(self._send_wol, broadcasts)
            if self._st_client:
                self._st_client.invalidate_health_cache()
            self._state_machine.process_event(StateEvent.CMD_POWER_ON)
            _LOGGER.info("Sent WoL packets to %s (%s)", self._mac, self._host)
            await self.async_request_refresh()
            return

        raise CommandError("Failed to power on TV", command="power_on")

    async def _async_local_hold_power_off(self) -> bool:
        """Hold KEY_POWER until the TV itself leaves "on" (v3.5.2).

        Returns True once REST reads anything but "on" (standby, or no
        answer) — the session is then dropped by the caller WITHOUT a
        release, because a release reaching a TV that is already in standby
        is read as a new press and turns it straight back on. If the TV is
        still on after LOCAL_POWER_OFF_MAX_HOLD the key is released and
        False returned.
        """
        if not await self._ws_manager.press_key("KEY_POWER"):
            return False
        deadline = time.monotonic() + LOCAL_POWER_OFF_MAX_HOLD
        while time.monotonic() < deadline:
            await asyncio.sleep(LOCAL_POWER_OFF_POLL_INTERVAL)
            if await self._async_read_local_power_state() != "on":
                return True
        await self._ws_manager.release_key("KEY_POWER")
        return False

    async def _async_release_session_after_command(self) -> None:
        """Tear the local session down without making the user wait (Perf 8).

        `disconnect()` serialises on the manager's connect lock, so a
        post-command teardown queues behind an in-flight handshake — a
        measured 16.4s on an unpaired TV (2026-08-23), all of it after the
        command itself had already succeeded at the cloud.

        `asyncio.wait_for` is the wrong tool: it would cancel the teardown,
        possibly while it holds the lock mid-tear-down, which is precisely
        the hazard that lock exists to prevent. Hand it to the loop instead —
        it still runs to completion, just not on the command's critical path.
        """
        if self._ws_manager.connect_in_progress:
            _LOGGER.debug(
                "Deferring session teardown for %s: a connect is in flight",
                self._host,
            )
            self.hass.async_create_task(
                self._ws_manager.disconnect(notify=False)
            )
            return
        await self._ws_manager.disconnect(notify=False)

    async def async_power_off(self) -> None:
        """Turn off the TV."""
        # Signal power-off to state machine FIRST (prevents WebSocket event confusion)
        self._state_machine.process_event(StateEvent.CMD_POWER_OFF)

        # Try SmartThings (preferred - truly powers off)
        if self._st_client:
            st_ok = False
            try:
                st_ok = await self._st_client.power_off()
            except AuthenticationError as err:
                # Must not escape: the KEY_POWER fallback below is exactly
                # for this case.
                _LOGGER.warning(
                    "SmartThings auth failed for power-off of %s; "
                    "trying KEY_POWER: %s",
                    self._host,
                    err,
                )
            if st_ok:
                self._st_client.invalidate_health_cache()
                await self._async_release_session_after_command()
                _LOGGER.info("SmartThings power off sent to %s", self._host)
                # Resolve POWERING_OFF promptly instead of leaving the entity
                # on a pending command for a whole poll interval (C#7).
                await self.async_request_refresh()
                return
            _LOGGER.warning("SmartThings power off failed, trying KEY_POWER")

        # Local-only (v3.5): a HELD KEY_POWER powers a Frame fully off from
        # the TV input and from art mode alike, so unlike the click below it
        # is safe from a lit art panel. Only on a confirmed-lit panel: with
        # anything less there is nothing to hold the key against.
        local_attempted = False
        if (
            self.local_only
            and self._ws_manager.remote_connected
            and self.tv_state in (TVState.ON, TVState.ART_MODE)
        ):
            local_attempted = True
            if await self._async_local_hold_power_off():
                await self._async_release_session_after_command()
                _LOGGER.info("Held KEY_POWER took %s to standby", self._host)
                await self.async_request_refresh()
                return
            _LOGGER.warning("Held KEY_POWER did not power off %s", self._host)

        # Fallback to KEY_POWER — only when the remote channel is usable
        # (C18: that channel is all a key needs, and it can outlive the art
        # channel) AND the TV is POSITIVELY confirmed fully on, which is the
        # one state where KEY_POWER drops the panel instead of lighting it
        # up (W#9).
        #
        # The guard is positive on purpose: `art_mode_status` is UNAVAILABLE
        # for OFF / STANDBY / UNKNOWN, so "not ON" silently included the
        # ambiguous off-or-art STANDBY — and if that panel is actually
        # showing art, KEY_POWER turns the TV fully ON. That is the 3am wake.
        if local_attempted:
            # The click below only toggles a Frame into art mode; after a
            # failed local hold that would be a wrong result, not a fallback.
            pass
        elif self._ws_manager.remote_connected:
            if self.art_mode_status != ArtModeStatus.OFF:
                _LOGGER.warning(
                    "Skipping KEY_POWER power-off for %s: the panel is not "
                    "confirmed fully on (art mode status %s), and KEY_POWER "
                    "would turn the TV on from art mode",
                    self._host,
                    self.art_mode_status.value,
                )
            else:
                success = await self._ws_manager.send_key("KEY_POWER")
                if success:
                    if self._st_client:
                        self._st_client.invalidate_health_cache()
                    await self._async_release_session_after_command()
                    _LOGGER.info("KEY_POWER sent to %s", self._host)
                    await self.async_request_refresh()
                    return
                _LOGGER.warning("KEY_POWER fallback failed for %s", self._host)
        else:
            _LOGGER.debug("Skipping KEY_POWER - WebSocket not connected")

        # Every method failed. Drop the pending intent immediately so callers
        # and diagnostics do not retain a transition that was never sent.
        # The reported state has remained at the previous confirmed value.
        if self._state_machine.state == TVPowerState.POWERING_OFF:
            recovery = self._state_machine.previous_stable_state
            if recovery.is_transitional:
                recovery = TVPowerState.UNKNOWN
            self._state_machine.force_state(recovery, source="power_off_failed")
            # Property-only notification: publishing here would flip
            # last_update_success to True outside a poll (C#9).
            self.async_update_listeners()

        raise CommandError("All power-off methods failed", command="power_off")

    async def async_send_key(self, key: str) -> None:
        """Send a remote key."""
        await self._debounce_command()
        if not await self._ws_manager.send_key(key):
            raise CommandError("Failed to send remote key", command=key)

    @staticmethod
    def parse_key_sequence(spec: str) -> list[str | float]:
        """Parse a source key sequence into keys and pauses (seconds).

        `KEY_SOURCE+2000+KEY_LEFT*10+KEY_ENTER` ->
        ['KEY_SOURCE', 2.0, 'KEY_LEFT' x10, 'KEY_ENTER']. Raises ValueError
        on anything else, so a typo in the options fails the service call
        instead of sending a partial sequence.
        """
        steps: list[str | float] = []
        for raw in spec.split("+"):
            token = raw.strip()
            if not token:
                raise ValueError(f"empty step in key sequence {spec!r}")
            if token.isdigit():
                steps.append(int(token) / 1000)
                continue
            key, _, count = token.partition("*")
            key = key.strip().upper()
            if not key.startswith("KEY_") or not key[4:].replace("_", "").isalnum():
                raise ValueError(f"bad key {token!r} in key sequence {spec!r}")
            repeats = int(count) if count.strip() else 1
            if repeats < 1:
                raise ValueError(f"bad repeat {token!r} in key sequence {spec!r}")
            steps.extend([key] * repeats)
        if len(steps) > SOURCE_SEQUENCE_MAX_STEPS:
            raise ValueError(f"key sequence {spec!r} is too long")
        return steps

    async def _async_send_key_sequence(self, spec: str) -> None:
        """Send a single key or a `+`-joined key sequence (v3.6)."""
        try:
            steps = self.parse_key_sequence(spec)
        except ValueError as err:
            raise CommandError(str(err), command="select_source") from err
        if (
            not self._ws_manager.remote_connected
            and self.tv_state in (TVState.ON, TVState.ART_MODE)
        ):
            # A user-requested switch on a lit panel may open the session.
            await self._ws_manager.connect()
        async with self._command_lock:
            await self._debounce_locked()
            first = True
            for step in steps:
                if isinstance(step, float):
                    await asyncio.sleep(step)
                    continue
                if not first:
                    await asyncio.sleep(SOURCE_SEQUENCE_KEY_INTERVAL)
                first = False
                if not await self._ws_manager.send_key(step):
                    raise CommandError(
                        f"Failed to send {step} in source sequence", command=step
                    )
            self._last_command_time = time.monotonic()

    async def _debounce_command(self) -> None:
        """Space commands out.

        Waits out the remaining debounce window instead of silently dropping
        the command - a dropped KEY_POWER (art mode toggle) right after
        another key made scripted sequences no-op with no error.
        """
        async with self._command_lock:
            await self._debounce_locked()

    async def _debounce_locked(self) -> None:
        """Debounce body; the caller must already hold `_command_lock`."""
        wait = COMMAND_DEBOUNCE_SECONDS - (
            time.monotonic() - self._last_command_time
        )
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_command_time = time.monotonic()

    # =========================================================================
    # Art Mode Control
    # =========================================================================

    def _art_mode_toggle_needed(self, enabled: bool) -> bool:
        """Whether a KEY_POWER art toggle would actually do the right thing."""
        current_in_art_mode = self.art_mode_status == ArtModeStatus.ON
        tv_is_off = self.tv_state == TVState.OFF

        if enabled:
            # Entering art mode is KEY_POWER on a fully-on panel, so the guard
            # is positive on purpose — same reasoning as the power-off
            # fallback (W#9). `art_mode_status` is UNAVAILABLE for OFF /
            # STANDBY / UNKNOWN, so the old negative test ("tv_state is not
            # OFF") let the ambiguous off-or-art STANDBY through, and on a
            # dark panel KEY_POWER turns the TV fully ON. Only a WS-confirmed
            # fully-on panel (art_mode_status OFF) may be toggled into art.
            if self.art_mode_status == ArtModeStatus.OFF:
                return True
            if not current_in_art_mode:
                _LOGGER.warning(
                    "Skipping art mode enable for %s: the panel is not "
                    "confirmed fully on (art mode status %s), and KEY_POWER "
                    "would turn a dark TV on",
                    self._host,
                    self.art_mode_status.value,
                )
            return False
        if not current_in_art_mode and not tv_is_off:
            return False
        return True

    async def async_set_art_mode(self, enabled: bool) -> bool:
        """Toggle art mode. Returns False when the toggle was refused.

        The guards are re-evaluated INSIDE `_command_lock` (W#8): unlocked,
        two concurrent callers both read the pre-toggle state, both pass, and
        the second KEY_POWER undoes the first.

        A refusal is deliberate — KEY_POWER at a panel that is not confirmed
        fully on would wake a dark TV rather than switch it into art — but it
        is still a no-op, and the caller has to be able to tell it apart from
        a dispatched command (C9).
        """
        async with self._command_lock:
            if not self._art_mode_toggle_needed(enabled):
                return False
            await self._debounce_locked()
            if not await self._ws_manager.send_key("KEY_POWER"):
                raise CommandError(
                    "Failed to toggle art mode", command="set_art_mode"
                )
            self._state_machine.process_event(
                StateEvent.CMD_ENTER_ART_MODE
                if enabled
                else StateEvent.CMD_EXIT_ART_MODE
            )
        await asyncio.sleep(0.5)
        return True

    async def async_select_source(self, source: str) -> None:
        """Select input source."""
        if source == "Art Mode":
            await self.async_set_art_mode(True)
            self._current_source = "Art Mode"
            return

        # Find SmartThings source ID
        target_st_id = None
        if self._st_client:
            for source_id, display_name in self._st_source_map.items():
                if display_name == source or source_id == source:
                    target_st_id = source_id
                    break

        if target_st_id and self._st_input_source == target_st_id:
            self._current_source = source
            return

        if self.art_mode_status == ArtModeStatus.ON:
            await self.async_set_art_mode(False)
            await asyncio.sleep(1)

        if self._st_client and target_st_id:
            st_ok = False
            try:
                st_ok = await self._st_client.set_input_source(target_st_id)
            except AuthenticationError as err:
                _LOGGER.warning(
                    "SmartThings auth failed selecting source on %s; "
                    "falling back to remote key: %s",
                    self._host,
                    err,
                )
            if st_ok:
                self._current_source = source
                await self.async_request_refresh()
                return

        # Fallback to the configured key, key sequence or NOOP (v3.6).
        key = (self._default_source_list.get(source) or "").strip()
        if key.upper() == SOURCE_NOOP:
            self._current_source = source
            self.async_update_listeners()
            return
        if key.startswith("KEY_"):
            await self._async_send_key_sequence(key)
            self._current_source = source
            await self.async_request_refresh()
            return

        raise CommandError(f"Failed to select source: {source}", command="select_source")

    async def async_launch_app(self, app_id: str) -> None:
        """Launch an application."""
        if self.art_mode_status == ArtModeStatus.ON:
            await self.async_set_art_mode(False)
            await asyncio.sleep(1)
        if not await self._ws_manager.run_app(app_id):
            raise CommandError(f"Failed to launch app {app_id}", command="launch_app")

    # =========================================================================
    # Artwork Control
    # =========================================================================

    async def async_select_artwork(self, content_id: str, show: bool = True) -> None:
        """Select artwork to display."""
        if self._art_api:
            if not await self._art_api.select_artwork(content_id, show=show):
                raise CommandError(f"Failed to select artwork {content_id}", command="select_artwork")
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="select_artwork")

    async def async_upload_image(self, data: bytes, file_type: str = "JPEG", matte: str | None = None) -> str | None:
        """Upload an image to the TV."""
        if self._art_api:
            result = await self._art_api.upload_image(data, file_type=file_type, matte=matte)
            if not result:
                raise CommandError("Failed to upload image", command="upload_image")
            await self.async_request_refresh()
            return result
        raise CommandError("Art API unavailable", command="upload_image")

    async def async_delete_artwork(self, content_id: str) -> None:
        """Delete artwork from the TV."""
        if self._art_api:
            if not await self._art_api.delete_artwork(content_id):
                raise CommandError(f"Failed to delete artwork {content_id}", command="delete_artwork")
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="delete_artwork")

    async def async_set_matte(self, content_id: str, matte_type: str, matte_color: str = "neutral") -> None:
        """Set artwork matte."""
        if self._art_api:
            if not await self._art_api.set_matte(content_id, matte_type, matte_color):
                raise CommandError(f"Failed to set matte on {content_id}", command="set_matte")
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="set_matte")

    async def async_set_photo_filter(self, content_id: str, filter_type: str) -> None:
        """Set photo filter.

        Routed through the ArtModeAPI wrapper, which owns the availability
        gate, the timeout, backoff accounting and transport-death reporting
        (W#13) — the raw client did none of that.
        """
        if self._art_api:
            if not await self._art_api.set_photo_filter(content_id, filter_type):
                raise CommandError(
                    f"Failed to set filter on {content_id}",
                    command="set_photo_filter",
                )
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="set_photo_filter")

    async def async_set_slideshow(
        self,
        duration: int = DEFAULT_SLIDESHOW_DURATION,
        shuffle: bool = DEFAULT_SLIDESHOW_SHUFFLE,
        category: int = DEFAULT_SLIDESHOW_CATEGORY,
    ) -> None:
        """Configure slideshow."""
        if self._art_api:
            if not await self._art_api.set_slideshow(duration=duration, shuffle=shuffle, category=category):
                raise CommandError("Failed to set slideshow", command="set_slideshow")
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="set_slideshow")

    async def async_stop_slideshow(self) -> None:
        """Stop slideshow."""
        if self._art_api:
            if not await self._art_api.set_slideshow(duration=0):
                raise CommandError("Failed to stop slideshow", command="stop_slideshow")
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="stop_slideshow")

    @property
    def slideshow_active(self) -> bool:
        """Check if slideshow is active."""
        if self._slideshow_status and isinstance(self._slideshow_status, dict):
            value = self._slideshow_status.get("value", "off")
            if value is None:
                return False
            if isinstance(value, int):
                return value != 0
            return value not in ("off", "0", "")
        return False

    async def async_select_random_artwork(self) -> None:
        """Select random artwork."""
        if not self._artwork_list:
            return
        choices = self._artwork_list
        if self._current_artwork and len(choices) > 1:
            current_id = self._current_artwork.get("content_id")
            choices = [a for a in choices if a.get("content_id") != current_id]
        if choices:
            artwork = random.choice(choices)
            await self.async_select_artwork(artwork.get("content_id"))

    async def async_next_artwork(self) -> None:
        """Select next artwork in list."""
        if not self._artwork_list or len(self._artwork_list) < 2:
            return
        current_id = self._current_artwork.get("content_id") if self._current_artwork else None
        if not current_id:
            await self.async_select_artwork(self._artwork_list[0].get("content_id"))
            return
        for i, art in enumerate(self._artwork_list):
            if art.get("content_id") == current_id:
                next_idx = (i + 1) % len(self._artwork_list)
                await self.async_select_artwork(self._artwork_list[next_idx].get("content_id"))
                return
        await self.async_select_artwork(self._artwork_list[0].get("content_id"))

    async def async_previous_artwork(self) -> None:
        """Select previous artwork in list."""
        if not self._artwork_list or len(self._artwork_list) < 2:
            return
        current_id = self._current_artwork.get("content_id") if self._current_artwork else None
        if not current_id:
            await self.async_select_artwork(self._artwork_list[-1].get("content_id"))
            return
        for i, art in enumerate(self._artwork_list):
            if art.get("content_id") == current_id:
                prev_idx = (i - 1) % len(self._artwork_list)
                await self.async_select_artwork(self._artwork_list[prev_idx].get("content_id"))
                return
        await self.async_select_artwork(self._artwork_list[-1].get("content_id"))

    async def async_set_favorite_artwork(self, content_id: str, is_favorite: bool) -> None:
        """Set artwork as favorite."""
        if self._art_api:
            if not await self._art_api.set_favorite(content_id, is_favorite):
                raise CommandError(f"Failed to set favorite for {content_id}", command="set_favorite")
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="set_favorite")

    async def async_set_art_brightness(self, brightness: int) -> None:
        """Set art mode brightness (0-100 scale)."""
        if self._art_api:
            if await self._art_api.set_brightness(brightness):
                self._art_brightness = brightness
                await self.async_request_refresh()
                return
            raise CommandError("Failed to set art brightness", command="set_brightness")
        raise CommandError("Art API unavailable", command="set_brightness")

    async def async_set_mute(self, mute: bool) -> None:
        """Set absolute mute state.

        SmartThings-first (it has real mute/unmute commands); the WebSocket
        KEY_MUTE is a toggle, so it is only a safe fallback when the current
        state is known and differs from the target.
        """
        if self._st_client:
            st_ok = False
            try:
                st_ok = await (
                    self._st_client.mute() if mute else self._st_client.unmute()
                )
            except AuthenticationError as err:
                _LOGGER.warning(
                    "SmartThings auth failed for mute on %s; "
                    "falling back to KEY_MUTE: %s",
                    self._host,
                    err,
                )
            if st_ok:
                self._is_muted = mute
                return

        if self._is_muted == mute:
            return  # Already in the requested state; a toggle would undo it
        if self._ws_manager.remote_connected:
            if await self._ws_manager.send_key("KEY_MUTE"):
                self._is_muted = mute
                return
        raise CommandError("Failed to set mute", command="set_mute")

    async def async_set_volume_level(self, level: int) -> bool:
        """Set volume level via SmartThings API.

        Args:
            level: Volume level (0-100)

        Returns:
            True on success, False if SmartThings unavailable or call failed.
        """
        if self._st_client:
            try:
                if await self._st_client.set_volume(level):
                    self._volume_level = level
                    return True
            except AuthenticationError as err:
                _LOGGER.warning(
                    "SmartThings auth failed setting volume on %s: %s",
                    self._host,
                    err,
                )
        return False

    async def async_set_motion_sensitivity(self, sensitivity: str) -> None:
        """Set motion sensor sensitivity.

        The ArtModeAPI wrapper accepts the human-readable levels and owns the
        TV-value mapping (W#13).
        """
        if self._art_api:
            if not await self._art_api.set_motion_sensitivity(sensitivity):
                raise CommandError(
                    "Failed to set motion sensitivity",
                    command="set_motion_sensitivity",
                )
            self._motion_sensitivity = sensitivity
            await self.async_request_refresh()
            return
        raise CommandError("Art API unavailable", command="set_motion_sensitivity")

    # =========================================================================
    # Lifecycle
    # =========================================================================

    async def async_shutdown(self) -> None:
        """Shutdown the coordinator.

        `super()` FIRST (W#4/C#12): it cancels the scheduled refresh, shuts
        the debouncer down and sets the shutdown flag — none of which used to
        happen, so a reload left two coordinators polling the same TV. The
        disconnect goes last and is bounded, because since v3.3 it serialises
        on the manager's connect lock and can queue behind an in-flight
        connect.
        """
        await super().async_shutdown()

        # Nothing owns these Repairs issues once the entry is gone (S#7).
        for issue_id in (
            f"st_auth_failed_{self.entry.entry_id}",
            f"no_power_evidence_{self.entry.entry_id}",
            f"websocket_unauthorized_{self.entry.entry_id}",
        ):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._st_auth_failed = False
        self._no_evidence_issue_active = False
        self._ws_pairing_issue_active = False

        try:
            await asyncio.wait_for(
                self._ws_manager.disconnect(),
                timeout=_SHUTDOWN_DISCONNECT_TIMEOUT,
            )
        except (asyncio.TimeoutError, TimeoutError):
            _LOGGER.warning(
                "Timed out closing the WebSocket session to %s during "
                "shutdown; abandoning it",
                self._host,
            )

    def get_diagnostics(self) -> dict[str, Any]:
        """Get diagnostic data."""
        return {
            "state_machine": self._state_machine.get_stats(),
            "websocket": self._ws_manager.get_stats(),
            "art_api": self._art_api.get_stats() if self._art_api else None,
            "smartthings": self._st_client.get_stats() if self._st_client else None,
            "st_auth_failed": self._st_auth_failed,
            "st_using_runtime_fallback": self._st_using_runtime_fallback,
            # v3.3 power truth
            "panel_state": self.panel_state,
            "power_source_of_truth": self.power_source_of_truth,
            "pending_command": self.pending_command,
            "unreadable_polls": self._unreadable_polls,
            "no_evidence_polls": self._no_evidence_polls,
            "last_st_power_timestamp": self._last_st_power_timestamp,
            # The signal `async_power_on` actually gates on (C1). The
            # v3.3.1 investigation ran on `power_source_of_truth` being
            # visible here; the guard's real input needs to be too.
            "art_panel_confirmed": self.art_panel_confirmed,
            "art_confirmed_at": self._art_confirmed_at,
            "transition_started_at": self._state_machine.transition_started_at,
        }
