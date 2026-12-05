"""Guards against silent test-environment degradation (v3.3 task 7, T#5).

This integration was split out of a monorepo whose root `conftest.py` (one
level above the integration package) stubbed a handful of `homeassistant.*`
symbols with `MagicMock`s so the integration was importable without a full
Home Assistant install. That shim is NOT part of this repo — tests here
always run against the real `homeassistant` package (installed via
`pytest-homeassistant-custom-component`, see `requirements_test.txt`) — but
two failure modes it used to hide are worth guarding against permanently:

1. A *module* that should be real quietly loses an import-order race and
   becomes a bare `unittest.mock.MagicMock` — `HomeAssistantError` in
   particular, which then can't even be raised (T#5's "manual import ->
   HomeAssistantError becomes a Mock" reproduction).
2. Code that only breaks when the REAL `DataUpdateCoordinator` (with its
   real `Debouncer`) is wired up instead of a lightweight local stub — this
   is what two reviewers hit under fresh dependency resolution in the
   monorepo (task 7 item 5: "object MagicMock can't be used in 'await'
   expression" from `hass.async_run_hass_job()`). That path is exercised
   here by shelling out to a bare interpreter that imports only this repo's
   `custom_components/` + `tests/` — the same real-HA environment this repo
   always runs in, and the environment any future shim-adding regression
   would need to survive.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CUSTOM_COMPONENTS_DIR = _REPO_ROOT / "custom_components"


def test_home_assistant_error_is_a_real_exception_class() -> None:
    """`raise HomeAssistantError(...)` must actually be raisable.

    If `homeassistant.exceptions` ever loses an import-order race against a
    mock shim, `HomeAssistantError` becomes a MagicMock *class* — every
    `pytest.raises(HomeAssistantError)` in the suite would then pass or fail
    for the wrong reason, and any code that actually raises it blows up with
    a confusing "exceptions must derive from BaseException" far from the
    real cause. Fail loudly, right here, instead.
    """
    assert not isinstance(HomeAssistantError, MagicMock), (
        "homeassistant.exceptions.HomeAssistantError resolved to a "
        "MagicMock — a mock shim leaked into a real test run (T#5)."
    )
    assert issubclass(HomeAssistantError, Exception)
    assert HomeAssistantError.__module__ == "homeassistant.exceptions"


def test_data_update_coordinator_symbol_is_a_real_class_not_a_bare_mock() -> None:
    """`DataUpdateCoordinator` must be a real class, never an opaque Mock.

    `tests/conftest.py`'s `_patch_coordinator_base()` gives
    `DataUpdateCoordinator`/`CoordinatorEntity` a little extra surface for
    the (inert-here, real-in-HA) case where a lightweight local stub is
    substituted for them. That substitution is not the T#5 failure mode.
    What IS the failure mode is the class silently degrading to a bare
    `MagicMock` (no real `__init__`, so e.g. `isinstance` checks and
    `__class_getitem__` do the wrong thing without raising). Guard against
    that specific degradation — the real-HA case is proven end-to-end by
    `test_real_debounced_refresh_survives_the_shared_hass_mock` below.
    """
    assert not isinstance(DataUpdateCoordinator, MagicMock), (
        "homeassistant.helpers.update_coordinator.DataUpdateCoordinator "
        "resolved to a bare MagicMock instead of a real class (T#5)."
    )
    assert isinstance(DataUpdateCoordinator, type)


def test_real_debounced_refresh_survives_the_shared_hass_mock() -> None:
    """T#7 item 5 (env-stability): reproduce the real HA `Debouncer` path.

    Two reviewers reproduced 4 failures under fresh dependency resolution
    (`TestPowerOnHealthGate` x2, `TestAuthFallThrough` x2) — HA's real
    `Debouncer.async_call()` (which `DataUpdateCoordinator.
    async_request_refresh()` goes through on every `async_power_on`/
    `async_power_off`/etc. call) does
    ``if task := hass.async_run_hass_job(job): await task``, and a bare
    `MagicMock()` hass returns a `MagicMock` there — truthy but not
    awaitable ("object MagicMock can't be used in 'await' expression").

    Reproduce that real environment directly: shell out to a bare
    interpreter that imports `samsung_frame_art_v2` (from
    `custom_components/`) and `tests.conftest` (from the repo root) with no
    other shims on `sys.path`, so the real
    `homeassistant.helpers.update_coordinator.DataUpdateCoordinator` (and
    its real `Debouncer`) is genuinely what gets constructed. This uses
    `sys.executable`, so it runs under whichever `homeassistant` version the
    current invocation resolved — the fix must hold "regardless of HA patch
    version" per the task brief.
    """
    script = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(_CUSTOM_COMPONENTS_DIR)!r})
        sys.path.insert(0, {str(_REPO_ROOT)!r})
        import asyncio
        from unittest.mock import AsyncMock

        import homeassistant.helpers.update_coordinator as uc
        from tests.conftest import build_coordinator

        async def main():
            coordinator = build_coordinator(mac="aa:bb:cc:dd:ee:ff")

            # Prove this is genuinely the real HA class, not a stub — if
            # this ever stops being true the test below would be exercising
            # nothing.
            assert uc.DataUpdateCoordinator.__module__ == (
                "homeassistant.helpers.update_coordinator"
            ), uc.DataUpdateCoordinator.__module__
            assert hasattr(coordinator, "_debounced_refresh"), (
                "real DataUpdateCoordinator did not construct its Debouncer"
            )

            # No IP Control token: power-on is Wake-on-LAN (executor job).
            coordinator.hass.async_add_executor_job = AsyncMock()
            coordinator._async_wol_broadcasts = AsyncMock(return_value=[])

            # async_power_on() -> WoL fallback -> async_request_refresh()
            # -> the real Debouncer.async_call() -> hass.async_run_hass_job()
            await coordinator.async_power_on()

            # A second, direct call exercises the "already scheduled" /
            # cooldown branch too.
            await coordinator.async_request_refresh()

        asyncio.run(main())
        print("ENV_TEST_OK")
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(_REPO_ROOT),
    )

    assert result.returncode == 0 and "ENV_TEST_OK" in result.stdout, (
        "Real DataUpdateCoordinator + shared hass mock crashed "
        f"(T#7 item 5).\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
