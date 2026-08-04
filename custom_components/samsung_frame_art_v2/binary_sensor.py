"""Binary sensor platform for Samsung Frame TV."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, ArtModeStatus
from .coordinator import SamsungFrameCoordinator
from .entity import FrameTVArtEntity, FrameTVEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up binary sensors."""
    coordinator: SamsungFrameCoordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities([
        FrameTVArtModeActiveSensor(coordinator, entry),
        FrameTVMotionSensor(coordinator, entry),
    ])


class FrameTVArtModeActiveSensor(FrameTVEntity, BinarySensorEntity):
    """Binary sensor for art mode active state."""

    _attr_icon = "mdi:image-frame"
    # Art mode is a mode the TV is running in, not a diagnostic detail: it is
    # primary state and belongs on the device card (P#24).
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the art mode binary sensor."""
        super().__init__(coordinator, entry, "art_mode_active")

    @property
    def is_on(self) -> bool:
        """Return True only for a confirmed art-mode panel."""
        return self.coordinator.art_mode_status == ArtModeStatus.ON


class FrameTVMotionSensor(FrameTVArtEntity, BinarySensorEntity):
    """Binary sensor for the motion detector's *enabled* state.

    Deliberately NOT `BinarySensorDeviceClass.MOTION`: this reports whether
    the TV's motion sensor is configured on, not whether motion is happening.
    Giving it the MOTION class would make every automation that waits for
    presence fire on a settings value (P#26) — do not "fix" it.
    """

    _attr_icon = "mdi:motion-sensor"

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the motion detection binary sensor."""
        super().__init__(coordinator, entry, "motion_detection_enabled")

    @property
    def is_on(self) -> bool:
        """Return True when motion detection is enabled."""
        sensitivity = self.coordinator.motion_sensitivity
        return sensitivity is not None and sensitivity != "off"

    @property
    def available(self) -> bool:
        """Available while the art API can report the setting."""
        return super().available and self.coordinator.art_mode_supported

    @property
    def extra_state_attributes(self) -> dict:
        """Return the configured sensitivity."""
        return {"sensitivity": self.coordinator.motion_sensitivity}
