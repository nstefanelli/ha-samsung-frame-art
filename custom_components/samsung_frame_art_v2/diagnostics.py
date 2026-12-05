"""Diagnostics support for Samsung Frame Art Mode integration."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_HOST,
    CONF_IP_CONTROL_TOKEN,
    CONF_MAC,
    CONF_SMARTTHINGS_DEVICE_ID,
    CONF_SMARTTHINGS_ENTRY_ID,
    CONF_TOKEN_FILE,
    CONF_TV_UUID,
    DOMAIN,
)

# Keys to redact from diagnostics.
#
# The coordinator's sub-component stats dicts carry identifiers of their own
# (`WebSocketManager.get_stats()` → host), so the redaction set has to cover
# the shapes those use as well as the config entry's own keys (P#11). Old
# entries still carry their SmartThings ids (v3.3-v3.6); the IP Control token
# is a credential (v3.7).
TO_REDACT = {
    CONF_HOST,
    CONF_MAC,
    CONF_TOKEN_FILE,
    CONF_SMARTTHINGS_DEVICE_ID,
    CONF_SMARTTHINGS_ENTRY_ID,
    CONF_TV_UUID,
    CONF_IP_CONTROL_TOKEN,
    "AccessToken",
    "token",
    "access_token",
    "refresh_token",
    "device_id",
    "deviceId",
    "mac",
    "wifiMac",
    "ip",
    "ssid",
    "serial",
    "host",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)

    diagnostics_data: dict[str, Any] = {
        "config_entry": {
            "entry_id": entry.entry_id,
            "version": entry.version,
            "domain": entry.domain,
            "title": entry.title,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
    }

    if coordinator:
        diagnostics_data["connection"] = {
            "is_connected": coordinator.is_connected,
            "port": coordinator.port,
            "art_mode_supported": coordinator.art_mode_supported,
            "ip_control_paired": coordinator.ip_control_paired,
            "ip_control_ready": coordinator.ip_control_ready,
            "local_power_polling": coordinator.local_power_polling,
        }

        diagnostics_data["state"] = {
            "tv_state": coordinator.tv_state.value if coordinator.tv_state else None,
            "art_mode_status": (
                coordinator.art_mode_status.value
                if coordinator.art_mode_status
                else None
            ),
            "panel_state": coordinator.panel_state,
            "power_source_of_truth": coordinator.power_source_of_truth,
            "pending_command": coordinator.pending_command,
            "current_source": coordinator.current_source,
            "volume_level": coordinator.volume_level,
            "is_muted": coordinator.is_muted,
        }

        # The artwork list is user photo content: file names and content ids
        # of family pictures. Only the count is diagnostic information.
        current_artwork = coordinator.current_artwork
        diagnostics_data["art_mode"] = {
            "artwork_count": coordinator.artwork_count,
            "has_current_artwork": current_artwork is not None,
            "current_artwork_keys": sorted(current_artwork) if current_artwork else [],
            "slideshow_active": coordinator.slideshow_active,
            "art_brightness": coordinator.art_brightness,
            "motion_sensitivity": coordinator.motion_sensitivity,
        }

        diagnostics_data["performance"] = {
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
            "last_successful_update": coordinator.last_successful_update,
            "connection_failures": coordinator.connection_failures,
            "art_api_consecutive_errors": coordinator.art_api_consecutive_errors,
            "art_api_backoff_active": coordinator.art_api_backoff_active,
        }

        # Public source list only.
        diagnostics_data["sources"] = {
            "available_sources": coordinator.source_list,
        }

        # The coordinator's own diagnostics were built and never called.
        diagnostics_data["coordinator"] = coordinator.get_diagnostics()

        if coordinator.data:
            diagnostics_data["last_update_data"] = {
                key: str(value) if hasattr(value, "value") else value
                for key, value in coordinator.data.items()
                # Same reason as above: these hold the gallery / the photo
                # on screen, both summarised under "art_mode" instead.
                if key not in ("artwork_list", "current_artwork")
            }

    # Redact the WHOLE payload at the end: every nested stats dict from the
    # sub-components goes through the same filter as the config entry.
    return async_redact_data(diagnostics_data, TO_REDACT)
