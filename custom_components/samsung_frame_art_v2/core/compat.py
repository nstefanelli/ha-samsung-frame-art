"""Compatibility shims for Home Assistant API changes."""
from __future__ import annotations

from typing import Any


def device_for_entry(registry: Any, identifier: tuple[str, str], entry_id: str) -> Any:
    """Look a device up by identifier, scoped to one config entry.

    HA deprecated `async_get_device(identifiers=...)` (identifiers are no
    longer unique across config entries; removal in 2027.8) in favour of
    `async_get_device_by_identifier(identifier, config_entry_id)`. Older HA
    versions only have the former.
    """
    getter = getattr(registry, "async_get_device_by_identifier", None)
    if getter is not None:
        return getter(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})
