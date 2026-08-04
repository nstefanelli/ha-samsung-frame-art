"""Select platform for Samsung Frame TV."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MATTE_COLORS, MATTE_TYPES, PHOTO_FILTERS
from .coordinator import SamsungFrameCoordinator
from .entity import FrameTVArtEntity, FrameTVEntity

MOTION_SENSITIVITY_OPTIONS = ["off", "low", "medium", "high"]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up selects."""
    coordinator: SamsungFrameCoordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities([
        FrameTVSourceSelect(coordinator, entry),
        FrameTVArtworkSelect(coordinator, entry),
        FrameTVMatteTypeSelect(coordinator, entry),
        FrameTVMatteColorSelect(coordinator, entry),
        FrameTVPhotoFilterSelect(coordinator, entry),
        FrameTVMotionSensitivitySelect(coordinator, entry),
    ])


class _ArtworkSelectMixin:
    """Helpers shared by the artwork-derived selects."""

    @staticmethod
    def _artwork_matte(artwork: dict) -> str:
        """Current matte from the raw get_current() payload.

        The TV API uses matte_id (e.g. "modern_polar"); the legacy
        matte_type key is kept as a fallback for older payloads.
        """
        return artwork.get("matte_id", artwork.get("matte_type", "")) or ""

    def _valid_option(self, value: str | None) -> str | None:
        """Never report an option the frontend does not know about (P#21).

        A value outside `options` makes HA log "Invalid option" on every
        single state write.
        """
        options = self.options or []
        return value if value in options else None


class FrameTVSourceSelect(FrameTVEntity, SelectEntity):
    """Select for input source."""

    _attr_icon = "mdi:video-input-hdmi"

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the source select."""
        super().__init__(coordinator, entry, "source")

    @property
    def options(self) -> list[str]:
        """Return the selectable sources."""
        return self.coordinator.source_names

    @property
    def current_option(self) -> str | None:
        """Return the current source when it is one we advertise."""
        current = self.coordinator.current_source
        options = self.options or []
        return current if current in options else None

    async def async_select_option(self, option: str) -> None:
        """Select an input source."""
        await self._async_command(self.coordinator.async_select_source(option))


class FrameTVArtworkSelect(FrameTVArtEntity, SelectEntity):
    """Select for artwork."""

    _attr_icon = "mdi:image"

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the artwork select."""
        super().__init__(coordinator, entry, "artwork")

    @property
    def options(self) -> list[str]:
        """Return the content ids currently on the TV."""
        return [
            artwork.get("content_id", "")
            for artwork in self.coordinator.artwork_list
            if artwork.get("content_id")
        ]

    @property
    def current_option(self) -> str | None:
        """Return the artwork on screen, if it is in the list."""
        artwork = self.coordinator.current_artwork
        content_id = artwork.get("content_id") if artwork else None
        return content_id if content_id in self.options else None

    async def async_select_option(self, option: str) -> None:
        """Show an artwork."""
        await self._async_command(self.coordinator.async_select_artwork(option))


class FrameTVMatteTypeSelect(_ArtworkSelectMixin, FrameTVArtEntity, SelectEntity):
    """Select for matte type."""

    _attr_icon = "mdi:card-outline"
    _attr_options = MATTE_TYPES
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the matte type select."""
        super().__init__(coordinator, entry, "matte_type")

    @property
    def current_option(self) -> str | None:
        """Return the matte type of the current artwork."""
        artwork = self.coordinator.current_artwork
        if not artwork:
            return None
        matte = self._artwork_matte(artwork)
        return self._valid_option(matte.split("_")[0] if matte else "none")

    async def async_select_option(self, option: str) -> None:
        """Set the matte type of the current artwork."""
        artwork = self.coordinator.current_artwork
        if artwork:
            await self._async_command(
                self.coordinator.async_set_matte(artwork.get("content_id"), option)
            )


class FrameTVMatteColorSelect(_ArtworkSelectMixin, FrameTVArtEntity, SelectEntity):
    """Select for matte color."""

    _attr_icon = "mdi:palette"
    _attr_options = MATTE_COLORS
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the matte color select."""
        super().__init__(coordinator, entry, "matte_color")

    @property
    def current_option(self) -> str | None:
        """Return the matte color of the current artwork."""
        artwork = self.coordinator.current_artwork
        if not artwork:
            return None
        matte = self._artwork_matte(artwork)
        color = matte.split("_")[-1] if "_" in matte else "neutral"
        return self._valid_option(color)

    async def async_select_option(self, option: str) -> None:
        """Set the matte color of the current artwork."""
        artwork = self.coordinator.current_artwork
        if artwork:
            matte_type = self._artwork_matte(artwork) or "modern"
            if "_" in matte_type:
                matte_type = matte_type.split("_")[0]
            await self._async_command(
                self.coordinator.async_set_matte(
                    artwork.get("content_id"), matte_type, option
                )
            )


class FrameTVPhotoFilterSelect(_ArtworkSelectMixin, FrameTVArtEntity, SelectEntity):
    """Select for photo filter."""

    _attr_icon = "mdi:image-filter-vintage"
    _attr_options = PHOTO_FILTERS
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the photo filter select."""
        super().__init__(coordinator, entry, "photo_filter")

    @property
    def current_option(self) -> str | None:
        """Return the filter applied to the current artwork."""
        artwork = self.coordinator.current_artwork
        if not artwork:
            return None
        # TV API uses filter_id; image_filter kept as legacy fallback
        return self._valid_option(
            artwork.get("filter_id", artwork.get("image_filter", "none"))
        )

    async def async_select_option(self, option: str) -> None:
        """Apply a filter to the current artwork."""
        artwork = self.coordinator.current_artwork
        if artwork:
            await self._async_command(
                self.coordinator.async_set_photo_filter(
                    artwork.get("content_id"), option
                )
            )


class FrameTVMotionSensitivitySelect(FrameTVArtEntity, SelectEntity):
    """Select for motion sensitivity."""

    _attr_icon = "mdi:motion-sensor"
    _attr_options = MOTION_SENSITIVITY_OPTIONS
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the motion sensitivity select."""
        super().__init__(coordinator, entry, "motion_sensitivity")

    @property
    def current_option(self) -> str | None:
        """Return the configured motion sensitivity."""
        value = self.coordinator.motion_sensitivity
        return value if value in self.options else None

    async def async_select_option(self, option: str) -> None:
        """Set the motion sensitivity."""
        await self._async_command(
            self.coordinator.async_set_motion_sensitivity(option)
        )
