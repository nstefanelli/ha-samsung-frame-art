# Samsung Frame Art Mode v2 — Contributor Guide

This file is guidance for anyone (human or AI agent) working on this
repository's code. It intentionally contains no real hostnames, IP
addresses, MAC addresses, or device identifiers — examples below use
`192.168.1.x` and `aa:bb:cc:dd:ee:ff` placeholders.

## Architecture Overview

Since v3.7 the integration is **local-only** (SmartThings support was
removed). It talks to a Samsung Frame TV over four local channels:

| Channel | Port | Used for | Needs |
|---|---|---|---|
| REST `GET /api/v2/` | 8001 (HTTP) | **power evidence** (`PowerState`: `on` = lit, TV or art; `standby`; no answer when deep asleep), device info (MAC, model, `duid`) in the config flow | nothing |
| **IP Control** JSON-RPC (`api/ip_control.py`) | 1516 (HTTPS, self-signed, `SECLEVEL=0`) | power on/off, art mode on/off + read, input switch + read, volume/mute set + read (`getTVStates`) | paired token (`ip_control_token` in entry data) |
| WebSocket (vendored `samsungtvws`) | 8002 | Art Mode API (artwork, matte, brightness, slideshow, motion), remote keys, held-KEY_POWER power-off fallback | token file; HA on the TV's subnet |
| Wake-on-LAN | — | power-on from deep sleep | MAC, HA interface on the TV's subnet |

Combining independently-lagging, independently-flaky sources for one
boolean ("is the TV on") is still the core design problem.

### Evidence model

Power state comes from the TV's own REST `PowerState`, read once per update
(`_async_poll_local_power()`): `on` → `CONFIRMED_ON` (held as `ART_MODE` when
the panel is known to show art — an art panel also reports `on`);
`standby`, or no answer for `LOCAL_UNREACHABLE_OFF_POLLS` updates in a row
→ `CONFIRMED_OFF`. A dark read never cancels a pending power-on (the
state machine's 45 s timeout resolves a wake that never lands) and an `on`
read never cancels a pending power-off.

Art vs. input on a lit panel: with IP Control paired, each update that got
REST `on` also reads `artModeControl` (`artModeOn` → `POLL_ART_MODE`,
`artModeOff` → `POLL_ON`) and `getTVStates` (input, volume, mute). Without
it, the art WebSocket's status read decides (its `art=off` alone is
ambiguous and only counts next to a REST `on`).

`TVPowerState.STANDBY` ("off-or-art, panel unknown") survives in the state
machine and the entities, though no evidence source produces it directly
any more. The `media_player` maps both `ART_MODE` and `STANDBY` to `idle` —
the toggle on an `idle` entity only ever calls `turn_off`, never `turn_on`,
so ambiguous evidence can never cause a mistaken wake. `art_panel_confirmed`
(a positive, recent art sighting) — not the remembered `ART_MODE` — gates
"power on = leave art mode". Availability carries no policy: a silent REST
read, a pending command, or stale Art Mode data are successful updates with
descriptive attributes, not `unavailable`.

### Command precedence

- **power_on**: confirmed-lit art panel → IP Control `artModeOff` (else
  KEY_POWER on the remote channel). Otherwise IP Control `powerOn` if paired
  AND the last REST read answered (network standby; from deep sleep 1516 is
  down too), then **always** Wake-on-LAN (3 packets × default/subnet
  broadcast/directed; resent on each dark read while `POWERING_ON`). WoL
  wakes to the last input, not art.
- **power_off**: IP Control `powerOff` if paired; else held KEY_POWER until
  REST stops saying `on`, dropped without a release (v3.5.2). Never a plain
  KEY_POWER click (it toggles a Frame into art, or ON from art — W#9).
- **art mode**: IP Control `artModeControl` (absolute) on a lit panel if
  paired; else the guarded KEY_POWER toggle.
- **select_source**: options value `HDMI1`-`HDMI4`/`TV` → IP Control
  `inputSourceControl` (needs a token; leaves art first and retries every
  0.5 s for ~6 s while the TV answers "Method not found"); `NOOP`; `KEY_…`
  or `+` key sequences over the WebSocket (v3.6); `ART_MODE`.
- **volume/mute**: IP Control `directVolumeControl` / `muteControl` if
  paired; else volume keys / KEY_MUTE toggle (only when the state is known).
- IP Control **Unauthorized** (bare `{"code":-32700}` or `-32010`): the
  token is not used again until re-paired, every command falls back, and a
  Repairs issue (`ip_control_unauthorized`) points at Configure → Pair IP
  Control. A TV keeps only ONE IP Control token; pairing anything else
  revokes ours.

### Identity

`identity_root(entry.data)` (const.py) roots the config-entry unique_id,
device identifiers and entity unique_ids: the stored
`smartthings_device_id` for v3.3-v3.6 entries (read, never rewritten — v3.7
does not migrate), else `tv_uuid` (the TV's REST `duid` without `uuid:`,
MAC as fallback; entries created since v3.7), else the host (pre-v3.3
entries the v1→v2 migration left alone). Never change what an existing
entry roots on.

### Module map

```
custom_components/samsung_frame_art_v2/
├── __init__.py            # setup/unload entry points, config-entry migration
├── manifest.json          # HA integration manifest (local_polling)
├── const.py                # constants, identity_root(), TVState/ArtModeStatus
├── coordinator.py          # SamsungFrameCoordinator — DataUpdateCoordinator,
│                            #   REST power evidence, IP Control reads,
│                            #   command precedence above
├── config_flow.py          # host → REST identity → IP Control pairing step;
│                            #   reconfigure; options menu (settings / pair)
├── device_trigger.py       # automation device triggers (art_mode_on/off, ...)
├── diagnostics.py          # HA diagnostics export (TO_REDACT incl. token)
├── entity.py                # shared entity base classes
├── media_player.py / switch.py / sensor.py / binary_sensor.py
│   / button.py / number.py / select.py
│                            # platform entities, all coordinator-backed
├── services.yaml / strings.json / translations/en.json
├── core/
│   ├── state_machine.py    # TVPowerState + transition table
│   ├── errors.py           # exception hierarchy
│   └── retry.py            # retry/backoff helpers
├── api/
│   ├── ip_control.py       # IP Control JSON-RPC client (1516), typed errors
│   ├── art_mode.py         # Art Mode–specific WS command wrapper
│   └── websocket.py        # WebSocketManager — connection lifecycle,
│                            #   recv-loop monitoring, reconnect policy
└── samsungtvws/             # VENDORED + MODIFIED third-party WS client
    ├── LICENSE (LGPL-3.0), NOTICE (attribution + modification statement)
    └── async_connection.py / async_art.py / async_remote.py / async_rest.py / ...
```

### Transport invariants — do not violate these

- **Transport lifecycle never changes power.** Connection callbacks only
  manage connection-owned metadata/caches — never power state.
- **Automatic refresh never opens a WebSocket while power truth is
  missing.** A new connection requires a REST `PowerState: on` read in the
  same update, or an explicit user power-on in flight.
- **Never reintroduce a background 8001/8002 reachability probe** (e.g. a
  resurrected `_async_check_tv_on()`). These TVs can wake *from* a probe —
  the root cause of a real false-wake incident. **The one sanctioned
  exception** (v3.5) is `_async_poll_local_power()`: a single REST GET of
  `/api/v2/` per update, only while the `local_power_polling` option is on.
  A fully-off Frame answers nothing (not even ARP), so it cannot be woken
  by it. Do not widen it — no 8002, no reachability semantics beyond
  "answered / did not answer twice in a row".
- **IP Control (1516) is only polled right after REST said `on` in the same
  update** (`_async_poll_ip_control()`), never while REST is silent or in
  standby, never mid power-off. IP Control *commands* are user-initiated;
  `powerOn` is always tried on a turn-on (bounded at 2 s, concurrently with
  Wake-on-LAN — v3.7.4/v3.7.6; the 2025 Frame's REST goes silent for seconds
  after power-off while 1516 stays up, and that model ignores WoL). A turn-on
  to a TV freshly confirmed on (REST `on`, art off) sends nothing. Input
  switches are read back and re-sent under one ~6 s deadline, with
  `pending_command: select_source` meanwhile. One request in
  flight per TV (client lock), `Connection: close`, ~5 s timeouts (pairing
  75 s). Never log the token; it is in diagnostics `TO_REDACT`.
- Samsung TVs refuse the remote-control WebSocket from clients outside
  their own subnet (immediate `ms.channel.timeOut`, no Allow prompt), and
  tokenless clients while in art mode. IP Control (1516) does answer other
  VLANs. WoL needs an HA interface on the TV's subnet.
- Samsung WebSocket tokens are bound to the client `name` string
  ("HomeAssistant") — don't change it casually.
- A confirmed `OFF` (REST standby / silent) closes both WebSocket sessions
  with `notify=False` and clears Art Mode caches; no local I/O is issued on
  that path (the `OFF` branch of `_async_update_data`).
- Quiet WebSockets are kept open. Elapsed silence alone is never a
  reconnect trigger — only recv-loop exit or a failed ping marks a
  connection dead (`api/websocket.py` recv-loop monitoring).
- `KEY_HDMI1`-`KEY_HDMI4` are ignored by recent Frames; inputs go through
  IP Control or source-bar key sequences.

## Testing

Pinned invocation, from the repo root (428 tests as of v3.7.0):

```bash
uv run --no-project --python 3.13 \
    --with-requirements requirements_test.txt \
    pytest tests/ -q -p no:cacheprovider
```

`tests/conftest.py` is the single place that puts
`custom_components/` on `sys.path` — no other test file should carry its
own `sys.path.insert`. `tests/test_environment.py` shells out to a bare
interpreter (no shims) to prove behavior against the *real* HA
`DataUpdateCoordinator`/`Debouncer`, not a stub — keep that file's path
assumptions in sync if the repo layout ever changes.

`requirements_test.txt` pins `wakeonlan` to the version Home Assistant core
itself ships; `manifest.json` must say `>=` that version, because hassfest
rejects an exact pin of a package core depends on. Bump both together when
core moves.

## Working on this repo

- Config entries carry a schema `VERSION`; if you touch `config_flow.py` or
  `__init__.py`'s migration path, add coverage in `tests/test_migration_v33.py`
  and confirm on a real HA instance that `Migrated config entry ...` logs
  once per entry and entity_ids are unchanged afterward.
- Integration code changes require a full Home Assistant **core restart**
  to take effect in a running install — a config-entry reload alone does
  not reimport already-cached Python modules.
- Example device/network values used throughout the test suite are
  intentionally fake: `mac="aa:bb:cc:dd:ee:ff"` (RFC 7042 documentation
  range) and `host="192.168.1.100"` (any `192.168.1.x`), and IP Control
  tokens are made-up strings. Do not replace these with real device
  identifiers or tokens in fixtures, docs, or examples.
- See `docs/CHANGELOG.md` for the full history of design decisions,
  including the v3.3.0 evidence-model redesign and the v3.7.0 SmartThings
  removal.
