"""Resolving which SmartThings config entry actually owns this TV.

Shared by `__init__` (which binds at setup) and the coordinator (which has to
notice at runtime when the account it was bound to has gone away — C15), so
the ownership rules live in exactly one place.
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

SMARTTHINGS_DOMAIN = "smartthings"


def _get_smartthings_entry(hass: HomeAssistant, st_entry_id: str) -> ConfigEntry | None:
    """Get the SmartThings config entry by ID."""
    return hass.config_entries.async_get_entry(st_entry_id)


def _is_usable_st_entry(entry: ConfigEntry) -> bool:
    """A SmartThings entry we can actually read devices out of."""
    return (
        entry.state is ConfigEntryState.LOADED
        and getattr(entry, "runtime_data", None) is not None
    )


def _st_entry_has_device(entry: ConfigEntry, device_id: str | None) -> bool:
    """Whether this SmartThings account actually contains our TV."""
    if not device_id:
        return False
    devices = getattr(entry.runtime_data, "devices", None)
    try:
        return device_id in devices
    except TypeError:
        return False


def _smartthings_setup_in_progress(hass: HomeAssistant) -> bool:
    """Whether a SmartThings entry is setting up right now.

    Only this state is worth a `ConfigEntryNotReady`: the entry is about to
    become usable. SETUP_RETRY / SETUP_ERROR (cloud down, OAuth grant dead)
    can last indefinitely, and waiting on them is exactly what used to leave
    a perfectly reachable TV unavailable (v3.5 local-only mode).
    """
    return any(
        entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        for entry in hass.config_entries.async_entries(SMARTTHINGS_DOMAIN)
    )


def _usable_st_entry_owning(
    hass: HomeAssistant, device_id: str | None
) -> ConfigEntry | None:
    """A loaded SmartThings entry that lists this TV, if one exists.

    Quiet on purpose: local-only mode asks this on every poll to notice
    SmartThings coming back, so it must not log.
    """
    if not device_id:
        return None
    return next(
        (
            entry
            for entry in hass.config_entries.async_entries(SMARTTHINGS_DOMAIN)
            if _is_usable_st_entry(entry) and _st_entry_has_device(entry, device_id)
        ),
        None,
    )


def _get_smartthings_data(
    hass: HomeAssistant, st_entry_id: str, device_id: str | None = None
):
    """Get the SmartThings runtime_data from the built-in integration.

    Returns `(st_data, actual_entry_id, owns_device)`. `actual_entry_id` is
    the entry that was actually used — it may differ from `st_entry_id` if a
    fallback was triggered after SmartThings was re-configured, and the
    caller persists it so the fallback runs once instead of on every restart
    (S#2a). `owns_device` says whether that account actually lists this TV,
    and **an id with `owns_device` False must never be persisted** (C7): it
    is usable for this session, but writing it makes a wrong binding
    permanent, because the stored-entry path would then accept it forever.

    st_data contains:
    - devices: dict of device_id -> FullDevice
    - client: SmartThings API client (handles OAuth automatically)
    - scenes: dict of scenes
    - rooms: dict of rooms
    """
    st_entry = _get_smartthings_entry(hass, st_entry_id)
    # The stored entry EXISTING is not enough — an unloaded or re-added entry
    # has no runtime_data, and the old code only fell back when it was
    # missing entirely (S#2b).
    if st_entry is not None and not _is_usable_st_entry(st_entry):
        _LOGGER.warning(
            "SmartThings config entry %s is not loaded; searching for another",
            st_entry_id,
        )
        st_entry = None
    # A usable stored entry that does not list the device is not worth
    # keeping if a loaded account does list it (C7). Guarded on `device_id`:
    # without one, `_st_entry_has_device` is False for everything and this
    # would send every restart through the search.
    if (
        st_entry is not None
        and device_id
        and not _st_entry_has_device(st_entry, device_id)
    ):
        owner = next(
            (
                entry
                for entry in hass.config_entries.async_entries(SMARTTHINGS_DOMAIN)
                if _is_usable_st_entry(entry)
                and _st_entry_has_device(entry, device_id)
            ),
            None,
        )
        if owner is not None:
            _LOGGER.warning(
                "Stored SmartThings entry %s does not list device %s; "
                "preferring entry %s (%s), which does",
                st_entry.entry_id,
                device_id,
                owner.entry_id,
                owner.title,
            )
            st_entry = owner

    if st_entry is None:
        candidates = [
            entry
            for entry in hass.config_entries.async_entries(SMARTTHINGS_DOMAIN)
            if _is_usable_st_entry(entry)
        ]
        # Prefer the account that actually owns this device: picking the first
        # loaded entry binds the TV to the wrong account when several
        # SmartThings locations are configured (S#2c).
        for entry in candidates:
            if _st_entry_has_device(entry, device_id):
                st_entry = entry
                _LOGGER.warning(
                    "Falling back to SmartThings entry %s (%s) — it owns "
                    "device %s",
                    entry.entry_id,
                    entry.title,
                    device_id,
                )
                break
        else:
            if candidates:
                st_entry = candidates[0]
                _LOGGER.warning(
                    "Falling back to SmartThings entry %s (%s); no loaded "
                    "entry lists device %s",
                    st_entry.entry_id,
                    st_entry.title,
                    device_id,
                )
    if not st_entry:
        # Not an error since v3.5: without SmartThings the integration runs
        # local-only, and setup logs that once at WARNING.
        _LOGGER.debug("No loaded SmartThings config entry found")
        return None, None, False

    st_data = st_entry.runtime_data

    # Verify it has the expected structure
    if not hasattr(st_data, 'devices') or not hasattr(st_data, 'client'):
        _LOGGER.error("SmartThings runtime_data missing devices or client")
        return None, None, False

    return st_data, st_entry.entry_id, _st_entry_has_device(st_entry, device_id)
