"""Button platform for Samsung Frame TV."""
from __future__ import annotations

from functools import partial

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import SamsungFrameCoordinator
from .entity import FrameTVArtEntity, FrameTVEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up buttons."""
    coordinator: SamsungFrameCoordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities([
        # Diagnostic buttons
        FrameTVButton(
            coordinator, entry, "refresh", "mdi:refresh",
            coordinator.async_request_refresh, EntityCategory.DIAGNOSTIC,
        ),
        # Power buttons
        FrameTVButton(
            coordinator, entry, "power_on", "mdi:power", coordinator.async_power_on
        ),
        FrameTVButton(
            coordinator, entry, "power_off", "mdi:power-off",
            coordinator.async_power_off,
        ),
        # Art mode buttons - use partial to safely bind arguments
        FrameTVButton(
            coordinator, entry, "enter_art_mode", "mdi:image-frame",
            partial(coordinator.async_set_art_mode, True),
        ),
        FrameTVButton(
            coordinator, entry, "exit_art_mode", "mdi:image-off",
            partial(coordinator.async_set_art_mode, False),
        ),
        FrameTVButton(
            coordinator, entry, "next_artwork", "mdi:skip-next",
            coordinator.async_next_artwork,
        ),
        FrameTVButton(
            coordinator, entry, "previous_artwork", "mdi:skip-previous",
            coordinator.async_previous_artwork,
        ),
        FrameTVRandomArtworkButton(coordinator, entry),
    ])


class FrameTVButton(FrameTVEntity, ButtonEntity):
    """Generic button for Frame TV."""

    def __init__(
        self,
        coordinator: SamsungFrameCoordinator,
        entry: ConfigEntry,
        key: str,
        icon: str,
        action,
        entity_category: EntityCategory | None = None,
    ) -> None:
        """Initialize a button bound to a coordinator coroutine."""
        super().__init__(coordinator, entry, key)
        self._attr_icon = icon
        self._action = action
        if entity_category:
            self._attr_entity_category = entity_category

    async def async_press(self) -> None:
        """Run the bound action, surfacing failures to the caller."""
        await self._async_command(self._action())


class FrameTVRandomArtworkButton(FrameTVArtEntity, ButtonEntity):
    """Button to select random artwork."""

    _attr_icon = "mdi:shuffle-variant"

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the random artwork button."""
        super().__init__(coordinator, entry, "random_artwork")

    @property
    def available(self) -> bool:
        """Available while there is more than one artwork to shuffle between."""
        # `artwork_count` is None until the gallery has actually been read
        # (C17); None > 1 would raise.
        return super().available and (self.coordinator.artwork_count or 0) > 1

    async def async_press(self) -> None:
        """Show a random artwork."""
        await self._async_command(self.coordinator.async_select_random_artwork())
