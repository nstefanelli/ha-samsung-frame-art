# Changelog

All notable changes to the Samsung Frame TV Art Mode v2 integration will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed

- **`power_source_of_truth` was stamped `smartthings` for evidence the state
  machine ignored or merely held on (C1).** The property's contract is
  "which source last established the reported power state", but any accepted
  poll relabelled it, including two that decide nothing: an ambiguous
  `switch=off` held against a remembered `ART_MODE`
  (`(ART_MODE, ST_SWITCH_OFF_AMBIGUOUS) -> ART_MODE` — a document equally
  consistent with a lit art panel and a dark one), and a `switch=on` seen
  while the machine sits in `ART_MODE`, for which the transition table has no
  row at all. The latter is not even a power-class edge (powered -> powered),
  so it bypassed every freshness gate. Provenance is now stamped only when
  the dispatch actually changed the state, or when non-ambiguous evidence
  matches the state being reported.

- **`turn_on` no longer gates the exit-art-mode branch on a bookkeeping
  label.** The v3.3.1 guard asked "is the power truth something other than
  `cached`?", using a field written by nine sites across four unrelated
  concerns as a proxy for "is this panel a confirmed lit art panel?". One
  ignored `switch=on` poll flipped that label and re-armed exactly the defect
  v3.3.1 shipped to fix. The guard now asks the panel question directly, via
  a new `art_panel_confirmed` property backed by a positive-sighting
  timestamp: entering art over the WebSocket, an art-API read, or a fresh
  `tvChannelName=art` document set it, and any later observation that does
  not see a lit art panel revokes it. An unconfirmed panel falls through to
  the real power-on, which reaches a genuinely lit art panel just as well —
  the failure mode is now a slightly blunter command, not a command aimed at
  a dark TV.

- **Pre-command SmartThings documents could resolve a transition they
  predate (C2).** `_accepts_power_edge()` returned True unconditionally when
  evidence did not change the powered/unpowered class — but the confirm and
  escape rows `(POWERING_ON, ST_SWITCH_OFF) -> OFF` and
  `(POWERING_OFF, ST_SWITCH_ON) -> ON` are exactly non-edge dispatches:
  during `POWERING_ON` the reported state is still the previous stable `OFF`,
  so an OFF-classified document is "OFF vs OFF" and sailed through with no
  freshness or ordering check at all. The immediate post-command refresh
  lands ~1-2s after the cloud command, inside SmartThings' shadow-propagation
  lag, and can be served the identical pre-command document — snapping
  `POWERING_ON` straight back to `OFF` before the authoritative REST check
  ever ran. The state machine now records the wall-clock instant a transition
  begins, and while transitional **all** evidence must carry an `observed_at`
  newer than that instant.

### Changed

- Diagnostics gained `art_panel_confirmed`, `art_confirmed_at` and
  `transition_started_at`. The v3.3.1 field investigation depended on
  `power_source_of_truth` being visible in diagnostics; the signals the guard
  and the ordering gate actually run on need to be visible too.

- `test_power_on_from_cached_art_sends_real_power_on` and
  `test_power_on_from_confirmed_art_still_exits_art_mode` are replaced. Both
  hand-set `_power_truth_source` and so pinned the v3.3.1 proxy rather than
  the property it stood for — neither could fail on C1's arming path. Their
  replacements reach the same states by running real poll sequences.

## [3.3.1] - 2026-08-22

### Fixed

- **`turn_on` aimed an exit-art-mode command at a dark panel.**
  `async_power_on()` branched to exit-art-mode on `art_mode_status == ON`
  alone. On the bedroom LS03B a `switch=off` cannot separate art from dark
  (that model reports no `powerConsumption`, and its `tvChannelName` has been
  blank since 2025-12-29), so after a power-off from art the state machine
  stays in `ART_MODE` with the power truth marked `cached` — a remembered
  state, not an observed one. `turn_on` then dispatched
  `set_input_source` at a physically dark TV instead of powering it on.
  Observed live on 2026-08-22 at 16:22 (`power_source_of_truth: cached`,
  `local_data_stale: true`). The exit-art-mode branch now additionally
  requires the power truth to be something other than `cached`, i.e. an
  actually-confirmed lit art panel; a remembered `ART_MODE` takes the real
  power-on path.

### Notes

- The sticky `ART_MODE` state itself is **not** fixed here and is not
  fixable from this panel's telemetry. A hypothesis that the dropped
  `go_to_standby` art-WS event was the cause was tested across four
  transitions on 2026-08-22 and **rejected**: `on -> art` never emits it
  (so it is unambiguous), but `art -> dark` emitted it only once in two
  attempts — it arrives only when a socket happens to be open at the instant
  the panel drops, and the power-off path disconnects first. Handling it
  would be opportunistic, not a fix.

## [3.3.0] - 2026-08-04

Ground-up redesign of power-state evidence and availability, triggered by a
2026-08-03/04 bedroom incident: the TV was lit in Art Mode, SmartThings
reported `switch=off` (art mode always does), the stale `tvChannelName` hint
never fired (blank since 2025-12-29), so the entity showed `off`. The
dashboard toggle on an `off` entity called `turn_on`, which timed out and
left the entity `unavailable` for 90 minutes — while `turn_off` (which does
work from Art Mode over SmartThings) was never invoked because the UI never
offered it. A six-agent E2E review (`docs/plans/data/2026-08-04-samsung-frame-e2e/`)
converged on five headline root causes, all fixed in this release:

1. **`/devices/{id}/states` carries no timestamps** — the v3.2.1 freshness
   gate was permanently closed, so external power-ons were invisible (the
   Living Room TV never showed `on` in 7 days of recorder history). Moved to
   `/status`, which does carry per-attribute timestamps.
2. **`ST_ART_MODE` had zero producers** — Art Mode was only reachable via a
   WebSocket that cannot connect while the TV is in Art Mode (its inbound
   ports are dead in that state), so the tri-state model collapsed to binary
   and ambiguous cloud `switch=off` was published as confident OFF.
3. **Policy expressed as `UpdateFailed`** — refusal-to-probe and
   command-pending windows surfaced as `unavailable`, and unavailable
   entities are silently skipped by HA service calls, leaving no recovery
   path from the UI.
4. **OFF poll interval (60s) exceeded the POWERING_ON timeout (45s)**, and
   power-on never requested a refresh, so every power-on from OFF timed out
   before the first status check could land.
5. **Per-request `OAuth2Session` construction raced the built-in
   SmartThings integration** on refresh-token rotation — the likely cause of
   the recurring SmartThings re-add that produces a stale `smartthings_entry_id`.

### Changed — evidence and state semantics (D1-D3)

- **Tri-state evidence classification.** Fresh `/status` data now yields one
  of `ON` / `ART_MODE` / `OFF` / **AMBIGUOUS**, instead of collapsing
  ambiguous cloud `switch=off` into a confident OFF:
  - `switch=on` → `ON`.
  - `switch=off` + fresh `tvChannelName=='art'` → `ART_MODE` (new event
    producer `ST_ART_MODE`, previously dead code).
  - `switch=off` + fresh `powerConsumptionReport.power < 2W` → confirmed
    `OFF` (Living Room only in practice — the capability is disabled on the
    bedroom LS03B).
  - `switch=off` otherwise → **AMBIGUOUS**, resolved contextually against
    the *previous* stable state (e.g. `ART_MODE` + ambiguous holds at
    `ART_MODE`; `ON` + ambiguous drops to `STANDBY`; `POWERING_OFF` +
    ambiguous resolves to `OFF` only if the prior stable state was
    `ART_MODE`, else `STANDBY`) rather than guessing a single global answer.
- **`STANDBY` is repurposed** to mean "off-or-art, panel state unknown"
  rather than a transient timing window.
- **`media_player` state mapping**: `ON`→`on`; `ART_MODE`→`idle` with
  `art_mode_active: true`; `STANDBY`→`idle` with `panel_state: "unknown"`
  (deliberately safe — the dashboard toggle on `idle` always fires
  `turn_off`, which is a no-op when the panel is already dark and correct
  when it's lit; it can never fire an unwanted `turn_on`); `OFF`→`off`;
  no truth available → last known state is kept with `_attr_assumed_state
  = True`. New attributes: `art_mode_active`, `panel_state`
  (`on`/`art`/`dark`/`unknown`), `power_source_of_truth`
  (`smartthings`/`websocket`/`cached`).
- **Availability is no longer overloaded with policy.** `UpdateFailed` is
  raised only when *no* evidence source worked at all (cloud unreachable,
  no runtime data, no WebSocket). Refusal-to-probe, in-flight commands, and
  unavailable art data are now successful updates carrying
  `local_data_stale` / `pending_command` attributes instead of flipping the
  entity `unavailable`. A known-OFF entity tolerates up to 3 consecutive
  transient SmartThings failures before it will report unavailable.

### Changed — identity, transport, and connections

- **Identity re-rooted on the SmartThings device ID.** Config entry
  unique_id, device identifiers, and every entity unique_id now key off
  `smartthings_device_id` instead of host/IP. `async_migrate_entry` (v1→v2)
  rewrites the entity registry in place — `entity_id`s and history are
  preserved, only the underlying unique_ids move. Existing token files stay
  host-keyed (rekeying would force TV re-pairing); new entries derive theirs
  from the device id.
- **Every KEY_POWER path is now guarded positively.** Both the power-off
  fallback and the art-mode *enable* path require a WS-confirmed fully-on
  panel (`art_mode_status == OFF`) before sending KEY_POWER. The old
  negative guards (`art_mode_status != ON` / `tv_state != OFF`) let the
  ambiguous off-or-art `STANDBY` through, and on a dark panel KEY_POWER
  turns the TV fully on — the 3am wake. Refusals are logged and are a
  no-op, not an error.
- **Removed `WebSocketManager.reconnect_if_stale()`** — a wake-capable
  public API with no production callers and no gate. Use `connect()` /
  `reconnect()` explicitly.
- **Moved from `/states` to `/status`** for all SmartThings reads, restoring
  per-attribute timestamps and unblocking the freshness gate.
- **OAuth session is now shared**, not built per-request, removing the race
  with the built-in SmartThings integration's own token refresh.
- **Connection lifecycle hardening**: cancelled handshakes and failed opens
  now always close the underlying socket (no leaked TV session slots);
  `ArtModeAPI` resolves the live client through the manager instead of
  binding to one client forever; ambiguous-art autoreopen and future-command
  displacement got explicit, tested semantics.
- **Entity services now resolve `area_id`/`device_id`/`label_id` targets**,
  not just explicit `entity_id`/`entry_id`.
- **All platform entities use `has_entity_name` + translation keys** so
  display names compose from the device name instead of being hardcoded per
  entity.

### Tests

- Suite grew from 88 to **367** tests across the redesign (state machine,
  connection layer, SmartThings auth, power-truth integration, migration,
  entities). Two invocations are both green — see `CLAUDE.md` for the
  pinned-vs-legacy distinction and the mandatory post-deploy migration-log
  check.
- Added `requirements_test.txt` (pinned dependency versions, including
  `wakeonlan==3.1.0` matched to the manifest runtime pin) so the suite no
  longer depends on whatever `uv` happens to resolve that day.

### Known limitations (carried forward, not fixed in this release)

- **Sticky Art Mode attributes after an external power-off on TVs without
  `powerConsumptionReport`** (bedroom LS03B): if the panel is switched off
  by a source other than this integration, the entity can continue to
  report `ART_MODE`-flavored attributes because there is no power-draw
  signal to disambiguate "dark" from "art" once `switch=off` goes
  ambiguous. The `media_player` state shown is `idle` either way, and the
  toggle only ever fires `turn_off` from `idle` — so this is a cosmetic
  attribute staleness, not a safety issue. Living Room (Frame Pro) is
  unaffected; it has `powerConsumptionReport`.
- **Transitional poll cadence has a 10s SmartThings floor.**
  `TRANSITIONAL_UPDATE_INTERVAL=5` (seconds) is aspirational — a
  force-bypass keeps the *status read itself* landing at roughly 5s during
  `POWERING_ON`/`POWERING_OFF`, but `ST_MIN_STATUS_INTERVAL` governs
  steady-state cadence once a transition resolves, so sustained polling
  during a transition cannot beat SmartThings' own ~10s floor.

### Watch item

- `set_photo_filter` now correctly reports failure when a Frame never sends
  its d2d reply. Previously this false-succeeded silently; a caller
  depending on the old (wrong) success return should re-check error
  handling.

## [3.2.1] - 2026-07-26

### Fixed
- **CRITICAL: Bedroom TV false wakes** - WebSocket connect/disconnect events no longer change TV power state. Transport reachability is never treated as panel-power evidence.
- **Command intent published as power truth** - `POWERING_ON/OFF` and Art Mode transitions now retain the previous confirmed visible state until SmartThings or the Art API confirms the result.
- **Power-off timeout resurrecting ON** - State-machine timeouts now use their declared transition targets; power timeouts become `UNKNOWN` rather than restoring an unverified state.
- **Wake-capable background probes** - Removed automatic TCP probes of ports 8001/8002. A new WebSocket is opened only after fresh SmartThings ON/Art evidence or an explicit user power-on.
- **Stale SmartThings fallback driving power** - Only a direct status read with exact `ONLINE` health can change power. Untimestamped runtime data remains auxiliary metadata only, and power edges force a fresh health check.
- **Ambiguous and duplicate Art events** - Stable `art_mode=off` no longer implies ON, queued post-disconnect events are ignored, and duplicate events no longer re-fire triggers.

### Changed
- Confirmed SmartThings OFF orderly closes both TV WebSockets and performs no local I/O.
- Quiet healthy WebSockets are no longer reconnected solely because their activity timer elapsed.
- The coordinator now passes its config entry explicitly, ahead of Home Assistant 2026.8's requirement.

### Tests
- Added a replay/stress regression suite for transport oscillation, command timeouts, stale/offline cloud data, zero-probe OFF behavior, Art event races, timestamp freshness, and quiet WebSocket efficiency. Full suite: 88 passing.

## [3.2.0] - 2026-07-18

### Changed
- **Art Mode treated as a source, not power-off** - `media_player.turn_off` now means true power-off only. Art Mode remains selectable through source/input controls and dedicated Art Mode entities.

### Fixed
- **CRITICAL: SmartThings art mode precedence regression** - `tvChannelName='art'` now correctly takes precedence over SmartThings `inputSource` and `switch`, preventing Frame TVs in Art Mode from being misclassified as OFF.
- **Silent command failures** - User-facing source, art, slideshow, motion sensitivity, and launch actions now surface failures instead of quietly logging and returning.
- **Device trigger discovery** - Trigger enumeration now correctly recognizes Home Assistant device identifiers for this integration.
- **Multi-TV service targeting consistency** - All services now consistently accept `entity_id` and `entry_id` targeting.

## [3.1.0] - 2026-03-08

### Fixed
- **CRITICAL: Art API polling when TV on regular input** - Art API `fetch_all()` was called when TV state was ON (e.g., HDMI/PC input), where art API calls legitimately timeout. This caused 14+ consecutive errors and permanent backoff, preventing art data from loading when switching to art mode. Now only calls lightweight `check_status_only()` when TV is ON, and full `fetch_all()` only when confirmed in art mode.
- **CRITICAL: Silent WebSocket death (30min blind spot)** - When the WebSocket listening loop exited (TV dropped connection), `_is_connected` stayed `True` for up to 30 minutes until the staleness check triggered. Now monitors the internal recv loop tasks and marks connection dead immediately when they exit.
- **Redundant sync SamsungTVWS instance in constructor** - `SamsungTVAsyncArt.__init__` created a full synchronous `SamsungTVWS` instance just to validate the token file, but the async base class already handles token reading via `_get_token_async()`. Removed the wasteful `get_token()` call.
- **Fragile entity-to-coordinator matching** - `_get_coordinator()` matched entity_id by checking if it ended with `host.replace(".", "_")`, which could match wrong entities if one TV's IP was a suffix of another's. Now uses HA entity registry for reliable config entry lookup.
- **Thumbnail cache never shrinks** - Stale entries persisted until max size was hit. Now evicts expired entries (>1 hour TTL) on every access.

### Added
- **Motion sensitivity populated from polling** - `motion_sensitivity` is now fetched during `fetch_all()` via `get_artmode_settings('motion_sensitivity')`, so it persists across HA restarts when TV is in art mode. Previously only set when manually calling `async_set_motion_sensitivity()`.
- **Parallel art API fetches** - After the initial `get_artmode()` status check succeeds, the remaining 5 data fetches (artwork list, current artwork, slideshow, brightness, motion sensitivity) now run concurrently via `asyncio.gather()`, reducing worst-case fetch time from ~20s to ~4s.
- **Art API backoff reset on art mode entry** - When a WebSocket event signals art mode is now ON, the art API backoff is reset so the next poll immediately does a full data fetch instead of waiting for backoff expiry.

### Changed
- **Smart polling by TV state** - `fetch_all()` only called when `tv_state == ART_MODE`. When TV is ON (regular input), only `check_status_only()` runs. Expected art API failures on regular input no longer trigger backoff.
- **Early exit in fetch_all()** - If the initial `get_artmode()` call fails, remaining data fetches are skipped entirely instead of timing out on each one sequentially.

---

## [3.0.1] - 2026-02-22

### Added
- **Reconfigure flow** - Network settings (host, name, mac, port) can now be changed via Settings → Integrations → ⋮ → Reconfigure without deleting/re-adding the integration. SmartThings linkage is preserved automatically.
- **`async_set_volume_level()` on coordinator** - Public method wrapping SmartThings `set_volume()` for clean encapsulation

### Fixed
- **CRITICAL: Volume control crash** - `media_player.py` called non-existent `coordinator._async_execute_st_command()` for SmartThings volume; replaced with new `coordinator.async_set_volume_level()` method
- **CRITICAL: Diagnostics crash** - `diagnostics.py` referenced non-existent private attributes (`_last_successful_update`, `_connection_failures`, `_art_api_consecutive_errors`, `_art_api_skip_until`); replaced with public properties
- **Motion sensitivity state-on-error** - `async_set_motion_sensitivity()` was setting state even when the API call failed; state is now only set on success
- **Narrowed exception handling** - Replaced broad `except Exception` in all 12 service handlers with specific types including `FrameTVError`, `ConnectionFailure`, `ResponseError`, `HttpApiError`; moved `_get_coordinator()` outside try/except so `ServiceValidationError` propagates naturally
- **Motion sensitivity exception type** - Narrowed from `Exception` to `(OSError, ConnectionError, asyncio.TimeoutError)`

---

## [3.0.0] - 2026-01-13

### Added
- **Modular Architecture** - Complete rewrite with clean separation of concerns:
  - `core/state_machine.py` - Event-driven TV state management with transitional states
  - `core/retry.py` - Exponential backoff with jitter (Google/AWS pattern)
  - `core/errors.py` - Custom exception hierarchy for better error handling
  - `api/smartthings.py` - SmartThings client with automatic retries and rate limiting
  - `api/websocket.py` - WebSocket connection manager with health monitoring
  - `api/art_mode.py` - Art Mode API wrapper with backoff and partial success handling
- **TVStateMachine** - Event-driven state management that eliminates timing-based hacks:
  - Transitional states: `POWERING_ON`, `POWERING_OFF`, `ENTERING_ART_MODE`, `EXITING_ART_MODE`
  - WebSocket events ignored during transitional states (no more 30-second protection windows)
  - Automatic timeout handling for stuck transitions
- **ExponentialBackoff** - Industry-standard retry behavior:
  - Initial delay: 1 second, multiplier: 2x, max delay: 60 seconds
  - Jitter: ±25% randomization to prevent thundering herd
  - Separate backoff instances for SmartThings, WebSocket, and Art API
- **SmartThings Retry Logic** - Commands now retry on transient failures:
  - 2 retries with exponential backoff
  - Rate limiting (10s minimum between status calls)
  - Proper 401/429 error handling
- **Diagnostic Data** - New `get_diagnostics()` method exposes internal state:
  - State machine state and history
  - WebSocket connection stats
  - Art API backoff status
  - SmartThings client stats

### Changed
- **Coordinator Reduced by 46%** - From 1736 lines to 935 lines through delegation
- **Power-off Event Handling** - State machine replaces time-based protection window:
  - `CMD_POWER_OFF` event immediately transitions to `POWERING_OFF` state
  - WebSocket `WS_ART_MODE_ON/OFF` events ignored in `POWERING_OFF` state
  - No more false "TV turned on" triggers during shutdown
- **KEY_POWER Fallback** - Now checks `ws_manager.is_connected` first:
  - Skips fallback if WebSocket not connected (TV unreachable)
  - Clearer logging when all power-off methods fail
- **Connection Health** - WebSocket manager handles stale connection detection:
  - 30-minute stale threshold for Frame TVs in art mode
  - Automatic reconnection with backoff
  - Activity tracking via `mark_activity()`

### Fixed
- **Fixed 60-second backoff replaced** - Art API now uses exponential backoff (1s → 2s → 4s → ... → 60s max)
- **SmartThings commands now retry** - No more single-attempt failures
- **"No response from TV" counted in backoff** - Timeouts properly tracked
- **KEY_POWER not attempted when unreachable** - Checks WebSocket connection first
- **WebSocket event confusion eliminated** - State machine ignores events during transitions

### Technical Details
- New module structure: `core/`, `api/` directories
- `const.py` updated with backoff configuration constants
- Coordinator uses composition over inheritance for API access
- All API wrappers include `get_stats()` for diagnostics

### Migration Notes
- No configuration changes required
- Internal API changes may affect custom automations using coordinator directly
- Debug logs now include more detailed backoff and retry information

## [2.2.0] - 2026-01-13

### Fixed
- **CRITICAL: Power-off fallback chain blocked** - SmartThings API failure now properly falls through to KEY_POWER fallback instead of returning early with no action
- **CRITICAL: tvChannelName case sensitivity** - Art mode detection now uses case-insensitive comparison (`'art'`, `'Art'`, `'ART'` all work)
- **CRITICAL: WebSocket art_mode=off state assumption** - No longer assumes TV is ON when WebSocket reports art mode off; could be on HDMI or powered off
- **HIGH: Connection stale threshold too aggressive** - Increased from 5 minutes to 30 minutes to avoid unnecessary reconnects during idle art mode
- **HIGH: Pending requests memory leak** - WebSocket pending requests now properly cancelled and cleared on connection close
- **HIGH: Silent exception handlers** - Added logging to all Art API error handlers for debugging
- **MEDIUM: Incomplete input type detection** - Added SCART, COMPOSITE, ANTENNA, CABLE, DTV, OPTICAL, COAX, TUNER, DIGITAL input types
- **MEDIUM: Service handlers missing error handling** - All service handlers now raise ServiceValidationError on failure

### Changed
- **Power-off sets state immediately** - State set to OFF before attempting SmartThings command to prevent race conditions
- **Art API backoff visibility** - Now logs when entering/exiting backoff mode and remaining time
- **Error count logging** - Art API error count now logged with progress (e.g., "2/3")

### Technical Details
- `async_power_off()` rewritten with proper fallback chain
- `close()` in async_art.py now cancels pending futures and clears callbacks
- `_async_update_art_data()` now collects and logs all errors in each cycle
- External input detection expanded to cover European (SCART) and broadcast inputs
- Service handlers wrapped in try/except with ServiceValidationError propagation

## [2.1.0] - 2026-01-11

### Fixed
- **Art Mode Power State Detection** - Fixed incorrect "off" state when TV is in Art Mode
  - SmartThings reports `switch='off'` when Frame TV is in Art Mode, but `tvChannelName='art'` indicates it's actually displaying art
  - Integration now parses `tvChannelName` field from SmartThings API response
  - When `tvChannelName='art'`, TV correctly reports as `idle` (Art Mode) instead of `off`
  - Prevents AV automations from incorrectly thinking TV is off and trying to power it on

### Changed
- **Power State Priority** - Art Mode detection via `tvChannelName` now takes precedence over `switch` state
  - `tvChannelName='art'` → TV is in Art Mode (`TVState.ART_MODE`, media_player state `idle`)
  - `switch='off'` (without art mode) → TV is actually off (`TVState.OFF`)
  - `switch='on'` → TV is on, not in art mode (`TVState.ON`)

### Technical Details
- `_parse_st_api_response()` now extracts `tvChannelName` from SmartThings response
- `_async_check_tv_on()` returns `True` when `tvChannelName='art'` (TV is reachable in Art Mode)
- `_async_update_smartthings_data()` checks `tvChannelName` before `switch` for accurate state

## [2.0.0] - 2025-12-28

### Added
- **Built-in SmartThings Integration Dependency** - v2 uses the official Home Assistant SmartThings integration for OAuth handling, eliminating the need for custom OAuth setup or 24-hour expiring PAT tokens
- **Direct SmartThings API Calls** - Makes direct HTTP requests to SmartThings API endpoints for reliable device status and command execution (similar to ha-samsungtv-smart approach)
- **Proper Source Name Display** - Uses `supportedInputSourcesMap` from SmartThings API to display custom source names (e.g., "Apple TV" instead of "HDMI3")
- **Automatic Token Management** - Access token is retrieved from the built-in SmartThings integration's config entry, with automatic refresh handled by HA

### Changed
- **Simplified Setup** - No longer requires SmartThings Developer account, OAuth credentials, or Application Credentials setup
- **New Config Flow** - Setup now involves selecting your SmartThings integration and picking your Frame TV from the device list
- **Token File Path** - WebSocket authentication tokens now stored as `.samsung_frame_v2_{ip}_token` (separate from v1)
- **Domain Changed** - Integration domain is now `samsung_frame_art_v2` to allow side-by-side installation with v1

### Removed
- **Custom OAuth Implementation** - No more `application_credentials.py` or custom auth flows
- **SmartThings API Token Configuration** - No PAT token or OAuth client ID/secret needed
- **OAuth-related Config Options** - Removed OAuth reauth, credential setup, and token management UI

### Fixed
- **SmartThings API Response Parsing** - Correctly parses flat response structure from `/devices/{id}/states` endpoint
- **JSON String Values** - Properly decodes `supportedInputSourcesMap` which is returned as a JSON string
- **Volume Parsing** - Handles volume values returned as strings (e.g., "7") instead of integers

### Migration Notes
- v2 is a separate integration (`samsung_frame_art_v2`) - v1 installations are not affected
- v1 archived to `samsung_frame_art_v1_archived` folder
- TVs need to be re-authorized (one-time "Allow" prompt on TV screen) due to new token file path
- Requires the built-in SmartThings integration to be configured first

### Technical Details
- Uses `aiohttp` via Home Assistant's `async_get_clientsession()` for API requests
- API endpoints: `GET /devices/{id}/states` for status, `POST /devices/{id}/commands` for control
- Falls back to pysmartthings client methods if direct API fails
- Extensive debug logging for troubleshooting token and API issues
