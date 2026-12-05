# Samsung Frame Art Mode v2 — Contributor Guide

This file is guidance for anyone (human or AI agent) working on this
repository's code. It intentionally contains no real hostnames, IP
addresses, MAC addresses, or device identifiers — examples below use
`192.168.1.x` and `aa:bb:cc:dd:ee:ff` placeholders.

## Architecture Overview

The integration controls a Samsung Frame TV over two independent transports:
the built-in **SmartThings** cloud integration (source of power/on-off
truth when present — since v3.5 it is optional at runtime, see local-only
mode in the README and CHANGELOG) and a locally vendored **`samsungtvws`** WebSocket client (source of
Art Mode detail: current artwork, brightness, matte, slideshow). Combining
two independently-lagging, independently-flaky sources for one boolean
("is the TV on") is the whole design problem this integration solves.

### Evidence model (D1–D3)

As of v3.3.0, power state is derived from **timestamped** SmartThings
`/status` reads (not the older `/states` endpoint, which carries no
per-attribute timestamps and made staleness undetectable) and classified
into one of four buckets — `ON`, `ART_MODE`, `OFF`, or **`AMBIGUOUS`** —
never forced into a binary. A cloud `switch=off` reading is `AMBIGUOUS` on
its own (Art Mode also reports `switch=off`), and is resolved contextually
against the previous stable state: Art Mode holds through an `AMBIGUOUS`
reading, a prior `ON` drops to `STANDBY` (not `OFF`), etc. — see
`core/state_machine.py` for the full transition table.
`TVPowerState.STANDBY` means "off-or-art, panel state genuinely unknown,"
not a timing window. The `media_player` entity maps both `ART_MODE` and
`STANDBY` to `idle` (with `art_mode_active` / `panel_state: unknown`
attributes respectively) — this is deliberate, because the toggle on an
`idle` entity only ever calls `turn_off`, never `turn_on`, so ambiguous
evidence can never cause a mistaken wake. Availability carries no policy:
`UpdateFailed` fires only when literally no evidence source produced
anything; refusal-to-probe, a pending command, or stale Art Mode data are
all successful updates with descriptive attributes, not `unavailable`.

### Module map

```
custom_components/samsung_frame_art_v2/
├── __init__.py            # setup/unload entry points, config-entry migration
├── manifest.json          # HA integration manifest (domain, deps, version)
├── const.py                # domain constants, TVState/ArtModeStatus enums
├── coordinator.py          # SamsungFrameCoordinator — DataUpdateCoordinator,
│                            #   owns the power-truth merge of both transports
├── config_flow.py          # setup wizard + OptionsFlow
├── device_trigger.py       # automation device triggers (art_mode_on/off, ...)
├── diagnostics.py          # HA diagnostics export (TO_REDACT applied)
├── entity.py                # shared entity base classes
├── media_player.py / switch.py / sensor.py / binary_sensor.py
│   / button.py / number.py / select.py
│                            # platform entities, all coordinator-backed
├── services.yaml / strings.json / translations/en.json
│                            # service schemas + UI strings
├── core/
│   ├── state_machine.py    # TVPowerState + evidence classification/merge
│   ├── errors.py           # exception hierarchy
│   └── retry.py            # retry/backoff helpers
├── api/
│   ├── smartthings.py      # SmartThings /status client, health checks
│   ├── art_mode.py         # Art Mode–specific WS command wrapper
│   └── websocket.py        # WebSocketManager — connection lifecycle,
│                            #   recv-loop monitoring, reconnect policy
└── samsungtvws/             # VENDORED + MODIFIED third-party WS client
    ├── LICENSE (LGPL-3.0), NOTICE (attribution + modification statement)
    ├── async_connection.py / async_art.py / async_remote.py / async_rest.py
    ├── command.py / connection.py / event.py / exceptions.py / helper.py
    └── encrypted/            # encrypted-protocol variant (mostly unused here)
```

### Transport invariants — do not violate these

These rules govern connection lifecycle, independent of power evidence:

- **Transport lifecycle never changes power.** Connection callbacks only
  manage connection-owned metadata/caches — never power state.
- **Automatic refresh never opens TCP/WS while power truth is missing.** A
  new connection requires direct SmartThings ON/Art evidence with exact
  ONLINE health, a local-only REST `PowerState: on` read (below), or an
  explicit user power-on action.
- **Never reintroduce a background 8001/8002 reachability probe** (e.g. a
  resurrected `_async_check_tv_on()`). These TVs can wake *from* a probe —
  this was the root cause of a real false-wake incident. Any code that
  opens a socket to the TV's control ports outside of a user-initiated
  action is a regression. **The one sanctioned exception** (v3.5) is
  `_async_poll_local_power()`: a single REST GET of `/api/v2/` per update,
  only in local-only mode (no SmartThings), and only while the
  `local_power_polling` option is on. It exists because without SmartThings
  there is no other power evidence; a fully-off Frame answers nothing, so it
  cannot be woken by it. Do not widen it — no WebSocket, no 8002, no
  reachability semantics beyond "answered / did not answer twice in a row".
- Samsung TVs refuse the remote-control WebSocket from clients outside
  their own subnet (immediate `ms.channel.timeOut`, no Allow prompt), so an
  HA host routed to the TV can never pair. Local mode needs HA to have an
  interface on the TV's subnet.
- Samsung WebSocket tokens are bound to the client `name` string; a client
  reconnecting under a different name gets an immediate `ms.channel.timeOut`
  even with a valid token file on disk — don't change the client name
  casually.
- A fresh, confirmed SmartThings `OFF` closes both TV sessions with
  `notify=False` and clears Art Mode caches; no local I/O is issued on that
  path (see `coordinator.py`, the `OFF` branch of the update path).
- Quiet WebSockets are kept open. Elapsed silence alone is never a
  reconnect trigger — only recv-loop exit or a failed ping marks a
  connection dead (`api/websocket.py` recv-loop monitoring).

## Testing

Pinned invocation, from the repo root (367 tests as of v3.3.0):

```bash
uv run --no-project --python 3.13 \
    --with-requirements requirements_test.txt \
    pytest tests/ -q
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
  range) and `host="192.168.1.100"`. Do not replace these with real device
  identifiers in fixtures, docs, or examples.
- See `docs/CHANGELOG.md` for the full history of design decisions,
  including the v3.3.0 evidence-model redesign referenced above.
