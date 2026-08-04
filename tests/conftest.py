"""Fixtures for Samsung Frame Art Mode tests.

Test invocation (from the repo root)::

    uv run --no-project --python 3.13 \\
        --with-requirements requirements_test.txt \\
        pytest tests/ -q

This file is the single place that inserts `custom_components/` onto
`sys.path` for the whole suite — no other test file should carry its own
`sys.path.insert` (T#6).
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

# Add the repo's custom_components/ directory to path so `import
# samsung_frame_art_v2` resolves, mirroring how Home Assistant loads it from
# <config>/custom_components/ in a real install.
sys.path.insert(0, str(Path(__file__).parent.parent / "custom_components"))

import pytest

# ---------------------------------------------------------------------------
# This repo ships no root-level `homeassistant.*` mock shim — tests run
# against the real `homeassistant` package (installed via
# `pytest-homeassistant-custom-component`, see requirements_test.txt) so
# `DataUpdateCoordinator`/`CoordinatorEntity` are always the genuine HA
# classes. The monorepo this integration was split from *did* carry such a
# shim (a repo-root conftest.py that stubbed `homeassistant.*` with
# `MagicMock`s for import-without-HA convenience); this defensive patch
# mirrors what that shim's stub was missing, so it's a no-op in this repo
# (every hasattr below is already True against the real class) but is kept
# in case a similar lightweight stub is ever reintroduced here.
# ---------------------------------------------------------------------------
def _patch_coordinator_base() -> None:
    try:
        from homeassistant.helpers.update_coordinator import (
            DataUpdateCoordinator,
        )
    except Exception:  # pragma: no cover - no HA at all
        return

    async def _async_shutdown(self) -> None:
        self._shutdown_requested = True

    def _async_update_listeners(self) -> None:
        for update_callback in list(getattr(self, "_listeners", {}).values()):
            update_callback()

    def _async_set_updated_data(self, data) -> None:
        self.data = data
        self.last_update_success = True
        self.async_update_listeners()

    async def _async_request_refresh(self) -> None:
        return None

    for name, impl in (
        ("async_shutdown", _async_shutdown),
        ("async_update_listeners", _async_update_listeners),
        ("async_set_updated_data", _async_set_updated_data),
        ("async_request_refresh", _async_request_refresh),
    ):
        if not hasattr(DataUpdateCoordinator, name):
            setattr(DataUpdateCoordinator, name, impl)
    if not hasattr(DataUpdateCoordinator, "last_update_success"):
        DataUpdateCoordinator.last_update_success = True


def _patch_coordinator_entity_base() -> None:
    """Same treatment for the `CoordinatorEntity` stub (task 5).

    The repo-level stub only assigns `self.coordinator`, so the entity
    lifecycle methods the platforms legitimately call (`async_write_ha_state`,
    `_handle_coordinator_update`) would be `AttributeError` under test. Both
    exist on the real Home Assistant class, so nothing below runs in a real
    HA environment.
    """
    try:
        from homeassistant.helpers.update_coordinator import CoordinatorEntity
    except Exception:  # pragma: no cover - no HA at all
        return

    def _async_write_ha_state(self) -> None:
        return None

    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()

    for name, impl in (
        ("async_write_ha_state", _async_write_ha_state),
        ("_handle_coordinator_update", _handle_coordinator_update),
    ):
        if not hasattr(CoordinatorEntity, name):
            setattr(CoordinatorEntity, name, impl)


_patch_coordinator_base()
_patch_coordinator_entity_base()


# Configure pytest-asyncio
def pytest_configure(config):
    """Configure pytest."""
    config.addinivalue_line(
        "markers", "asyncio: mark test as async"
    )


# ---------------------------------------------------------------------------
# Shared test-double builders (T#6): `_build_entry`/`_build_hass`/
# `_build_coordinator` used to be copy-pasted, near-verbatim, across
# test_coordinator.py, test_device_health.py, test_false_wake_regressions.py
# and test_review_fixes.py. This is the single implementation; files that
# need a different default (e.g. test_device_health.py's `mac=None`) or an
# extra flag (test_review_fixes.py's always-online SmartThings client) keep a
# thin local wrapper around these rather than re-forking the body. This is
# deduplication only — behavior is unchanged from what each file built
# before.
#
# `DEFAULT_TEST_MAC` is a fake MAC (RFC 7042 documentation range). It used to
# be a real device's MAC address before this suite was scrubbed for the
# split into this standalone repo.
# ---------------------------------------------------------------------------
DEFAULT_TEST_MAC = "aa:bb:cc:dd:ee:ff"


def build_entry(mac: str | None = DEFAULT_TEST_MAC) -> MagicMock:
    """Create a minimal config entry mock."""
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {
        "host": "192.168.1.100",
        "name": "Test Frame TV",
        "port": 8002,
        "mac": mac,
        "smartthings_device_id": "device-1",
        "smartthings_entry_id": "st-entry-1",
    }
    entry.options = {}
    return entry


def _async_run_hass_job(hassjob, *args, background: bool = False):
    """Stand-in for `HomeAssistant.async_run_hass_job` (T#7 item 5).

    HA's real `helpers.debounce.Debouncer.async_call()` — which
    `DataUpdateCoordinator.async_request_refresh()` goes through on every
    `async_power_on`/`async_power_off`/etc. call — does::

        if task := self.hass.async_run_hass_job(self._job, background=...):
            await task

    A bare `MagicMock()` hass returns a `MagicMock` from that call, which is
    truthy but not awaitable: "object MagicMock can't be used in 'await'
    expression". Two independent reviewers reproduced exactly this under a
    fresh dependency resolution (`TestPowerOnHealthGate`,
    `TestAuthFallThrough`) — it only bites once the *real* HA
    `DataUpdateCoordinator` is wired up (the repo-root
    `ha-integrations/conftest.py` mock shim, T#5, currently swaps in a
    lightweight stub whose `async_request_refresh` is a no-op inside this
    monorepo — but that shim is NOT carried into the standalone repo this
    integration is headed for, and `tests/test_environment.py` proves the
    real chain directly). Mirror the real contract instead of guessing: call
    the job's target and, if it returned a coroutine, hand back an awaitable
    Task; otherwise None (matching the real `Callback` short-circuit).
    """
    result = hassjob.target(*args)
    if asyncio.iscoroutine(result):
        return asyncio.ensure_future(result)
    return None


def _async_create_task(coro, name: str | None = None, eager_start: bool = False):
    """Stand-in for `HomeAssistant.async_create_task`/`_background_task`.

    Only reached via the Debouncer's non-immediate cooldown path; provided
    for the same reason as `_async_run_hass_job` above.
    """
    return asyncio.ensure_future(coro)


def build_hass() -> MagicMock:
    """Create a minimal Home Assistant mock."""
    hass = MagicMock()
    hass.loop = MagicMock()
    hass.bus = MagicMock()
    hass.async_add_executor_job = AsyncMock()
    hass.config_entries = MagicMock()
    hass.config_entries.async_get_entry.return_value = MagicMock(
        data={"token": {"access_token": "abc"}}
    )
    hass.async_run_hass_job = MagicMock(side_effect=_async_run_hass_job)
    hass.async_create_task = MagicMock(side_effect=_async_create_task)
    hass.async_create_background_task = MagicMock(side_effect=_async_create_task)
    return hass


def build_coordinator(mac: str | None = DEFAULT_TEST_MAC, *, online: bool = False):
    """Create a coordinator wired to a MagicMock SmartThings client.

    `online=True` reproduces test_review_fixes.py's variant, which further
    stubs `async_is_online` to return `True` (its tests are about auth
    fall-through and rely on that shortcut so they don't also have to fake a
    health check).
    """
    from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

    coordinator = SamsungFrameCoordinator(
        build_hass(), build_entry(mac=mac), st_data=object(), st_entry_id="st-entry-1"
    )
    coordinator._st_client = MagicMock()
    if online:
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
    return coordinator
