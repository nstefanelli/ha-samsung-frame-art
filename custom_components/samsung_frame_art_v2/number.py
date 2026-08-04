"""Number platform for Samsung Frame TV."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import SamsungFrameCoordinator
from .entity import FrameTVArtEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up number entities."""
    coordinator: SamsungFrameCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([FrameTVBrightnessNumber(coordinator, entry)])


class FrameTVBrightnessNumber(FrameTVArtEntity, NumberEntity):
    """Number entity for art mode brightness."""

    _attr_icon = "mdi:brightness-6"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the brightness number."""
        super().__init__(coordinator, entry, "art_brightness")

    @property
    def native_value(self) -> float | None:
        """Return the art-mode brightness."""
        return self.coordinator.art_brightness

    @property
    def available(self) -> bool:
        """Available only with a live art session AND an actual reading.

        The old gate was `art_mode_status == ON`, which left the slider
        available-but-unknown after a cache clear (P#22).
        """
        return super().available and self.coordinator.art_brightness is not None

    async def async_set_native_value(self, value: float) -> None:
        """Set the art-mode brightness."""
        await self._async_command(
            self.coordinator.async_set_art_brightness(int(value))
        )
