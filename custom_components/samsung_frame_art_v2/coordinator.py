"""DataUpdateCoordinator for Samsung Frame TV v2.

Local-only since v3.7 (SmartThings support removed). Evidence and control:
- the TV's REST API (8001, PowerState) for power evidence,
- Samsung IP Control (1516, JSON-RPC, paired token) for power/art/input/
  volume commands and input/volume/art reads while the TV is on,
- the remote-control + art WebSocket (8002) for artwork data and keys,
- Wake-on-LAN for power-on from deep sleep.

Modules:
- core/state_machine.py for event-driven state management
- core/retry.py for exponential backoff with jitter
- api/ip_control.py for IP Control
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
from datetime import timedelta
from typing import Any

import wakeonlan

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_DEVICE_ID, CONF_TYPE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .core.compat import device_for_entry
from .core.state_machine import TVStateMachine, TVPowerState, StateEvent
from .samsungtvws.async_rest import SamsungTVAsyncRest
from .core.retry import BackoffConfig
from .api.ip_control import (
    IPControlClient,
    IPControlCommandFailed,
    IPControlError,
    IPControlMethodUnavailable,
    IPControlUnauthorized,
    is_ip_control_input,
)
from .api.websocket import WebSocketManager, WebSocketConfig
from .api.art_mode import ArtModeAPI, ArtModeConfig

from .const import (
    CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING,
    CONF_IP_CONTROL_TOKEN,
    LOCAL_POWER_TIMEOUT, LOCAL_UNREACHABLE_OFF_POLLS,
    SOURCE_SEQUENCE_KEY_INTERVAL, SOURCE_SEQUENCE_MAX_STEPS, SOURCE_NOOP,
    LOCAL_POWER_OFF_MAX_HOLD, LOCAL_POWER_OFF_POLL_INTERVAL, WOL_PACKET_REPEATS,
    IP_CONTROL_INPUT_RETRY_INTERVAL, IP_CONTROL_INPUT_RETRY_TIMEOUT,
    IP_CONTROL_POWER_ON_TIMEOUT, ART_MODE_SOURCE,
    POWER_SOURCE_LOCAL, POWER_SOURCE_IP_CONTROL,
    DOMAIN, CONF_HOST, CONF_MAC, CONF_PORT, CONF_TOKEN_FILE,
    CONF_UPDATE_INTERVAL, CONF_SOURCE_LIST,
    DEFAULT_PORT, DEFAULT_UPDATE_INTERVAL, DEFAULT_SOURCE_LIST,
    ArtModeStatus, TVState,
    ART_CONFIRMATION_MAX_AGE,
    ATTR_ARTWORK_LIST, ATTR_CURRENT_ARTWORK, ATTR_ART_MODE_STATUS,
    ATTR_TV_STATE, ATTR_SLIDESHOW_STATUS,
    ATTR_LOCAL_DATA_STALE, ATTR_PENDING_COMMAND, ATTR_PANEL_STATE,
    ATTR_POWER_SOURCE_OF_TRUTH,
    PANEL_STATE_ON, PANEL_STATE_ART, PANEL_STATE_DARK, PANEL_STATE_UNKNOWN,
    POWER_SOURCE_WEBSOCKET, POWER_SOURCE_CACHED,
    REST_API_PORT, REST_API_TIMEOUT,
    MAX_CONNECTION_FAILURES, OFF_UPDATE_INTERVAL, TRANSITIONAL_UPDATE_INTERVAL,
    COMMAND_DEBOUNCE_SECONDS,
    DEFAULT_SLIDESHOW_DURATION, DEFAULT_SLIDESHOW_SHUFFLE, DEFAULT_SLIDESHOW_CATEGORY,
    TRIGGER_ART_MODE_ON, TRIGGER_ART_MODE_OFF, TRIGGER_ARTWORK_CHANGED,
    TRIGGER_TV_TURNED_ON, TRIGGER_TV_TURNED_OFF,
    BACKOFF_INITIAL_DELAY, BACKOFF_MAX_DELAY, BACKOFF_MULTIPLIER, BACKOFF_JITTER,
    MAC_DISCOVERY_RETRY_INTERVAL, MAC_DISCOVERY_TIMEOUT,
    WS_PAIRING_ISSUE_THRESHOLD, identity_root, token_file_path,
)
from .core.errors import CommandError

_LOGGER = logging.getLogger(__name__)
# Bound on how long async_shutdown() waits for the WebSocket teardown. Since
# v3.3 `disconnect()` serialises on the manager's connect lock, so it can queue
# behind an in-flight connect (2 x connect_timeout = 30s) — wait a little
# longer than that, then give up rather than hanging HA's shutdown (W#4).
_SHUTDOWN_DISCONNECT_TIMEOUT = 35.0


@dataclass
class _PollEvidence:
    """What one power poll (the TV's REST PowerState) established.

    `state` is populated only for evidence that was actually dispatched to
    the state machine: `TVState.ON` means "REST answered `on`" (lit — with
    artwork or an input), `TVState.OFF` confirmed dark. `established` is the
    narrower claim that the dispatch *decided* the reported state (C1).
    """

    state: TVState | None = None
    established: bool = False


class SamsungFrameCoordinator(DataUpdateCoordinator):
    """Coordinator for Samsung Frame TV data updates.

    Uses modular architecture with dedicated components for:
    - State management (TVStateMachine)
    - IP Control (IPControlClient), when paired
    - WebSocket connections (WebSocketManager)
    - Art Mode API (ArtModeAPI)
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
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

        # The TV's own REST PowerState is the power evidence (v3.5 local-only
        # mode, the only mode since v3.7). A deliberate, opt-out exception to
        # the "no background 8001 read" rule — see CLAUDE.md.
        self._local_power_polling = bool(
            entry.options.get(CONF_LOCAL_POWER_POLLING, DEFAULT_LOCAL_POWER_POLLING)
        )
        self._local_unreachable_polls = 0
        # The most recent REST PowerState answer ("on"/"standby"/...), None
        # when the last read got no answer or none was made. IP Control
        # power-on is only tried while the TV's network is known to be awake.
        self._last_local_power_state: str | None = None
        # Count, not bool (v3.7.6): overlapping switches must not clear each
        # other's in-flight marker.
        self._source_switch_pending = 0

        # IP Control (v3.7). None when the entry was never paired.
        token = entry.data.get(CONF_IP_CONTROL_TOKEN)
        self._ip_control: IPControlClient | None = (
            IPControlClient(
                async_get_clientsession(hass, verify_ssl=False),
                self._host,
                token,
            )
            if token
            else None
        )
        # Set once the TV rejected the stored token: IP Control is then left
        # alone (every command falls back) until the user re-pairs, which
        # reloads the entry.
        self._ip_control_auth_failed = False
        # inputSource as last READ over IP Control (raw, e.g. "HDMI2").
        self._ip_input_source: str | None = None

        # Initialize state machine. The callback only notifies listeners
        # (C#17); it must never publish a data dict, because the dict for the
        # poll in progress does not exist yet.
        self._state_machine = TVStateMachine(
            on_state_change=self._on_state_change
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
        self._current_source: str | None = None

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

        `art_mode_status == ON` is the state machine's memory, and a memory
        can outlive the panel going dark. This property is the narrower
        question a wake-capable command has to ask, and only a positive
        sighting can answer it: entering art over the WebSocket, an art-API
        read, or an IP Control `artModeOn` read next to a REST `on`. Any
        later observation that does not see a lit art panel revokes it.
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
        transition = {
            TVPowerState.POWERING_ON: "power_on",
            TVPowerState.POWERING_OFF: "power_off",
            TVPowerState.ENTERING_ART_MODE: "enter_art_mode",
            TVPowerState.EXITING_ART_MODE: "exit_art_mode",
        }.get(self._state_machine.state)
        if transition is not None:
            # A state-machine transition wins (v3.7.6): consumers such as the
            # art switch's optimistic state wait on these exact values.
            return transition
        if self._source_switch_pending:
            # v3.7.5: an input switch is not done until the TV reports the
            # new input; AV sync automations wait on this attribute.
            return "select_source"
        return None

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
        return list(self._default_source_list.keys())

    @property
    def current_source(self) -> str | None:
        """The input the TV is on, as a name from the options source list.

        Art mode is "Art Mode". With IP Control paired, the input READ from
        the TV (getTVStates, each poll while it is on) is mapped back to the
        option whose value names it; an input no option maps reports raw
        ("HDMI2"). Without IP Control the TV cannot report its input, so this
        is the source Home Assistant last selected (v3.6).
        """
        if self.art_mode_status == ArtModeStatus.ON:
            return ART_MODE_SOURCE
        if self._ip_input_source and self.tv_state == TVState.ON:
            return self._source_name_for_input(self._ip_input_source)
        return self._current_source

    def _source_name_for_input(self, raw: str) -> str:
        """Reverse-map an IP Control inputSource onto the source list."""
        wanted = raw.strip().upper()
        if self._current_source and (
            (self._default_source_list.get(self._current_source) or "")
            .strip()
            .upper()
            == wanted
        ):
            # Two options may name the same input; keep the one picked.
            return self._current_source
        for name, value in self._default_source_list.items():
            if str(value).strip().upper() == wanted:
                return name
        return raw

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
    def ip_control_paired(self) -> bool:
        """True when the entry holds an IP Control token (v3.7)."""
        return self._ip_control is not None

    @property
    def ip_control_ready(self) -> bool:
        """Paired, and the TV has not rejected the token since setup."""
        return self._ip_control is not None and not self._ip_control_auth_failed

    @property
    def local_power_polling(self) -> bool:
        """True when each update reads the TV's REST PowerState."""
        return self._local_power_polling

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
        # state changes only from REST/IP Control or art-status observations.
        _LOGGER.debug("WebSocket connection changed: connected=%s", connected)

    def _clear_art_caches(self) -> None:
        """Drop art-mode data that can no longer be trusted."""
        self._artwork_list = []
        self._artwork_list_observed = False
        self._current_artwork = None
        self._slideshow_status = None
        self._art_brightness = None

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
        device = device_for_entry(
            device_registry, (DOMAIN, self._identity_root), self.entry.entry_id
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

        1. resolve timed-out transitions,
        2. read the TV's REST PowerState (power evidence),
        3. while REST says `on`: read art mode / input / volume over IP
           Control when paired,
        4. publish a describable state — refusal to probe, a pending command
           or stale art data are successful updates, not `UpdateFailed`.
        """
        # Check for timed-out transitions
        self._state_machine.check_transition_timeout()

        if self.local_power_polling:
            poll = await self._async_poll_local_power()
        else:
            poll = _PollEvidence()

        # IP Control is only ever polled right after the TV's REST API said
        # "on" in this same update — never while it is silent or in standby
        # (CLAUDE.md transport invariants).
        if poll.state == TVState.ON and self.ip_control_ready:
            await self._async_poll_ip_control()

        powered_evidence = poll.state == TVState.ON

        raw_state = self._state_machine.state

        # A refresh can overlap the command's power-off. Never issue local
        # reads during POWERING_OFF — but a pending command is a describable
        # condition, not a broken entity (C#7).
        if raw_state == TVPowerState.POWERING_OFF:
            self._apply_update_interval()
            self._last_successful_update = time.time()
            self._check_and_fire_triggers()
            return self._build_data(local_data_stale=True)

        # Confirmed dark (REST standby / silent, or a resolved power-off).
        # Close both scarce TV sessions and perform zero local I/O; queued
        # callbacks are ignored by _on_art_event.
        #
        # `tv_state` is `reported_state`, which during a transition is the
        # PREVIOUS stable state — so without the transitional guard a
        # power-on issued from OFF took this branch on every poll, skipping
        # both the REST confirmation and the authorized connect.
        if (
            self.tv_state == TVState.OFF
            and poll.state is not None
            and not raw_state.is_transitional
        ):
            await self._ws_manager.disconnect(notify=False)
            self._clear_art_caches()
            self._ip_input_source = None
            self._apply_update_interval()
            self._last_successful_update = time.time()
            self._check_and_fire_triggers()
            return self._build_data()

        # All *new* local I/O requires fresh evidence that the panel is lit,
        # or an explicit pending power-on. An already-open session on an
        # already-confirmed powered TV may keep being used: reading over an
        # existing socket wakes nothing (C#6).
        powered_and_connected = (
            self.tv_state in (TVState.ON, TVState.ART_MODE)
            and self._ws_manager.is_connected
        )
        local_io_authorized = (
            raw_state == TVPowerState.POWERING_ON
            or powered_evidence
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
        # is authorized only by fresh evidence of a lit panel or an explicit
        # power-on command already in progress.
        if not self._ws_manager.is_connected:
            connection_authorized = (
                powered_evidence
                # The TV answering "PowerState: on" over its own REST API is
                # the strongest evidence there is that it is awake.
                or locally_confirmed_on
                # With REST power evidence a wake is confirmed by REST; a
                # WebSocket handshake against a still-dark TV only blocks
                # the poll (up to connect_timeout) and then failed it
                # (v3.7.1). Without it, the pending power-on still
                # authorizes the connect.
                or (
                    raw_state == TVPowerState.POWERING_ON
                    and not self.local_power_polling
                )
            )
            if not connection_authorized:
                return await self._async_publish_without_local_io(poll)
            connected = await self._ws_manager.connect()
            if not connected:
                # The REST PowerState read is an evidence source in its own
                # right: if it just answered, the entity is not blind (D3).
                if (
                    poll.state is not None
                    or locally_confirmed_on
                    or raw_state.is_transitional
                ):
                    # A pending command is a describable state, never an
                    # unavailable entity: HA drops service calls (a second
                    # turn_on, a cancel) to unavailable entities (v3.7.1).
                    _LOGGER.debug(
                        "WebSocket to %s failed; publishing REST power truth",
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
                    "without fresh power evidence"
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
            # art_mode=off alone is ambiguous. Combine it with a fresh REST
            # PowerState `on`, or explicit exit-art intent.
            self._revoke_art_confirmation()
            if self._state_machine.process_event(StateEvent.POLL_ON):
                self._power_truth_source = POWER_SOURCE_WEBSOCKET
        return False

    async def _async_publish_without_local_io(
        self, poll: _PollEvidence
    ) -> dict[str, Any]:
        """Close local sessions and publish whatever truth we do have.

        Refusing to probe is a policy, not a failure (D3). A poll that read
        nothing usable — one unanswered REST read (below
        LOCAL_UNREACHABLE_OFF_POLLS), or the `local_power_polling` option
        turned off — serves the last state: going unavailable there made HA
        drop the user's turn_on (v3.5.2).
        """
        # Reap clients even when _mark_dead() already flipped the public
        # flag; otherwise half-dead sessions can survive indefinitely.
        await self._ws_manager.disconnect(notify=False)
        if self.tv_state == TVState.OFF:
            # Only a CONFIRMED dark panel invalidates art data.
            self._clear_art_caches()
        self._apply_update_interval()

        if poll.state is None:
            self._power_truth_source = POWER_SOURCE_CACHED
        self._last_successful_update = time.time()
        self._check_and_fire_triggers()
        return self._build_data(local_data_stale=True)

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
        """Power evidence from the TV's REST PowerState (v3.5).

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
        power_state = await self._async_read_local_power_state()
        self._last_local_power_state = power_state
        # Read AFTER the await (v3.7.1): the read can take seconds against a
        # silent TV, and a command issued meanwhile must be judged by the
        # guards below — a stale snapshot let a dark read cancel a fresh
        # power-on and an `on` read cancel a fresh power-off.
        raw_state = self._state_machine.state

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
            # "Powered": the IP Control art read (when paired) or the art
            # channel's status moves a panel between ART_MODE and ON
            # (the art WebSocket's art=off alone is ambiguous).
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
                try:
                    await self.hass.async_add_executor_job(
                        self._send_wol, broadcasts
                    )
                except Exception as err:  # noqa: BLE001 - never fail a poll
                    _LOGGER.debug("WoL resend for %s failed: %s", self._host, err)
            return poll
        poll.state = TVState.OFF
        self._state_machine.process_event(StateEvent.CONFIRMED_OFF)
        poll.established = self.tv_state == TVState.OFF
        if poll.established:
            self._power_truth_source = POWER_SOURCE_LOCAL
            self._revoke_art_confirmation()
        return poll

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
        # a wake takes seconds to tens of seconds to land — the panel is
        # EXPECTED to read dark for most of that window. Emitting
        # CONFIRMED_OFF from such a read cancelled the POWERING_ON intent
        # within 150ms (observed live 2026-08-26) and made HA report "off"
        # through the whole in-flight wake. Failure resolution belongs to
        # the state machine's 45s transition timeout.
        if power_state == "on":
            self._power_truth_source = POWER_SOURCE_LOCAL
            self._state_machine.process_event(StateEvent.CONFIRMED_ON)
            return True
        return False

    # =========================================================================
    # IP Control (v3.7)
    # =========================================================================

    def _note_ip_control_unauthorized(self) -> None:
        """The TV rejected the token: stop using it and tell the user.

        A TV keeps one IP Control token, so pairing anything else with it
        (another Home Assistant, a phone app) silently revokes ours. Nothing
        can recover without someone accepting the prompt on the TV, so this
        is an instructions-only Repairs issue pointing at the options flow's
        "Pair IP Control"; re-pairing reloads the entry, which clears it.
        """
        if self._ip_control_auth_failed:
            return
        self._ip_control_auth_failed = True
        _LOGGER.warning(
            "The TV at %s rejected the IP Control token; falling back to "
            "WebSocket keys and Wake-on-LAN until it is re-paired",
            self._host,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"ip_control_unauthorized_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="ip_control_unauthorized",
            translation_placeholders={"host": str(self._host)},
        )

    async def _async_poll_ip_control(self) -> None:
        """Read art mode, input, volume and mute over IP Control.

        Only called right after REST answered `on` in the same update (the
        TV's network is up; this cannot wake it). The art read is a power
        companion to REST: REST `on` + `artModeOn` is a lit art panel, REST
        `on` + `artModeOff` a panel on an input. Never raises: a failed read
        changes nothing.
        """
        client = self._ip_control
        if client is None:
            return
        try:
            art_on = await client.get_art_mode()
        except IPControlUnauthorized:
            self._note_ip_control_unauthorized()
            return
        except IPControlError as err:
            _LOGGER.debug("IP Control art read on %s failed: %s", self._host, err)
            art_on = None

        raw_state = self._state_machine.state  # after the await (v3.7.1)
        if art_on is not None and raw_state not in (
            TVPowerState.POWERING_OFF,
            TVPowerState.POWERING_ON,
        ):
            if art_on:
                self._note_art_confirmed()
                if self._state_machine.process_event(StateEvent.POLL_ART_MODE):
                    self._power_truth_source = POWER_SOURCE_IP_CONTROL
                    if self._art_api:
                        self._art_api.reset_backoff()
            else:
                self._revoke_art_confirmation()
                if self._state_machine.process_event(StateEvent.POLL_ON):
                    self._power_truth_source = POWER_SOURCE_IP_CONTROL

        if self._state_machine.state == TVPowerState.POWERING_OFF:
            # Never talk to a TV that is going down (v3.7.1).
            return
        try:
            states = await client.get_tv_states()
        except IPControlUnauthorized:
            self._note_ip_control_unauthorized()
            return
        except IPControlError as err:
            _LOGGER.debug("IP Control state read on %s failed: %s", self._host, err)
            return
        source = states.get("inputSource")
        if isinstance(source, str) and source:
            self._ip_input_source = source
        try:
            if states.get("volume") is not None:
                self._volume_level = int(states["volume"])
        except (TypeError, ValueError):
            pass
        mute = states.get("mute")
        if mute in ("muteOn", "muteOff"):
            self._is_muted = mute == "muteOn"

    async def _async_verify_input(
        self, client, target: str, deadline: float
    ) -> None:
        """Wait until the TV itself reports `target`, re-sending as needed.

        The TV answers inputSourceControl "OK" yet ignores it when it lands
        right after another command (an art exit, a powerOn to a lit TV) —
        seen live 2026-12-05 (v3.7.5). Read back every 0.5 s and re-send
        every 2 s, under the SAME deadline as the send loop (v3.7.6), so one
        switch holds the command lock for at most ~6 s. A read-back that
        times out or fails is "unknown", not a failed switch (the switch may
        well have landed); only a rejected token propagates.
        """
        last_send = time.monotonic()
        current: str | None = None
        while True:
            await asyncio.sleep(IP_CONTROL_INPUT_RETRY_INTERVAL)
            if self._state_machine.state in (
                TVPowerState.POWERING_OFF,
                TVPowerState.OFF,
            ):
                # Checked BEFORE any further I/O: never talk to a TV that is
                # going down (v3.7.1/v3.7.6).
                raise CommandError(
                    f"TV is powering off; not selecting {target}",
                    command="select_source",
                )
            try:
                current = await client.get_input()
            except IPControlUnauthorized:
                raise
            except IPControlError as err:
                _LOGGER.debug("Input read-back on %s failed: %s", self._host, err)
                current = None
            if isinstance(current, str) and current.strip().upper() == target:
                return
            now = time.monotonic()
            if now >= deadline:
                raise CommandError(
                    f"The TV accepted {target} but stayed on {current}",
                    command="select_source",
                )
            if now - last_send >= 2.0:
                _LOGGER.debug(
                    "%s still on %s; re-sending %s", self._host, current, target
                )
                try:
                    await client.set_input(target)
                except IPControlUnauthorized:
                    raise
                except IPControlError as err:
                    _LOGGER.debug("Input re-send on %s failed: %s", self._host, err)
                last_send = now

    async def _async_ip_select_input(self, source: str, value: str) -> None:
        """Switch to an IP Control input, leaving art mode first if needed.

        inputSourceControl answers "Method not found" in art mode and for
        ~2 s after art mode is turned off, so: artModeOff when the panel is
        (or turns out to be) in art, then retry the switch every 0.5 s for up
        to ~6 s while the method is unavailable.
        """
        client = self._ip_control
        if client is None or not self.ip_control_ready:
            raise CommandError(
                f"Source {source!r} ({value}) needs IP Control: pair it under "
                "the integration's Configure > Pair IP Control",
                command="select_source",
            )
        target = value.strip().upper()
        left_art = False

        async def _leave_art() -> None:
            nonlocal left_art
            left_art = True
            await client.set_art_mode(False)
            self._revoke_art_confirmation()
            self._state_machine.process_event(StateEvent.CMD_EXIT_ART_MODE)

        self._source_switch_pending += 1
        self.async_update_listeners()
        try:
            async with self._command_lock:
                await self._debounce_locked()
                if self.art_mode_status == ArtModeStatus.ON:
                    await _leave_art()
                deadline = time.monotonic() + IP_CONTROL_INPUT_RETRY_TIMEOUT
                while True:
                    try:
                        await client.set_input(target)
                        break
                    except IPControlMethodUnavailable:
                        if self._state_machine.state in (
                            TVPowerState.POWERING_OFF,
                            TVPowerState.OFF,
                        ):
                            # A power-off started meanwhile: never keep
                            # talking to a TV that is going down (v3.7.1).
                            raise CommandError(
                                f"TV is powering off; not selecting {target}",
                                command="select_source",
                            ) from None
                        if not left_art:
                            # Art mode we did not know about.
                            await _leave_art()
                            continue
                        if time.monotonic() >= deadline:
                            raise
                        await asyncio.sleep(IP_CONTROL_INPUT_RETRY_INTERVAL)
                await self._async_verify_input(client, target, deadline)
                self._last_command_time = time.monotonic()
        except IPControlUnauthorized as err:
            self._note_ip_control_unauthorized()
            raise CommandError(
                "The TV rejected the IP Control token; re-pair IP Control",
                command="select_source",
            ) from err
        except IPControlCommandFailed as err:
            raise CommandError(
                f"The TV refused input {target} (is anything connected?): {err}",
                command="select_source",
            ) from err
        except IPControlError as err:
            raise CommandError(
                f"Failed to select {target} over IP Control: {err}",
                command="select_source",
            ) from err
        finally:
            self._source_switch_pending -= 1
            self.async_update_listeners()
        self._ip_input_source = target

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

    # =========================================================================
    # Power Control
    # =========================================================================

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

    def _send_wol(self, broadcasts: list[str] | None = None) -> int:
        """Send WoL magic packets (runs in executor).

        Sends the default broadcast, the broadcast of every HA subnet that
        contains the TV (the only one that reaches a TV whose network stack
        is fully down — it answers no ARP, so a unicast packet never leaves
        the host), and a packet directed at the TV's IP for a TV routed from
        another VLAN whose NIC is still up.
        """
        sent = 0
        targets: list[str | None] = [None, *(broadcasts or ()), self._host]
        for attempt in range(WOL_PACKET_REPEATS):
            if attempt:
                time.sleep(0.2)
            for target in targets:
                try:
                    if target is None:
                        wakeonlan.send_magic_packet(self._mac)
                    else:
                        wakeonlan.send_magic_packet(self._mac, ip_address=target)
                    sent += 1
                except (OSError, ValueError) as err:
                    # Every send is guarded (v3.7.1): one unroutable target
                    # (or a malformed stored MAC) must not abort the others,
                    # crash a poll, or fail a power-on that IP Control did.
                    _LOGGER.debug(
                        "WoL to %s failed: %s", target or "255.255.255.255", err
                    )
        return sent

    async def async_power_on(self) -> None:
        """Turn on the TV.

        A TV freshly confirmed on (REST `on`, art off) is left alone. From a
        confirmed-lit art panel this means "leave art mode": IP Control
        artModeOff when paired, else KEY_POWER over the remote channel.
        Otherwise IP Control powerOn (when paired; bounded, it only reaches a
        TV whose network is up) and Wake-on-LAN (what reaches a TV whose
        network is down) are sent concurrently.
        """
        # A remembered ART_MODE is not licence to dispatch exit-art-mode: it
        # can outlive the panel going dark. Ask the panel-state question
        # directly (C1). An unconfirmed panel simply falls through to the
        # real power-on below, which reaches a lit art panel just as well.
        if self._state_machine.state == TVPowerState.ON:
            # Possibly already on, on an input (v3.7.5): re-sending powerOn +
            # WoL to a lit TV made it drop an input switch issued right after
            # — exactly what AV scripts do (turn_on, then select_source). But
            # the cached state can be up to a poll interval old (the physical
            # remote may have sent the TV to art or standby), so confirm it
            # fresh before doing nothing (v3.7.6).
            if await self._async_read_local_power_state() == "on":
                art_now: bool | None = None
                if self.ip_control_ready and self._ip_control is not None:
                    try:
                        art_now = await self._ip_control.get_art_mode()
                    except IPControlUnauthorized:
                        self._note_ip_control_unauthorized()
                    except IPControlError as err:
                        _LOGGER.debug("Art read on %s failed: %s", self._host, err)
                elif (
                    self._ws_manager.is_connected
                    and self.art_mode_status == ArtModeStatus.OFF
                ):
                    art_now = False
                if art_now is False:
                    _LOGGER.debug("%s is already on; turn_on is a no-op", self._host)
                    return
                if art_now is True:
                    # Lit art panel: record it like a poll would (ON ->
                    # ART_MODE), so the art-exit path below is the turn-on.
                    self._state_machine.process_event(StateEvent.POLL_ART_MODE)
                    self._note_art_confirmed()
        if self.art_panel_confirmed:
            if self.ip_control_ready and self._ip_control is not None:
                try:
                    await self._ip_control.set_art_mode(False)
                except IPControlUnauthorized:
                    self._note_ip_control_unauthorized()
                except IPControlError as err:
                    _LOGGER.warning(
                        "IP Control artModeOff failed on %s; trying "
                        "KEY_POWER: %s",
                        self._host,
                        err,
                    )
                else:
                    self._revoke_art_confirmation()
                    self._state_machine.process_event(StateEvent.CMD_POWER_ON)
                    await self.async_request_refresh()
                    return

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

        # Normal power on: IP Control powerOn and Wake-on-LAN go out
        # CONCURRENTLY (v3.7.6). powerOn is always tried, even when the last
        # REST read was silent (v3.7.4): the 2025 Frame's REST goes quiet for
        # a few seconds after power-off while its network stays up, and that
        # model ignores WoL. Awaiting it first delayed every deep-sleep WoL by
        # up to IP_CONTROL_POWER_ON_TIMEOUT.
        async def _ip_power_on() -> bool:
            if not self.ip_control_ready or self._ip_control is None:
                return False
            try:
                await asyncio.wait_for(
                    self._ip_control.set_power(True),
                    timeout=IP_CONTROL_POWER_ON_TIMEOUT,
                )
                return True
            except IPControlUnauthorized:
                self._note_ip_control_unauthorized()
            except (IPControlError, asyncio.TimeoutError, TimeoutError) as err:
                _LOGGER.debug(
                    "IP Control powerOn on %s failed: %s", self._host, err
                )
            return False

        async def _wol() -> int:
            if not self._mac:
                return 0
            broadcasts = await self._async_wol_broadcasts()
            return await self.hass.async_add_executor_job(
                self._send_wol, broadcasts
            )

        ip_sent, wol_sent = await asyncio.gather(_ip_power_on(), _wol())
        if self._mac:
            if wol_sent:
                _LOGGER.info(
                    "Sent %d WoL packets to %s (%s)", wol_sent, self._mac, self._host
                )
        if not wol_sent and not ip_sent:
            reasons = []
            if not self._mac:
                reasons.append("no MAC address known for Wake-on-LAN")
            elif not wol_sent:
                reasons.append("every Wake-on-LAN send failed")
            if not self.ip_control_ready:
                reasons.append("IP Control not paired")
            else:
                reasons.append(
                    "IP Control powerOn got no answer (TV network asleep?)"
                    if self._last_local_power_state is None
                    else "IP Control powerOn failed"
                )
            raise CommandError(
                "Failed to power on TV: " + "; ".join(reasons), command="power_on"
            )

        # A remembered (unconfirmed) art state must not turn this wake into
        # an art-mode exit: (ART_MODE, CMD_POWER_ON) is EXITING_ART_MODE, whose
        # timeout is short and whose dark reads never resend WoL (v3.7.1).
        if self._state_machine.state in (
            TVPowerState.ART_MODE,
            TVPowerState.ENTERING_ART_MODE,
            TVPowerState.EXITING_ART_MODE,
        ):
            self._state_machine.force_state(
                TVPowerState.POWERING_ON, source="power_on_unconfirmed_art"
            )
        else:
            self._state_machine.process_event(StateEvent.CMD_POWER_ON)
        # Without this the next poll is up to OFF_UPDATE_INTERVAL (60s)
        # away, and the transition times out at 45s before anything ever
        # tries to confirm it (C#3).
        await self.async_request_refresh()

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
        silent = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(LOCAL_POWER_OFF_POLL_INTERVAL)
            state = await self._async_read_local_power_state()
            if state is None:
                # One slow answer is not standby (v3.7.1); the poll uses the
                # same rule (LOCAL_UNREACHABLE_OFF_POLLS).
                silent += 1
                if silent >= LOCAL_UNREACHABLE_OFF_POLLS:
                    return True
                continue
            silent = 0
            if state != "on":
                return True
        await self._ws_manager.release_key("KEY_POWER")
        return False

    async def _async_release_session_after_command(self) -> None:
        """Tear the local session down without making the user wait (Perf 8).

        `disconnect()` serialises on the manager's connect lock, so a
        post-command teardown queues behind an in-flight handshake — a
        measured 16.4s on an unpaired TV (2026-08-23), all of it after the
        command itself had already succeeded.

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
        """Turn off the TV.

        IP Control powerOff when paired (standby in <2 s, no bounce). Else,
        or when it fails, a HELD KEY_POWER (v3.5.2), which takes a Frame
        fully off from the TV input and from art mode alike — only from a
        confirmed-lit panel, because with anything less there is nothing to
        hold the key against. A plain KEY_POWER click is never used: it only
        toggles a Frame into art, and from a lit art panel it turns the TV
        ON (W#9).
        """
        # Signal power-off to state machine FIRST (prevents WebSocket event confusion)
        self._state_machine.process_event(StateEvent.CMD_POWER_OFF)

        reasons: list[str] = []
        if not self.ip_control_ready:
            reasons.append("IP Control not paired")
        if self.ip_control_ready and self._ip_control is not None:
            try:
                await self._ip_control.set_power(False)
            except IPControlUnauthorized:
                self._note_ip_control_unauthorized()
                reasons.append("IP Control token rejected (re-pair)")
            except IPControlError as err:
                reasons.append(f"IP Control powerOff failed ({err})")
                _LOGGER.warning(
                    "IP Control powerOff failed on %s; trying held KEY_POWER: %s",
                    self._host,
                    err,
                )
            else:
                await self._async_release_session_after_command()
                _LOGGER.info("IP Control power off sent to %s", self._host)
                # Resolve POWERING_OFF promptly instead of leaving the entity
                # on a pending command for a whole poll interval (C#7).
                await self.async_request_refresh()
                return

        if (
            self._ws_manager.remote_connected
            and self.tv_state in (TVState.ON, TVState.ART_MODE)
        ):
            if await self._async_local_hold_power_off():
                await self._async_release_session_after_command()
                _LOGGER.info("Held KEY_POWER took %s to standby", self._host)
                await self.async_request_refresh()
                return
            _LOGGER.warning("Held KEY_POWER did not power off %s", self._host)
            reasons.append("held KEY_POWER did not reach standby")
        else:
            reasons.append(
                "remote channel down"
                if not self._ws_manager.remote_connected
                else f"panel not confirmed lit ({self.tv_state.value})"
            )
            _LOGGER.debug(
                "Skipping held KEY_POWER for %s: remote channel %s, state %s",
                self._host,
                "up" if self._ws_manager.remote_connected else "down",
                self.tv_state.value,
            )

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

        raise CommandError(
            "All power-off methods failed: " + "; ".join(reasons), command="power_off"
        )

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
        """Enter/leave art mode. Returns False when the toggle was refused.

        IP Control (when paired) sets art mode absolutely, so it is used on
        any lit panel. Without it the only route is a KEY_POWER toggle, whose
        guards are re-evaluated INSIDE `_command_lock` (W#8): unlocked, two
        concurrent callers both read the pre-toggle state, both pass, and the
        second KEY_POWER undoes the first.

        A refusal is deliberate — KEY_POWER at a panel that is not confirmed
        fully on would wake a dark TV rather than switch it into art — but it
        is still a no-op, and the caller has to be able to tell it apart from
        a dispatched command (C9).
        """
        if (
            self.ip_control_ready
            and self._ip_control is not None
            and self.tv_state in (TVState.ON, TVState.ART_MODE)
        ):
            try:
                async with self._command_lock:
                    await self._debounce_locked()
                    await self._ip_control.set_art_mode(enabled)
                    if enabled:
                        self._state_machine.process_event(
                            StateEvent.CMD_ENTER_ART_MODE
                        )
                    else:
                        self._revoke_art_confirmation()
                        self._state_machine.process_event(
                            StateEvent.CMD_EXIT_ART_MODE
                        )
            except IPControlUnauthorized:
                self._note_ip_control_unauthorized()
            except IPControlError as err:
                _LOGGER.warning(
                    "IP Control art mode %s failed on %s; trying KEY_POWER: %s",
                    "on" if enabled else "off",
                    self._host,
                    err,
                )
            else:
                await self.async_request_refresh()
                return True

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

    async def _async_require_art_mode(self, enabled: bool, command: str) -> None:
        """`async_set_art_mode` for callers that must not continue on a refusal.

        A refused toggle (panel not confirmed lit, no IP Control) used to be
        ignored: "Art Mode" was reported as selected, and keys / app
        launches were sent into art mode (v3.7.1).
        """
        if not await self.async_set_art_mode(enabled):
            raise CommandError(
                f"Art mode {'on' if enabled else 'off'} was refused: the "
                "panel state is not confirmed (pair IP Control for absolute "
                "art mode control)",
                command=command,
            )

    async def async_select_source(self, source: str) -> None:
        """Select an input source from the options source list.

        A source's value is one of:
        - `ART_MODE` (the "Art Mode" source): enter art mode,
        - an IP Control input (`HDMI1`..`HDMI9`, `TV`): inputSourceControl,
          leaving art mode first — needs IP Control to be paired (v3.7),
        - `NOOP`: accept the source without sending anything (v3.6),
        - a key or `+` key sequence sent over the remote WebSocket (v3.6).
        A bare IP Control input name that is not in the list is accepted
        too (`select_source: HDMI2`).
        """
        if source == ART_MODE_SOURCE:
            await self._async_require_art_mode(True, "select_source")
            self._current_source = ART_MODE_SOURCE
            return

        value = str(self._default_source_list.get(source) or "").strip()
        if not value and is_ip_control_input(source):
            value = source.strip()

        if is_ip_control_input(value):
            await self._async_ip_select_input(source, value)
            self._current_source = source
            await self.async_request_refresh()
            return

        if value.upper() == SOURCE_NOOP:
            self._current_source = source
            self.async_update_listeners()
            return

        if value.upper().startswith("KEY_"):
            if self.art_mode_status == ArtModeStatus.ON:
                await self._async_require_art_mode(False, "select_source")
                await asyncio.sleep(1)
            await self._async_send_key_sequence(value)
            self._current_source = source
            await self.async_request_refresh()
            return

        raise CommandError(f"Failed to select source: {source}", command="select_source")

    async def async_launch_app(self, app_id: str) -> None:
        """Launch an application."""
        if self.art_mode_status == ArtModeStatus.ON:
            await self._async_require_art_mode(False, "launch_app")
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

        IP Control muteControl when paired (an absolute set); the WebSocket
        KEY_MUTE is a toggle, so it is only a safe fallback when the current
        state is known and differs from the target.
        """
        if self.ip_control_ready and self._ip_control is not None:
            try:
                await self._ip_control.set_mute(mute)
            except IPControlUnauthorized:
                self._note_ip_control_unauthorized()
            except IPControlError as err:
                _LOGGER.warning(
                    "IP Control mute failed on %s; falling back to KEY_MUTE: %s",
                    self._host,
                    err,
                )
            else:
                self._is_muted = mute
                self.async_update_listeners()
                return

        if self._is_muted == mute:
            return  # Already in the requested state; a toggle would undo it
        if self._ws_manager.remote_connected:
            if await self._ws_manager.send_key("KEY_MUTE"):
                self._is_muted = mute
                return
        raise CommandError("Failed to set mute", command="set_mute")

    async def async_set_volume_level(self, level: int) -> bool:
        """Set an absolute volume level (0-100) over IP Control.

        Returns False when IP Control is not paired or the call failed; the
        media player then approximates with volume keys.
        """
        if not self.ip_control_ready or self._ip_control is None:
            return False
        try:
            await self._ip_control.set_volume(level)
        except IPControlUnauthorized:
            self._note_ip_control_unauthorized()
            return False
        except IPControlError as err:
            _LOGGER.warning(
                "IP Control volume set failed on %s: %s", self._host, err
            )
            return False
        self._volume_level = level
        self.async_update_listeners()
        return True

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
            f"ip_control_unauthorized_{self.entry.entry_id}",
            f"websocket_unauthorized_{self.entry.entry_id}",
        ):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._ip_control_auth_failed = False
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
            "ip_control": {
                "paired": self.ip_control_paired,
                "auth_failed": self._ip_control_auth_failed,
                "input_source": self._ip_input_source,
            },
            "last_local_power_state": self._last_local_power_state,
            # v3.3 power truth
            "panel_state": self.panel_state,
            "power_source_of_truth": self.power_source_of_truth,
            "pending_command": self.pending_command,
            "local_unreachable_polls": self._local_unreachable_polls,
            # The signal `async_power_on` actually gates on (C1). The
            # v3.3.1 investigation ran on `power_source_of_truth` being
            # visible here; the guard's real input needs to be too.
            "art_panel_confirmed": self.art_panel_confirmed,
            "art_confirmed_at": self._art_confirmed_at,
            "transition_started_at": self._state_machine.transition_started_at,
        }
