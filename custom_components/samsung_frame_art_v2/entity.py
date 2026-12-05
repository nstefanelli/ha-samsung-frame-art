"""Shared entity bases for the Samsung Frame TV platforms.

Before v3.3 every platform hand-rolled `__init__` (unique_id, name,
device_info) and every platform invented its own `available` rule — five
different schemes across seven files, several of which hid the entity exactly
when the user needed it (P#7). Two bases replace all of it:

* `FrameTVEntity` — anything whose value survives a dead local WebSocket
  (power, source, diagnostics). Available whenever the coordinator's last
  update succeeded (a silent REST read serves the last state, not a failure), because an unavailable entity is silently skipped by service
  calls (P#2) and that is what made a misreported TV unrecoverable from HA.
* `FrameTVArtEntity` — anything whose value comes from the art WebSocket and
  freezes when it dies (artwork, matte, brightness, slideshow, ambient).

Both set `has_entity_name` + a translation key, so names come from
`strings.json` and follow a device rename (P#17).
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import get_device_info
from .const import identity_root
from .coordinator import SamsungFrameCoordinator
from .core.errors import CommandError


class FrameTVEntity(CoordinatorEntity[SamsungFrameCoordinator]):
    """Base for entities backed by power truth (or anything cached)."""

    # NOTE: no `_attr_name` here. Setting it — even to None — short-circuits
    # `Entity._name_internal()` before it ever looks at the translation key,
    # which would silently give every entity the bare device name.
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SamsungFrameCoordinator,
        entry: ConfigEntry,
        key: str,
    ) -> None:
        """Initialise shared identity and device linkage."""
        super().__init__(coordinator)
        self._entry = entry
        self._key = key
        self._attr_unique_id = self._build_unique_id(entry, key)
        self._attr_translation_key = key
        self._attr_device_info = get_device_info(coordinator, entry)

    @staticmethod
    def _build_unique_id(entry: ConfigEntry, key: str) -> str:
        """Build an entity unique_id.

        THE single construction site for entity identity, and the reason the
        v3.3 re-rooting (D4/P#4) was a two-line change here plus a migration:
        the `key` half doubles as the translation key and must never change,
        only the prefix moved from the IP to the SmartThings device id (and,
        for entries created since v3.7, the TV's REST uuid — `identity_root`).

        Must agree exactly with `async_migrate_entry`, which rewrote the
        registry to these ids.
        """
        return f"{identity_root(entry.data)}_{key}"

    @property
    def available(self) -> bool:
        """Available while any evidence source can still speak for the TV.

        Deliberately NOT gated on the local WebSocket: HA skips service calls
        to unavailable entities (verified against `helpers/service.py`), so a
        WS-gated entity cannot be used to recover the very state that killed
        the WS.
        """
        return self.coordinator.last_update_success

    async def _async_command(self, coro) -> None:
        """Run a coordinator command, surfacing failures to the service call.

        `CommandError` is a `HomeAssistantError` since v3.3, so this is only
        about the message; it stays because the message context ("Set matte
        failed: ...") is what shows up in an automation trace.

        A coordinator command that returns exactly `False` **refused** to act
        — the art-mode toggle does this whenever KEY_POWER would wake a dark
        panel instead of switching it into art (C9). That is a deliberate
        no-op, but it is still a no-op: reporting it as a successful press
        writes a lie into every automation trace. Commands that return `None`
        (all of them but the art toggle) are unaffected.
        """
        try:
            result = await coro
        except CommandError as err:
            raise HomeAssistantError(str(err)) from err
        if result is False:
            raise HomeAssistantError(
                "The TV refused the command; see the log for the reason"
            )


class FrameTVArtEntity(FrameTVEntity):
    """Base for entities whose data comes from the art WebSocket."""

    @property
    def available(self) -> bool:
        """Art data is only meaningful while the local session is alive."""
        return super().available and self.coordinator.is_connected
