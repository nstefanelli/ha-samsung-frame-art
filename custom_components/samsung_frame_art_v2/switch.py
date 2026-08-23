"""Switch platform for Samsung Frame TV."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DEFAULT_SLIDESHOW_CATEGORY,
    DEFAULT_SLIDESHOW_DURATION,
    DEFAULT_SLIDESHOW_SHUFFLE,
    DOMAIN,
    ArtModeStatus,
)
from .coordinator import SamsungFrameCoordinator
from .entity import FrameTVArtEntity, FrameTVEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up switches."""
    coordinator: SamsungFrameCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        FrameTVArtModeSwitch(coordinator, entry),
        FrameTVSlideshowSwitch(coordinator, entry),
    ])


class _OptimisticSwitch:
    """Show the requested state until the next poll confirms it.

    Without this the UI toggle snapped back for a full poll interval (P#23),
    which reads as "the command failed" even when it worked.
    """

    _optimistic_state: bool | None = None

    def _set_optimistic(self, value: bool) -> None:
        self._optimistic_state = value
        self.async_write_ha_state()

    def _optimistic_command_pending(self) -> bool:
        """Is the command this optimistic value stands for still in flight?"""
        return False

    def _handle_coordinator_update(self) -> None:
        # Fresh evidence wins over the optimistic value — but a refresh taken
        # while the command the user just issued is still transitioning
        # carries no evidence either way, and clearing on it snapped the
        # toggle back mid-switch (C8).
        if not self._optimistic_command_pending():
            self._optimistic_state = None
        super()._handle_coordinator_update()


class FrameTVArtModeSwitch(_OptimisticSwitch, FrameTVEntity, SwitchEntity):
    """Switch to toggle art mode.

    Availability deliberately does NOT require the local WebSocket: the old
    gate hid this switch exactly when the TV was in art mode with a dead
    session, i.e. when the user most needed to get out of it (P#7).
    """

    _attr_icon = "mdi:image-frame"

    # Which pending command each optimistic direction is waiting on (C8).
    _PENDING_COMMAND = {True: "enter_art_mode", False: "exit_art_mode"}

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the art mode switch."""
        super().__init__(coordinator, entry, "art_mode")

    def _optimistic_command_pending(self) -> bool:
        """True while the machine is still resolving the tap we made."""
        if self._optimistic_state is None:
            return False
        return (
            self.coordinator.pending_command
            == self._PENDING_COMMAND[self._optimistic_state]
        )

    @property
    def is_on(self) -> bool:
        """Return whether art mode is on (optimistically after a command)."""
        if self._optimistic_state is not None:
            return self._optimistic_state
        return self.coordinator.art_mode_status == ArtModeStatus.ON

    @property
    def available(self) -> bool:
        """Available on cloud truth alone — never on the local session.

        This used to also require `coordinator.art_mode_supported`, whose one
        writer is the WebSocket connect callback. That flag is False from
        process start until the first successful connect of the current
        runtime, and a panel showing art drops inbound traffic, so the
        connect can never happen — hiding the toggle for exactly the restart
        case the class exists to serve (C5, and the original P#7). The
        command layer refuses a toggle that would wake a dark panel; that is
        the right place for the check.
        """
        return super().available

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enter art mode."""
        await self._async_command(self.coordinator.async_set_art_mode(True))
        self._set_optimistic(True)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Leave art mode."""
        await self._async_command(self.coordinator.async_set_art_mode(False))
        self._set_optimistic(False)
        await self.coordinator.async_request_refresh()


class FrameTVSlideshowSwitch(_OptimisticSwitch, FrameTVArtEntity, SwitchEntity):
    """Switch to toggle slideshow mode."""

    _attr_icon = "mdi:image-multiple"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the slideshow switch."""
        super().__init__(coordinator, entry, "slideshow")

    @property
    def is_on(self) -> bool:
        """Return whether the slideshow is running."""
        if self._optimistic_state is not None:
            return self._optimistic_state
        return self.coordinator.slideshow_active

    @property
    def extra_state_attributes(self) -> dict:
        """Return the slideshow configuration reported by the TV."""
        status = self.coordinator.slideshow_status
        if status and isinstance(status, dict):
            return {
                "duration": status.get("value"),
                "type": status.get("type"),
                "category": status.get("category_id"),
            }
        return {}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start the slideshow with the integration defaults."""
        await self._async_command(
            self.coordinator.async_set_slideshow(
                duration=DEFAULT_SLIDESHOW_DURATION,
                shuffle=DEFAULT_SLIDESHOW_SHUFFLE,
                category=DEFAULT_SLIDESHOW_CATEGORY,
            )
        )
        self._set_optimistic(True)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the slideshow."""
        await self._async_command(self.coordinator.async_stop_slideshow())
        self._set_optimistic(False)
        await self.coordinator.async_request_refresh()
