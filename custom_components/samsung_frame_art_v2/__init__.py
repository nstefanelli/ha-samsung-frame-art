"""Samsung Frame TV Art Mode v2 integration for Home Assistant.

Local-only since v3.7: the TV's REST API for power state, Samsung IP Control
(port 1516) for power/art/input/volume, the WebSocket (8002) for artwork and
remote keys, Wake-on-LAN for power-on. SmartThings support was removed.
"""
from __future__ import annotations

from typing import Any

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.exceptions import HomeAssistantError

from .core.compat import device_for_entry
from .const import (
    DOMAIN, CONF_HOST, CONF_NAME, CONF_MAC, CONF_MODEL, CONF_SW_VERSION,
    PLATFORMS,
    SERVICE_UPLOAD_IMAGE, SERVICE_SELECT_ARTWORK, SERVICE_DELETE_ARTWORK,
    SERVICE_SET_MATTE, SERVICE_SET_SLIDESHOW, SERVICE_SELECT_SOURCE,
    SERVICE_LAUNCH_APP, SERVICE_SEND_KEY, SERVICE_RANDOM_ARTWORK,
    SERVICE_SET_FAVORITE, SERVICE_SET_BRIGHTNESS, SERVICE_SET_MOTION_SENSITIVITY,
    CONF_SMARTTHINGS_DEVICE_ID, REST_API_PORT, identity_root,
)
from .coordinator import SamsungFrameCoordinator

_LOGGER = logging.getLogger(__name__)

# Config entry version (must match config_flow.py VERSION).
# 2: identity re-rooted from the TV's IP onto the SmartThings device id (D4).
#    v3.7 (no SmartThings) needs no migration: the stored device id stays the
#    identity root of those entries (see `identity_root`), new entries root
#    on the TV's own REST uuid.
CONFIG_ENTRY_VERSION = 2

async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a config entry to the current version.

    v1 -> v2 (D4 / P#4): identity moves off the TV's IP address and onto the
    SmartThings device id. Everything that referenced the host has to move in
    the same transaction, or the parts that did not move become orphans:

    * entity unique_ids `{old_host}_{key}` -> `{st_device_id}_{key}`, rewritten
      in place so entity_ids — and therefore every automation, dashboard card
      and recorder series — survive untouched,
    * the device-registry identifiers, plus MAC connections when we know the
      MAC, so device triggers and the device page keep pointing at the same
      device instead of a second one appearing,
    * the config entry unique_id.

    Deliberately NOT migrated: `token_file`. It is host-based on existing
    entries and the Samsung pairing token lives at that exact path; moving it
    would silently unpair the WebSocket and require the user to re-accept the
    prompt on the TV. New entries get a device-id-based path from the flow.

    Never returns False. A migration failure puts the entry into
    `MIGRATION_ERROR` and removes the TV from Home Assistant entirely, which
    is a far worse outcome than keeping the old host-based identity — so the
    "no SmartThings device id" case is a logged no-op version bump, and
    `identity_root()` keeps agreeing with it.
    """
    if entry.version >= CONFIG_ENTRY_VERSION:
        return True

    old_host = entry.data.get(CONF_HOST)
    st_device_id = entry.data.get(CONF_SMARTTHINGS_DEVICE_ID)

    if not st_device_id or not old_host:
        _LOGGER.warning(
            "Config entry %s has no SmartThings device id; keeping the "
            "host-based identity. Reconfigure the integration to adopt "
            "stable identifiers",
            entry.entry_id,
        )
        hass.config_entries.async_update_entry(
            entry, version=CONFIG_ENTRY_VERSION
        )
        return True

    old_prefix = f"{old_host}_"
    entity_registry = er.async_get(hass)
    registry_entries = er.async_entries_for_config_entry(
        entity_registry, entry.entry_id
    )
    # Keyed on (entity domain, unique_id) to match what the entity registry
    # actually enforces uniqueness on: (domain, platform, unique_id), and the
    # platform is the same for every entry here. No two platforms share a key
    # today, but a bare unique_id set would refuse a perfectly legal rewrite
    # the day one does (e.g. a `slideshow` switch and a `slideshow` sensor).
    taken = {
        (registry_entry.domain, registry_entry.unique_id)
        for registry_entry in registry_entries
    }

    migrated = 0
    for registry_entry in registry_entries:
        if not registry_entry.unique_id.startswith(old_prefix):
            continue
        key = registry_entry.unique_id[len(old_prefix):]
        new_unique_id = f"{st_device_id}_{key}"
        if (registry_entry.domain, new_unique_id) in taken:
            # A leftover duplicate already owns the target id. Skipping keeps
            # this entity on its old id (still functional) instead of failing
            # the whole migration on one piece of registry debris.
            _LOGGER.warning(
                "Not migrating %s: unique_id %s is already taken",
                registry_entry.entity_id,
                new_unique_id,
            )
            continue
        try:
            entity_registry.async_update_entity(
                registry_entry.entity_id, new_unique_id=new_unique_id
            )
        except ValueError as err:  # registry-level collision we didn't see
            _LOGGER.warning(
                "Not migrating %s: %s", registry_entry.entity_id, err
            )
            continue
        taken.discard((registry_entry.domain, registry_entry.unique_id))
        taken.add((registry_entry.domain, new_unique_id))
        migrated += 1

    device_registry = dr.async_get(hass)
    device = device_for_entry(device_registry, (DOMAIN, old_host), entry.entry_id)
    if device is not None:
        updates: dict = {"new_identifiers": {(DOMAIN, st_device_id)}}
        if mac := entry.data.get(CONF_MAC):
            # merge_connections, not new_connections: the latter would drop
            # any connection HA discovered by other means.
            updates["merge_connections"] = {(CONNECTION_NETWORK_MAC, mac)}
        try:
            device_registry.async_update_device(device.id, **updates)
        except HomeAssistantError as err:
            # `_validate_identifiers`/`_validate_connections` raise
            # DeviceIdentifierCollisionError / DeviceConnectionCollisionError
            # when another device already owns the target identifier or MAC —
            # e.g. registry debris from a half-removed entry. Letting that
            # escape would be caught by ConfigEntry.async_migrate, turn into
            # MIGRATION_ERROR, and take the TV and all 30 entities out of
            # Home Assistant. A stale device page is the cheaper failure.
            _LOGGER.warning(
                "Device registry update skipped during migration: %s", err
            )

    hass.config_entries.async_update_entry(
        entry, unique_id=st_device_id, version=CONFIG_ENTRY_VERSION
    )

    _LOGGER.info(
        "Migrated config entry %s to version %d: identity re-rooted from %s "
        "to SmartThings device %s (%d entities)",
        entry.entry_id,
        CONFIG_ENTRY_VERSION,
        old_host,
        st_device_id,
        migrated,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Samsung Frame Art Mode v2 from a config entry.

    Entries created before v3.7 may still carry `smartthings_entry_id` (and
    `smartthings_device_id`, which stays their identity root); the entry id
    is simply ignored now.
    """
    # Repairs issues only SmartThings could raise; nothing clears them now.
    for issue_id in (
        f"st_auth_failed_{entry.entry_id}",
        f"no_power_evidence_{entry.entry_id}",
    ):
        ir.async_delete_issue(hass, DOMAIN, issue_id)

    coordinator = SamsungFrameCoordinator(hass, entry)

    # Try to connect but don't fail setup if TV is unavailable
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:  # noqa: BLE001 - intentional broad catch for TV-off scenario
        _LOGGER.warning("Initial connection to TV failed, will retry: %s", err)

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # The 12 services are registered by the media_player platform (they are
    # target-aware now and their handlers live next to the entity they act
    # on); forwarding the platforms is what registers them.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(async_update_options))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        # pop with a default: a partially set-up entry may never have been
        # stored, and KeyError here would abort the unload (C#12).
        coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_shutdown()

    # `DOMAIN in hass.data` guard: a setup that never got as far as storing a
    # coordinator leaves the key absent, and unregistering services that were
    # never registered logs 12 "unknown service" warnings.
    if DOMAIN in hass.data and not hass.data[DOMAIN]:
        for service in [
            SERVICE_UPLOAD_IMAGE, SERVICE_SELECT_ARTWORK, SERVICE_DELETE_ARTWORK,
            SERVICE_SET_MATTE, SERVICE_SET_SLIDESHOW, SERVICE_SELECT_SOURCE,
            SERVICE_LAUNCH_APP, SERVICE_SEND_KEY, SERVICE_RANDOM_ARTWORK,
            SERVICE_SET_FAVORITE, SERVICE_SET_BRIGHTNESS, SERVICE_SET_MOTION_SENSITIVITY,
        ]:
            hass.services.async_remove(DOMAIN, service)

    return unload_ok


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


def get_device_info(coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> DeviceInfo:
    """Get device info for the TV.

    Model / software version come from whatever the config flow captured off
    the TV's REST endpoint; the coordinator does not cache device info, so
    they are read from the entry (P#30).

    The identifiers must stay byte-identical to what `async_migrate_entry`
    wrote, or setup after a migration registers a SECOND device for the same
    TV and the first one goes stale.
    """
    # Built in one call: assigning DeviceInfo keys afterwards is deprecated
    # now that DeviceInfo is a class (removal in HA 2027.12).
    extra: dict[str, Any] = {}
    if sw_version := entry.data.get(CONF_SW_VERSION):
        extra["sw_version"] = sw_version
    if mac := (coordinator.mac or entry.data.get(CONF_MAC)):
        extra["connections"] = {(CONNECTION_NETWORK_MAC, mac)}
    return DeviceInfo(
        identifiers={(DOMAIN, identity_root(entry.data))},
        name=entry.data.get(CONF_NAME, "Samsung Frame TV"),
        manufacturer="Samsung",
        model=entry.data.get(CONF_MODEL) or "Frame TV",
        configuration_url=f"http://{entry.data[CONF_HOST]}:{REST_API_PORT}/api/v2/",
        **extra,
    )
