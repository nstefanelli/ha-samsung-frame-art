"""Device triggers for Samsung Frame Art Mode integration."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.components.homeassistant.triggers import event as event_trigger
from homeassistant.const import CONF_DEVICE_ID, CONF_DOMAIN, CONF_PLATFORM, CONF_TYPE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import (
    DOMAIN,
    TRIGGER_ART_MODE_ON,
    TRIGGER_ART_MODE_OFF,
    TRIGGER_ARTWORK_CHANGED,
    TRIGGER_TV_TURNED_ON,
    TRIGGER_TV_TURNED_OFF,
)

# A tuple, not a set: this list is iterated to build the automation UI, and a
# set gave the five triggers a different order on every restart (P#27).
TRIGGER_TYPES: tuple[str, ...] = (
    TRIGGER_TV_TURNED_ON,
    TRIGGER_TV_TURNED_OFF,
    TRIGGER_ART_MODE_ON,
    TRIGGER_ART_MODE_OFF,
    TRIGGER_ARTWORK_CHANGED,
)

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_TYPE): vol.In(set(TRIGGER_TYPES)),
    }
)


async def async_get_triggers(
    hass: HomeAssistant, device_id: str
) -> list[dict[str, Any]]:
    """List device triggers for Samsung Frame TV devices."""
    device_registry = dr.async_get(hass)
    device = device_registry.async_get(device_id)

    if device is None:
        return []

    # Check if this device belongs to our integration.
    # Device identifiers are (domain, identifier) tuples, not registry entries.
    if not any(identifier[0] == DOMAIN for identifier in device.identifiers):
        # Check via config entries
        for entry_id in device.config_entries:
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry and entry.domain == DOMAIN:
                break
        else:
            return []

    triggers = []
    base_trigger = {
        CONF_PLATFORM: "device",
        CONF_DEVICE_ID: device_id,
        CONF_DOMAIN: DOMAIN,
    }

    for trigger_type in TRIGGER_TYPES:
        triggers.append({**base_trigger, CONF_TYPE: trigger_type})

    return triggers


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    """Attach a trigger."""
    event_config = event_trigger.TRIGGER_SCHEMA(
        {
            event_trigger.CONF_PLATFORM: "event",
            event_trigger.CONF_EVENT_TYPE: f"{DOMAIN}_event",
            event_trigger.CONF_EVENT_DATA: {
                CONF_DEVICE_ID: config[CONF_DEVICE_ID],
                CONF_TYPE: config[CONF_TYPE],
            },
        }
    )
    return await event_trigger.async_attach_trigger(
        hass, event_config, action, trigger_info, platform_type="device"
    )


async def async_get_trigger_capabilities(
    hass: HomeAssistant, config: ConfigType
) -> dict[str, vol.Schema]:
    """List trigger capabilities.

    These triggers take no extra options, but the frontend expects the
    `extra_fields` key: a bare `{}` makes it fall back to a generic editor
    (P#27).
    """
    return {"extra_fields": vol.Schema({})}
