"""Sensor platform for Samsung Frame TV."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, ArtModeStatus, TVState
from .coordinator import SamsungFrameCoordinator
from .entity import FrameTVArtEntity, FrameTVEntity

# Enum sensors need explicit options (P#25) so history bands them and the
# frontend can translate them.
CONNECTION_STATES = ["connected", "disconnected", "tv_off"]
AMBIENT_STATES = ["off", "on"]
# The art-mode sensor's rendering of ArtModeStatus.UNAVAILABLE.
ART_MODE_UNKNOWN = "unknown"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up sensors."""
    coordinator: SamsungFrameCoordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities([
        FrameTVStateSensor(coordinator, entry),
        FrameTVArtModeSensor(coordinator, entry),
        FrameTVCurrentArtworkSensor(coordinator, entry),
        FrameTVArtworkCountSensor(coordinator, entry),
        FrameTVCurrentSourceSensor(coordinator, entry),
        FrameTVAmbientLightSensor(coordinator, entry),
        # Diagnostic sensors
        FrameTVConnectionStatusSensor(coordinator, entry),
        FrameTVLastUpdateSensor(coordinator, entry),
        FrameTVErrorCountSensor(coordinator, entry),
        FrameTVUpdateDurationSensor(coordinator, entry),
    ])


class FrameTVStateSensor(FrameTVEntity, SensorEntity):
    """Sensor for TV state."""

    _attr_icon = "mdi:television"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [state.value for state in TVState]

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the state sensor."""
        super().__init__(coordinator, entry, "state")

    @property
    def native_value(self) -> str:
        """Return the power state as the state machine reports it."""
        return self.coordinator.tv_state.value


class FrameTVArtModeSensor(FrameTVEntity, SensorEntity):
    """Sensor for art mode status."""

    _attr_icon = "mdi:image-frame"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    # Art mode is only knowable for a confirmed ART_MODE (on) or a confirmed
    # ON (off); OFF / STANDBY / UNKNOWN all mean "we cannot say". The
    # coordinator calls that UNAVAILABLE, but publishing the literal string
    # "unavailable" on an entity that IS available reads as a broken entity,
    # so it surfaces as "unknown" here.
    _attr_options = [ART_MODE_UNKNOWN, ArtModeStatus.ON.value, ArtModeStatus.OFF.value]

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the art mode sensor."""
        super().__init__(coordinator, entry, "art_mode_status")

    @property
    def native_value(self) -> str:
        """Return the tri-state art mode status."""
        status = self.coordinator.art_mode_status
        if status == ArtModeStatus.UNAVAILABLE:
            return ART_MODE_UNKNOWN
        return status.value


class FrameTVCurrentArtworkSensor(FrameTVEntity, SensorEntity):
    """Sensor for current artwork."""

    _attr_icon = "mdi:image"

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the current artwork sensor."""
        super().__init__(coordinator, entry, "current_artwork")

    @property
    def native_value(self) -> str | None:
        """Return the content id on screen."""
        artwork = self.coordinator.current_artwork
        return artwork.get("content_id") if artwork else None

    @property
    def extra_state_attributes(self) -> dict:
        """Return details of the current artwork."""
        artwork = self.coordinator.current_artwork
        if artwork:
            return {
                "content_id": artwork.get("content_id"),
                "category_id": artwork.get("category_id"),
                # Attribute name kept for dashboard compat; the TV API key
                # is matte_id (matte_type is a legacy fallback).
                "matte_type": artwork.get("matte_id", artwork.get("matte_type")),
            }
        return {}


class FrameTVArtworkCountSensor(FrameTVEntity, SensorEntity):
    """Sensor for artwork count."""

    _attr_icon = "mdi:image-multiple"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the artwork count sensor."""
        super().__init__(coordinator, entry, "artwork_count")

    @property
    def native_value(self) -> int | None:
        """Return how many artworks are stored on the TV, if we can see it.

        The gallery is art-WebSocket-only data, and `_clear_art_caches`
        empties it on every disconnect — so without a live session the honest
        answer is "unknown", not zero (C10). Returning 0 made a MEASUREMENT
        sensor state a confident, wrong number and write it to long-term
        statistics for as long as the pairing stayed broken.
        """
        if not self.coordinator.is_connected:
            return None
        return self.coordinator.artwork_count


class FrameTVCurrentSourceSensor(FrameTVEntity, SensorEntity):
    """Sensor for current source."""

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the current source sensor."""
        super().__init__(coordinator, entry, "current_source")

    @property
    def native_value(self) -> str | None:
        """Return the active source."""
        return self.coordinator.current_source

    @property
    def icon(self) -> str:
        """Return an icon that follows the source."""
        source = self.coordinator.current_source
        if source == "Art Mode":
            return "mdi:image-frame"
        if source and "HDMI" in source:
            return "mdi:video-input-hdmi"
        return "mdi:television"

    @property
    def extra_state_attributes(self) -> dict:
        """Return where the source reading comes from."""
        return {"smartthings_enabled": self.coordinator.smartthings_enabled}


class FrameTVAmbientLightSensor(FrameTVArtEntity, SensorEntity):
    """Sensor for ambient light sensor setting."""

    _attr_icon = "mdi:brightness-auto"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = AMBIENT_STATES

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the ambient light sensor."""
        super().__init__(coordinator, entry, "ambient_light_sensor")

    @property
    def native_value(self) -> str | None:
        """Return whether the TV's own light sensor is enabled."""
        val = self.coordinator.ambient_brightness
        if val == 0:
            return "off"
        if val == 1:
            return "on"
        # Anything else is a raw level we cannot describe as on/off; it is
        # exposed as an attribute rather than breaking the enum.
        return None

    @property
    def extra_state_attributes(self) -> dict:
        """Return the raw reading behind the enum."""
        return {"raw_value": self.coordinator.ambient_brightness}

    @property
    def available(self) -> bool:
        """Available once the art API has reported a value."""
        return super().available and self.coordinator.ambient_brightness is not None


class FrameTVConnectionStatusSensor(FrameTVEntity, SensorEntity):
    """Sensor for connection status."""

    _attr_icon = "mdi:connection"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = CONNECTION_STATES

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the connection status sensor."""
        super().__init__(coordinator, entry, "connection_status")

    @property
    def native_value(self) -> str:
        """Return the local session status."""
        if self.coordinator.is_connected:
            return "connected"
        if self.coordinator.tv_state == TVState.OFF:
            return "tv_off"
        return "disconnected"

    @property
    def extra_state_attributes(self) -> dict:
        """Return connection counters.

        The host used to be published here — a plain-text IP on a state
        object that ends up in every diagnostics download and screenshot.
        """
        return {
            "port": self.coordinator.port,
            "connection_failures": self.coordinator.connection_failures,
            "art_api_errors": self.coordinator.art_api_consecutive_errors,
        }


class FrameTVLastUpdateSensor(FrameTVEntity, SensorEntity):
    """Sensor for last successful update time."""

    _attr_icon = "mdi:clock-check"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the last update sensor."""
        super().__init__(coordinator, entry, "last_update")

    @property
    def native_value(self) -> datetime | None:
        """Return when the coordinator last had usable evidence."""
        if self.coordinator.last_successful_update > 0:
            return dt_util.utc_from_timestamp(self.coordinator.last_successful_update)
        return None


class FrameTVErrorCountSensor(FrameTVEntity, SensorEntity):
    """Sensor for error count."""

    _attr_icon = "mdi:alert-circle"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the error count sensor."""
        super().__init__(coordinator, entry, "error_count")

    @property
    def native_value(self) -> int:
        """Return the combined failure counters."""
        return (
            self.coordinator.connection_failures
            + self.coordinator.art_api_consecutive_errors
        )

    @property
    def extra_state_attributes(self) -> dict:
        """Break the counter down by source."""
        return {
            "connection_failures": self.coordinator.connection_failures,
            "art_api_errors": self.coordinator.art_api_consecutive_errors,
            "art_api_backoff_active": self.coordinator.art_api_backoff_active,
        }


class FrameTVUpdateDurationSensor(FrameTVEntity, SensorEntity):
    """Sensor for the current poll interval."""

    _attr_icon = "mdi:timer"
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # No MEASUREMENT state class: this is a configuration value that changes
    # in steps, and long-term statistics of it are meaningless (P#24).
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the update interval sensor."""
        super().__init__(coordinator, entry, "update_interval")

    @property
    def native_value(self) -> float | None:
        """Return the poll interval in seconds."""
        if self.coordinator.update_interval:
            return self.coordinator.update_interval.total_seconds()
        return None

    @property
    def extra_state_attributes(self) -> dict:
        """Return the configured bounds of the dynamic interval."""
        update_interval = self.coordinator.update_interval
        return {
            "default_interval": self.coordinator.default_update_interval,
            "off_interval": self.coordinator.off_update_interval,
            "is_dynamic": (
                update_interval.total_seconds()
                != self.coordinator.default_update_interval
                if update_interval
                else False
            ),
        }
