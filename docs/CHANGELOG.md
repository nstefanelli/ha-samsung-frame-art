# Changelog

All notable changes to the Samsung Frame TV Art Mode v2 integration will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [3.7.6] - 2026-12-06

Fixes from a code review of v3.7.2-v3.7.5.

### Fixed

- **turn_on could do nothing on a TV that had just gone dark or to art.** The
  v3.7.5 no-op trusted state up to a poll interval old (e.g. the physical
  remote sent the TV to standby). It now re-reads REST and the IP Control art
  state first: only a TV freshly confirmed on with art off is left alone; a
  fresh art sighting takes the art-exit path; anything else powers on.
- **Input read-back failures failed switches that had landed:** a read-back
  timeout/error is now "unknown, keep checking" until the deadline.
- **One deadline for send + verify** (was two back-to-back ~6 s windows
  holding the command lock up to 12 s+), and the power-off check runs
  before any read-back or re-send.
- **`pending_command`:** a state-machine transition (`exit_art_mode`,
  `power_on`, ...) now wins over `select_source`, and overlapping switches use
  a counter so one finishing cannot clear another's marker.
- **Wake-on-LAN no longer waits behind IP Control powerOn** (they run
  concurrently): every deep-sleep wake was up to 2 s slower.
- **IP Control retry:** a refused/unreachable connection is not retried, and
  pairing (`createAccessToken`) is never retried — a second request could
  re-prompt or mint a token that revokes the first.
- Docs: the CLAUDE.md invariant and `async_power_on` docstring described the
  pre-v3.7.4 power-on gate; the power-on failure reason and the
  `select_source` docstring (HDMI1-HDMI9) are corrected; valid input names
  have one source of truth.

## [3.7.5] - 2026-12-05

### Fixed

- **Input switches from AV scripts were ignored.** Live on an LS03B: an AV
  script's `turn_on` (IP Control powerOn + 9 WoL packets to an
  already-on TV) followed 1.6 s later by `select_source` — the TV answered
  `inputSourceControl` "OK" and stayed on the old input; the same happened
  right after leaving art mode. Two changes:
  - `turn_on` on a TV that is already on (REST `on`, not in art) is a
    no-op.
  - An IP Control input switch is verified: the input is read back every
    0.5 s and re-sent every 2 s until the TV reports it (up to 6 s; a
    switch that never lands fails the call). While it is in flight the
    media player reports `pending_command: select_source`, which AV sync
    automations already wait on, so they no longer "correct" the room to
    the transient old input.

## [3.7.4] - 2026-12-05

### Fixed

- **Turn-on right after turn-off failed on the 2025 Frame.** Its REST API
  goes silent for a few seconds after power-off while the network (and IP
  Control) stays up; a turn-on in that window skipped IP Control `powerOn`
  ("network asleep") and relied on Wake-on-LAN, which that model ignores.
  IP Control `powerOn` is now always tried first (capped at 2 s), then WoL.
- Options help text listed IP Control inputs as HDMI1-HDMI4 (now HDMI1-HDMI9).

## [3.7.3] - 2026-12-05

### Fixed

- **IP Control inputs past HDMI4.** The 2025 Frame (LS03FW) reports the
  panel's own HDMI port as `HDMI5`, next to the One Connect box's HDMI1-4.
  Source-list values `HDMI1`-`HDMI9` (and `TV`) are now IP Control inputs;
  the TV itself rejects a port it does not have.

## [3.7.2] - 2026-12-05

### Fixed

- **IP Control reads failed inside Home Assistant.** The TV closes its end
  after every reply, and HA's shared aiohttp session could hand the next
  request that already-closed socket: live on HA 2026.12, `artModeControl`
  succeeded and the `getTVStates` right after it failed with
  `ServerDisconnectedError` / `ClientOSError`, so input, volume and mute were
  never read. Those two errors (the request never reached the TV) are now
  retried once on a fresh connection; timeouts are not retried.

## [3.7.1] - 2026-12-05

Fixes from a four-reviewer code review of v3.7.0 (power/state logic, silent
failures, HA practices, test coverage). Every fix has a regression test that
fails on v3.7.0 (`tests/test_review_fixes_v371.py`, 14 tests).

### Fixed

- **A command issued during a REST read could be undone by it.** The poll
  captured the state before awaiting the read (up to ~3 s against a silent
  TV) and judged the result against that stale snapshot: a dark read
  cancelled a fresh power-on, an `on` read cancelled a fresh power-off. The
  REST and IP Control polls now read the state after the await. (Bug since
  v3.5.0.)
- **Entities went unavailable during every Wake-on-LAN wake.** With REST
  power evidence available, a pending power-on no longer authorizes a
  WebSocket handshake against a still-dark TV (it blocked the poll and then
  raised `UpdateFailed`); a failed handshake during any pending command is a
  describable state. Home Assistant drops service calls to unavailable
  entities, so a second turn-on or a cancel was lost.
- **Turn-on from a remembered (unconfirmed) art state** became an art-mode
  exit (short timeout, no WoL resends); it is now a real power-on.
- **The WebSocket pairing token was logged** by the vendored samsungtvws
  (INFO "New token …", the `token=` WS URL, `ms.channel.connect` payloads).
  All such log lines now go through `helper.redact_tokens()`.
- **Refused art-mode changes reported success:** selecting "Art Mode", and
  leaving art mode before a key sequence or an app launch, now fail the
  service call when the toggle is refused.
- **Wake-on-LAN:** every send is guarded (one unroutable target or a
  malformed MAC no longer aborts the rest, fails a poll, or fails a power-on
  IP Control already performed); sends are counted.
- **Held KEY_POWER** fallback ended on a single slow REST read; it now needs
  a real `standby` or two silent reads.
- **select_source** stops retrying the input when a power-off starts, and
  the IP Control state read is skipped mid power-off.
- **IP Control pairing is a progress step** instead of a form POST held open
  for up to 75 s (a proxy or browser could drop it after the TV had already
  issued — and revoked the previous — token). Re-pairing from options stores
  the new token the moment it arrives.
- Power on/off failures now say why (not paired, token rejected, no MAC,
  remote channel down, …).
- Deprecated HA APIs: `device_registry.async_get_device(identifiers=)`
  (removal 2027.8) → `async_get_device_by_identifier` with a fallback for
  older HA; `DeviceInfo` item assignment (removal 2027.12) → constructor.

## [3.7.0] - 2026-12-05

### Breaking

- **SmartThings support is removed.** The integration no longer depends on
  the built-in SmartThings integration (`dependencies` dropped from the
  manifest, `iot_class` is now `local_polling`), and never reads or commands
  the cloud. Power truth comes from the TV's own REST API (v3.5 local-only
  mode, now the only mode); power, art mode, inputs and volume go through
  Samsung **IP Control** (below).
- **Re-pair once for IP Control.** Existing entries keep working unpaired
  (keys, held KEY_POWER, Wake-on-LAN, last-selected source), but input
  switching to HDMI/TV, reading the current input, absolute volume and
  reliable power-off need IP Control: Configure > **Pair IP Control** with
  the TV on and out of art mode, then Allow on the TV. A TV keeps only ONE
  IP Control token — pairing it elsewhere disconnects Home Assistant (a
  Repairs issue then asks you to re-pair).
- **Options syntax.** Source values `HDMI1`-`HDMI4` and `TV` now mean an IP
  Control input switch; the default list for new entries is
  `TV=TV`, `HDMI 1=HDMI1` … `HDMI 4=HDMI4`. An entry that never saved its
  options picks up the new defaults (the old `KEY_HDMIx` values were ignored
  by recent Frames anyway). An `HDMIx` value without IP Control fails with
  an error instead of silently doing nothing. v3.6 values — single keys,
  `+` key sequences, `NOOP` — are unchanged.
- The options flow is now a menu: **Settings** (interval, source list, REST
  power read) and **Pair IP Control**.
- Adding a new TV no longer asks for a SmartThings device: enter the IP; the
  TV's REST API supplies MAC, model and its unique id.
- Removed: `media_player` / sensor attribute `smartthings_enabled` (replaced
  by `ip_control_paired`), diagnostics `smartthings_enabled` / `local_only`,
  the `smartthings_auth_failed` and `samsung_frame_no_power_evidence`
  Repairs issues, power source `smartthings`, the SmartThings state-machine
  events.

### Added — Samsung IP Control (port 1516)

Measured live on a 2022 Frame (QN65LS03BAFXZA): `POST https://<tv>:1516/`
with a JSON-RPC 2.0 body (needs `Accept: application/json`; self-signed
certificate, 1024-bit DHE → `SECLEVEL=0`), one token per TV from
`createAccessToken` + an Allow prompt, every call carrying `AccessToken`.
Reachable across VLANs, unlike the 8002 WebSocket.

- New `api/ip_control.py`: async client on Home Assistant's aiohttp
  session, one request in flight per TV, 5 s timeouts (75 s pairing), typed
  errors — Unauthorized (bare `{"code":-32700}` / `-32010`),
  MethodUnavailable (`-32601`), CommandFailed (`-32002`), Unreachable. The
  token is never logged and is redacted from diagnostics.
- Config flow: host → REST identity → **Pair IP Control** step (skippable).
- **Power on**: confirmed art panel → `artModeOff`; otherwise `powerOn`
  when the TV's network answered the last REST read, and always
  Wake-on-LAN (from deep sleep port 1516 is down too; WoL wakes to the last
  input).
- **Power off**: `powerOff` (standby in <2 s, no bounce); the held KEY_POWER
  stays as the fallback.
- **Art mode**: absolute `artModeControl` on a lit panel; KEY_POWER toggle
  as the fallback.
- **select_source** for `HDMI1`-`HDMI4`/`TV`: leaves art mode first
  (`inputSourceControl` is "Method not found" in art mode and for ~2 s
  after), retries every 0.5 s for up to 6 s, then switches. A port with
  nothing connected is reported as such. A bare input name (`HDMI2`) is
  accepted by the service too.
- **Current source** is read from the TV (`getTVStates`, one call per
  update while REST says `on`, which also gives volume and mute) and mapped
  back to the source-list name (`HDMI2` → "Matrix"); unmapped inputs show
  raw. The same update reads `artModeControl`, so art vs. input is known
  without the art WebSocket.
- **Volume / mute**: `directVolumeControl` / `muteControl`.
- A rejected token raises the `ip_control_unauthorized` Repairs issue and
  every command falls back until you re-pair (which reloads the entry).

### Identity

Unique ids and device identifiers of existing entries are **unchanged**:
`identity_root()` still reads the stored `smartthings_device_id` of
v3.3-v3.6 entries (never rewritten; no config-entry migration). New entries
root on the TV's REST `duid` (`tv_uuid`, MAC as fallback). Old
`smartthings_entry_id` keys stay in entry data, ignored.

### Transport invariants

Port 1516 is only polled right after the REST read said `on` in the same
update — never while REST is silent or in standby, never mid power-off.
CLAUDE.md is rewritten around the local transports.

Tests: SmartThings-only suites removed (`test_smartthings_status.py`,
health / classifier / entry-resolution classes); new
`tests/test_ip_control_v37.py`; 428 tests.

## [3.6.0] - 2026-12-05

### Added — input switching without SmartThings

Measured live on an LS03B: the discrete `KEY_HDMI1`-`KEY_HDMI4` keys are
accepted and ignored, the IPControl UPnP service (port 9110, same-subnet
only) publishes no actions and rejects guessed ones, and `ed.installedApp.get`
/ `ed.edenApp.get` get no answer. The source bar is the one local route.

- Source-list values may now be key **sequences**:
  `KEY_SOURCE+2000+KEY_LEFT*10+KEY_RIGHT*4+KEY_ENTER` — `+` joins keys sent
  0.5 s apart (keys 350 ms apart were dropped live), `*N` repeats, a bare
  number pauses in ms. Parsed strictly: a malformed value fails the service
  call before anything is sent. Sent under the command lock so another
  command cannot interleave.
- `NOOP` accepts a source without sending anything (an input the TV never
  leaves, e.g. an HDMI matrix feed) — so automations that always select it
  keep working without SmartThings.
- A source switch on a lit panel opens the remote session if it is down.

## [3.5.2] - 2026-12-05

Fixes from the first live run of local-only mode (LS03B, 2026-12-05).

### Fixed

- **Power off turned the TV straight back on.** The fixed 3.5 s KEY_POWER
  hold released the key just after the TV had reached standby (~4 s), and
  the TV read the release as a new press. The hold now lasts until the TV's
  own REST API stops saying `on` (polled every 0.5 s, at most 8 s), and the
  session is then dropped *without* a release — verified live: standby at
  4.0 s, network down ~25 s later, stayed dark. A hold that never lands is
  released and the power-off fails, instead of falling back to a KEY_POWER
  click (which only toggles a Frame into art mode).
- **A turn-on right after setup was dropped.** One unanswered REST read
  raised `UpdateFailed`, the entity went unavailable, and Home Assistant
  skips service calls to unavailable entities. In local-only mode a silent
  read below the off threshold now serves the last state.
- **Wake-on-LAN could miss a half-awake TV.** A single magic packet did not
  wake an LS03B whose REST API was already answering `standby`; a burst of
  three did. Each target now gets 3 packets, and while a power-on is pending
  every dark local read resends them (bounded by the 45 s transition
  timeout).

### Changed

- `WebSocketManager.hold_key()` is replaced by `press_key()` /
  `release_key()`.

## [3.5.1] - 2026-12-05

### Fixed

- Hassfest: declare `network` in `after_dependencies` (v3.5.0's Wake-on-LAN
  subnet broadcast reads Home Assistant's network adapters).
- `wakeonlan` requirement is now `>=3.3.0`: Home Assistant core ships 3.3.0
  itself, conflicted with the old `==3.1.0` pin, and hassfest rejects an
  exact pin of a package core depends on. Tests pin the 3.3.0 core ships.

## [3.5.0] - 2026-12-05

### Added — local-only mode: no SmartThings required at runtime

Setup no longer refuses to start when SmartThings is unavailable. Only a
SmartThings entry that is *mid-setup* is waited for (`ConfigEntryNotReady`);
a missing entry, a dead OAuth grant (`SETUP_ERROR`, e.g. the account-link
refresh returning 400) or a cloud stuck in `SETUP_RETRY` now load the TV in
local-only mode instead of leaving every entity `unavailable` indefinitely.
The coordinator reloads itself back onto SmartThings as soon as a loaded
account lists the TV again.

In local-only mode:

- **Power evidence** comes from the TV's own REST `PowerState` (port 8001),
  read once per update: `on` → lit (held as `ART_MODE` when the panel is
  already known to show art — a Frame in art mode also reports `on`, and the
  art channel tells the two apart once the session is up); `standby`, or no
  answer for 2 consecutive updates → `OFF`. A dark read never cancels a
  pending power-on and an `on` read never cancels a pending power-off. A
  missed answer next to a live WebSocket session is ignored.
- **Power off** sends a held KEY_POWER (3.5 s), which takes a Frame fully off
  from the TV input and from art mode alike. Only from a confirmed-lit panel.
- **Wake-on-LAN** also targets the broadcast address of each Home Assistant
  subnet that contains the TV. 255.255.255.255 leaves through the
  default-route interface, and the unicast packet needs an ARP answer that a
  fully asleep Frame does not give, so on a multi-homed host neither reached
  it (applies to SmartThings mode too).
- New option **`local_power_polling`** (default on) turns the REST read off;
  the entity then serves its last state without raising the
  `no_power_evidence` Repairs issue.

This is a deliberate exception to the v3.2.1 "no background 8001/8002
probe" invariant, and only in local-only mode: measured live on an LS03B
(2022) and an LS03FW (2025) on 2026-12-03/05, a fully-off Frame answers
nothing (not even ARP from the gateway), so a read cannot wake it, and
repeated reads of a 2025 Frame in standby never woke it. CLAUDE.md is
updated to say so.

Also measured: Samsung TVs answer the remote-control WebSocket from another
subnet with an immediate `ms.channel.timeOut` and no Allow prompt, even with
a valid token — the same client name on the TV's own subnet connected and
received its token instantly.

### Changed

- "No loaded SmartThings config entry found" is logged at DEBUG (setup logs
  one WARNING when it falls back to local-only).
- Diagnostics report `local_only` and `local_power_polling`.

## [3.4.3] - 2026-08-26

### Fixed — a standby REST read no longer cancels an in-flight power-on

`_async_confirm_powering_on()` fired `CONFIRMED_OFF` whenever the TV's REST
PowerState read "off"/"standby" — including on the refresh that runs
immediately after a power-on command. A SmartThings cloud power-on takes
~25-60 s to land, so the panel is *expected* to read dark for most of that
window; the premature `CONFIRMED_OFF` cancelled the `POWERING_ON` intent
within 150 ms (observed live 2026-08-26, twice) and made Home Assistant
report the TV `off` through the whole in-flight wake. Downstream automation
layers reacting to that wrong truth force-reverted the user's source
selection and, in one reproduced case, powered off the TV mid-wake (the
power-off was dispatched 163 ms *before* the original power-on finally
landed).

The probe now only resolves the transition in one direction: a PowerState of
`on` still confirms early via `CONFIRMED_ON` (its C#8 purpose — a TV that
refuses inbound TCP in art mode can still confirm this way). A dark reading
during a pending power-on resolves nothing; failure resolution belongs to
the state machine's 45 s transition timeout, which deliberately lands on
`UNKNOWN` because a timer is not evidence. Behavior dated to v3.3.0.

`StateEvent.CONFIRMED_OFF` and its transition rows are unchanged (the
power-off confirm path and the C#14 semantics still stand); this only
removes the one premature producer.

Regression coverage: `TestPowerOnConfirmDoesNotRefutePendingWake` (3 tests).
452 tests total.

## [3.4.2] - 2026-08-24

### Fixed — a dead art channel no longer disables KEY_POWER (C18)

**A v3.3 regression, found live 2026-08-23 on a 2025 Frame Pro
(`QN65LS03FWFXZA` / `25_RSM_FTV`).** Since the v3.3 connection-lifecycle
hardening, `_is_connected` was only published when **both** the
`samsung.remote.control` and `com.samsung.art-app` recv loops were alive, and
`send_key()` was gated on it. KEY_POWER — the key that *enters* art mode —
needs only the remote channel, so a failed art channel threw away a perfectly
working remote channel and made art mode unreachable from Home Assistant. On
the Frame Pro the art channel was observed failing its handshake (full 15 s
`connect_timeout`, repeatedly) while the TV sat on a normal input, which made
this a chicken-and-egg; the LS03B was unaffected on identical code. Whether
the Frame Pro's art channel inherently only answers while the art app is
active remains **unconfirmed** — one observation contradicts it — but the fix
does not depend on that: a failed art channel must not disable KEY_POWER
regardless of why it failed.

The change:

- `_async_connect()` now runs in two phases. The remote channel connects
  first and, once its recv loop is alive, publishes a new
  **`remote_connected`** signal and starts its monitor task. An art-channel
  failure after that point degrades to "remote usable, session not
  connected": the art client alone is closed, the working remote channel and
  its monitor are kept, and `connect()` still returns `False`.
- `send_key()` / `run_app()` gate on `remote_connected` (plus the existing
  live-transport `is_alive()` check) instead of `_is_connected`.
- `is_connected` semantics are **unchanged**: it still means "full session,
  both channels", and still gates art-data freshness, art-entity
  availability, and the poll path's local I/O authorization. A remote-only
  session never reports connected and never announces a
  connection-change(True).
- Backoff behavior is unchanged: an art-channel failure still records a
  connect failure, so full-connect retries stay paced (and remain what
  notices art-channel recovery). A backoff-blocked retry no longer tears
  down the surviving remote channel.
- The remote-channel death path clears `remote_connected` (via `_mark_dead`,
  which now also handles the degraded state), and every teardown clears it.
- Coordinator fallbacks that only need a key — the power-off KEY_POWER
  fallback, the exit-art-mode KEY_POWER fallback, and the KEY_MUTE fallback —
  now gate on `remote_connected` instead of the full session. All their
  power-safety guards (W#9's positive confirmed-fully-on check, etc.) are
  untouched.
- `get_stats()` (and therefore diagnostics) reports `remote_connected`.

Regression coverage: `TestC18RemoteChannelSurvivesArtFailure` (websocket
manager, 8 tests) and `TestC18RemoteChannelFallbacks` (coordinator). 449
tests total.

**This also corrects the label on the v3.4.1 performance measurement below.**
The 16.3-16.5 s refreshes were attributed to "a TV whose pairing is pending".
The pairing was fine — the remote channel was connecting and the TV issued
tokens normally. It was the **art channel** failing. The timings are unchanged
and still valid; only the cause was misdiagnosed.

## [3.4.1] - 2026-08-23

First release driven by measurement rather than by code reading. The
performance lane was finally sampled on live hardware (both TVs powered on
and back off under debug logging); results in the repo this was extracted
from. Headline: a refresh costs 0.04-0.18 s in standby and **0.39 s on a
powered TV with a healthy WebSocket** — but **16.3-16.5 s when the art channel
is unavailable**, because the art socket eats its full 15 s `connect_timeout`
on every attempt. (Originally written up as "pairing pending"; corrected
2026-08-23 — see the Unreleased section. The pairing was fine; the art channel
was not. The timings are unaffected.) The powered path is not slow; the doomed
handshake is the entire cost.

### Fixed

- **`artwork_count` had a second false-zero path (C17).** v3.4.0 fixed "the
  art WebSocket is down" by reporting unknown while disconnected. Measurement
  found the other half: a TV powered and **connected** but sitting on a
  regular input reported `0` against a gallery holding 41 artworks. The
  gallery is only fetched in art mode, and `_clear_art_caches()` empties it on
  every disconnect — so an empty list meant both "nothing there" and "never
  looked", and the sensor could not tell them apart. The count is now backed
  by an explicit observation flag: unknown until the gallery has actually been
  read, and `0` only when a real read came back empty.

- **A power-off could queue behind a handshake that was going to fail
  anyway.** `connect()` holds the connect lock for the whole handshake, and
  the post-power-off teardown serialises on the same lock — so a command the
  user had just pressed waited out a measured 16.4 s, all of it *after* the
  power-off itself had already succeeded at the cloud. The teardown is now
  handed to the event loop when a connect is in flight: it still runs to
  completion, just not on the command's critical path. (`asyncio.wait_for` is
  deliberately not used — it would cancel the teardown, possibly while it
  holds the lock, which is the exact hazard that lock exists to prevent.)

### Removed

- **`ART_API_TIMEOUT`.** The performance lane claimed `check_status_only`
  burns a guaranteed 4 s timeout on every poll while the TV is on an HDMI
  input, and the over-engineering lane wanted the unused constant deleted;
  v3.4.0 deferred the conflict pending measurement. Measured in exactly that
  state — powered, `art_mode_status: off`, WebSocket connected — a full
  refresh took 0.39 s. There is no 4 s burn, so the constant has no job.

### Not changed, deliberately

- **WebSocket connect backoff stays at a 60 s cap.** A longer, pairing-specific
  backoff would cut the ~31%-of-wall-clock spent retrying while an unpaired TV
  is on, but the retry is also what surfaces the on-screen pairing prompt, so
  backing off harder optimises the broken state at the cost of escaping it.
  The waste is asynchronous and bounded to the hours that TV is actually on;
  the part a person could feel was the command latency, fixed above.
- **The two `start_listening()` handshakes are still serial.** The review
  suggested gathering them; measured, that saves the 1.2 s remote leg out of
  16.4 s and carries a double-prompt risk on real hardware. Not worth it.

## [3.4.0] - 2026-08-23

Resolves the 2026-08-22 three-lane end-to-end review: all 17 correctness
findings (C1-C16 plus the v3.3.1 guard self-critique), and the second half of
the over-engineering sweep. Config entry version is unchanged at 2 and no
entity ids change, so an upgrade is transparent.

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

- **`select_artwork`, `delete_artwork` and `set_matte` reported success with
  zero TV confirmation (C3).** The vendored `select_image`, `delete` /
  `delete_list` and `change_matte` discarded the d2d reply, and
  `wait_for_response` turns a no-reply into a silent `None` after its
  internal 2s timeout — so the wrapper saw no exception and returned True.
  v3.3.0 fixed exactly this class for `set_photo_filter`; these three were
  the stragglers. A delete of an already-purged content id, or any command to
  a panel replying slower than 2s (routine in art standby), now fails
  honestly instead of evicting the thumbnail cache for artwork still on the
  TV. Both layers check, as `set_photo_filter` does.

- **`matte_type: "none"` composed to the invalid matte id `"none_neutral"`,
  so removing a matte could never work (C4).** `"none"` is a first-class
  entry in `MATTE_TYPES`, offered by the matte-type select and reported back
  by it, and the vendored contract is explicit that bare `"none"` is the
  no-matte value — but `matte_color` defaults to `"neutral"` at the service
  handler, the coordinator *and* the api, so bare `"none"` was unreachable
  through either the service or the select. Every composition site now goes
  through one `compose_matte_id()` helper.

- **The art-mode switch was unavailable after a restart into art mode (C5) —
  the exact scenario its own docstring says it exists for.** Availability
  also required `coordinator.art_mode_supported`, whose single writer is the
  WebSocket connect callback: it is False from process start until the first
  successful connect of the current runtime, and a panel showing art drops
  inbound traffic, so on the bedroom LS03B that connect can never happen. The
  switch sat `unavailable` until the TV was next fully powered on, and
  automations using it were silently skipped. The gate is gone from the
  switch and from the (already art-gated, therefore redundant) motion sensor;
  the command layer still refuses a toggle that would wake a dark panel.

- **The optimistic switch value was wiped by the very refresh `turn_on`
  schedules (C8).** `async_turn_on` awaits `async_request_refresh()`
  immediately and the default debouncer is immediate, so that refresh can
  land before the TV finishes switching (~2-5s on a Frame). During
  ENTERING_ART_MODE the reported state is the previous stable ON, so
  `art_mode_status` reads OFF and the toggle snapped back mid-transition. The
  chained hazard is the reason this matters: during the blip
  `_art_mode_toggle_needed(True)` passes again, so a second tap sends another
  KEY_POWER — which **darkens** a panel that has just entered art. The
  optimistic value now survives exactly as long as the pending command it
  represents.

- **A refused art-mode command was reported as a success (C9).**
  `async_set_art_mode` is a documented silent no-op whenever the panel is not
  confirmed fully on — correct, since KEY_POWER would wake a dark TV — but
  the switch could not tell "sent" from "refused", so a refused enable still
  wrote `is_on=True`, and the enter/exit buttons completed cleanly, recording
  success in automation traces for an action that did nothing. It now returns
  a bool, and any entity command that returns exactly `False` raises
  `HomeAssistantError`.

- **A SmartThings entry that does not own the TV could be persisted forever
  (C7).** When the stored entry was unusable and no loaded candidate listed
  the device, the fallback picked the first loaded entry — an account its own
  warning says does not contain the TV — and setup wrote that id into config
  data before any device-presence validation. The stored-entry path only ever
  checked usability, never ownership, so the correct account was never
  re-preferred even after its reauth was fixed; only delete-and-re-add
  recovered. An ownerless fallback is now used for the session but never
  written down, and a stored entry that lacks the device yields to one that
  has it.

- **Re-configuring SmartThings at runtime stranded the coordinator until a
  restart (C15).** Deleting and re-adding the SmartThings integration left us
  bound to the removed entry id; token resolution and the runtime_data
  fallback both resolve it, and `_request` deliberately returns `None` rather
  than raising `AuthenticationError`, so not even a reauth Repairs issue
  fired. The heal ran only at setup. Each poll now checks the binding and, if
  and only if another loaded account owns the device, reloads this
  integration onto it.

- **`artwork_count` reported a confident `0` whenever the art WebSocket was
  down (C10)** — an *available* MEASUREMENT sensor writing a wrong number to
  long-term statistics, which is the live symptom during the living-room
  pairing breakage. It reports unknown without a session; `0` is still
  reported when the gallery can actually be seen and is empty.

- **A lowercase `send_key` value was mangled into `KEY_KEY_*` (C11).** The
  prefix test was case-sensitive and the schema is bare `cv.string`, so
  `key_power` became `KEY_KEY_POWER`: the TV ignores the unknown key while
  the transport-level send still reports success, and the mangled key also
  skipped the KEY_POWER state-synthesis block.

- **`artwork_changed` was dropped, not deferred, when the WebSocket push
  arrived during a transition (C12).** `_fire_trigger_event` returns silently
  while transitional, but the handler advanced the trigger baseline anyway —
  so the poll-side detector then saw no delta and never fired either. The
  baseline now advances only when the trigger actually fired.

- **Most art operations swallowed transport errors (C13),** contradicting the
  invariant `_report_transport_error`'s own docstring establishes. Only three
  methods had the dedicated `(ConnectionClosed, OSError)` branch; the other
  twelve let those fall into generic logging, leaving a dead art channel
  invisible to the manager. The persistent case is a send-side `OSError` on a
  socket whose read side stays healthy, which the keepalive monitor never
  reaps.

- **`close()` cancelled pending art futures (C14)** — the exact pattern the
  fork's own displaced-waiter patch exists to avoid. A waiter parked in
  `wait_for_response` receives `CancelledError`, a `BaseException` caught by
  neither that method's `except TimeoutError` nor `ArtModeAPI`'s
  `except Exception`, so it tore out of the service handler as raw task
  cancellation instead of the clean `CommandError` every other failure path
  produces. Triggered by anything that disconnects mid-request — including an
  ordinary poll classifying the panel confirmed-OFF. Pending futures now get
  `TimeoutError`, with the retrieved-marker callback.

- **`RateLimiter` treated a freshly booted host as "just called" (C16).**
  `_last_call = 0` is indistinguishable from a real call when
  `time.monotonic()` starts near zero, and `acquire()` sleeps the window out
  rather than skipping it — so the first SmartThings status read could sleep
  up to 10s. Same bug class already root-caused for
  `_last_mac_discovery_attempt`. The sentinel is now `None`.

### Removed — over-engineering sweep, part 2

Part 1 landed 2026-08-22 (−498 lines). Part 2 finishes the list, minus two
items deliberately kept and one deliberately deferred. Net −78 lines of
production code; every deletion is dead code, and the 430-test suite pins
what survives.

- **The WebSocket activity/staleness tracker** — `is_stale`,
  `connection_age`, `seconds_since_activity`, `mark_activity`,
  `_last_activity`, `_connect_time`, the `stale_threshold` config field and
  `CONNECTION_STALE_THRESHOLD`. Nothing reads any of it: the staleness-driven
  reconnect was removed in v3.2.1, and the tracker survived only to feed four
  diagnostics keys. **Those four keys are gone from diagnostics** —
  `connection_age_seconds`, `seconds_since_activity`, `is_stale` and
  `stale_threshold`.
- `coordinator.motion_detected` (a field initialised False and never written
  or read again — the motion sensor derives from `motion_sensitivity`),
  `coordinator.source_names` (a bare alias of `source_list`, its two callers
  retargeted), and `_PollEvidence.health` (write-only; every decision uses the
  local `health` / `effective_health`).
- Dead constants: `CONNECTION_TIMEOUT`, `SMARTTHINGS_TIMEOUT`,
  `ART_API_MAX_ERRORS`, `ART_API_BACKOFF_SECONDS`,
  `CONNECTION_HEALTH_CHECK_INTERVAL`, `ST_SOURCE_CACHE_TTL`, `SOURCE_KEYS`,
  and `SMARTTHINGS_API_URL` (`api/smartthings.py` defines its own).
- The duplicated delay arithmetic in `core/retry.py` — `record_failure` and
  `retry_async` carried verbatim copies of the same exponent/cap/jitter
  maths, now one `_compute_delay()`. **Nothing pinned those numbers before**,
  so the refactor came with characterisation tests: the curve with jitter
  disabled, the cap, the jitter band and floor, and both callers sitting on
  the same curve.
- The vendored `delete()` → `delete_list()` indirection, one caller each.

**Kept on purpose.** `WebSocketManager.reconnect()` is dead in production but
has three test callers, including the deadlock and serialisation cases that
encode the 2026-07-05 session-slot-exhaustion incident — ~15 lines against
concurrency regression coverage is a bad trade. The `TVState` /
`TVPowerState` merge is also declined for now: a cross-cutting rename through
every state comparison in the coordinator, for ~15 net lines, in the same
subsystem the power-truth work is still settling.

**Deferred on purpose.** `ART_API_TIMEOUT` is unused and stays anyway. The
performance lane wants `check_status_only` wired up to it — that probe
currently burns a guaranteed 4s default timeout on every poll while the TV is
on an HDMI input — so deleting it would quietly foreclose that option, while
wiring it up now would be an unmeasured performance change. It waits for the
measurement, which then either uses it or deletes it. The reason is recorded
next to the constant.

### Fixed — while sweeping

- **`upload()`'s file-path branch called `pth.stat()` on the event loop.** The
  2026-08-04 offload patch three lines above missed it, and a stat on a hung
  network mount blocks all of Home Assistant. Latent today — every production
  caller passes bytes — but `upload(file: str)` is public API and matters once
  this repo is public.

### Changed

- Diagnostics gained `art_panel_confirmed`, `art_confirmed_at` and
  `transition_started_at`. The v3.3.1 field investigation depended on
  `power_source_of_truth` being visible in diagnostics; the signals the guard
  and the ordering gate actually run on need to be visible too.

- `FrameTVEntity._async_command` now raises `HomeAssistantError` when a
  coordinator command returns exactly `False`. Every command it routes except
  the art toggle returns `None`, which is unaffected.

- The SmartThings entry-ownership helpers moved to `core/st_entry.py` so the
  coordinator can re-run the same resolution the setup path uses (C15),
  rather than growing a second copy of the rules.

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
  entity `unavailable`. The `ST_UNREADABLE_GRACE_POLLS = 3` grace period
  governs how long a known-OFF TV keeps publishing its last confirmed state
  before the coordinator starts raising `UpdateFailed`.

  > **Corrected 2026-08-23 (C6).** This entry originally read "a known-OFF
  > entity tolerates up to 3 consecutive transient SmartThings failures
  > before it will report unavailable", which describes behaviour that
  > cannot happen. `FrameTVEntity.available` returns
  > `smartthings_enabled or last_update_success`, and `smartthings_enabled`
  > is a constructor-time constant that nothing mutates — so for any TV with
  > SmartThings configured (both production TVs) entities stay **available
  > regardless of `UpdateFailed`**, and the grace period only decides when
  > `UpdateFailed` starts being raised, never when an entity goes
  > unavailable. Keeping entities alive on cloud truth is the intended
  > design (P#2: Home Assistant silently skips service calls to unavailable
  > entities, so a TV you cannot read is also a TV you cannot recover). The
  > promise, not the behaviour, was wrong. Practical consequence worth
  > knowing: the usual `== 'unavailable'` dead-integration watchdog will not
  > fire for this integration — watch `last_update_success`, the
  > `local_data_stale` attribute, or the no-evidence Repairs issue instead.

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
