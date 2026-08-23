"""Media player platform for Samsung Frame TV.

This module also owns the integration's 12 services (P#10). They used to be
domain-level handlers in `__init__.py` that fell back to
`list(coordinators.values())[0]` whenever no target was given — silent
misrouting with two TVs configured. They are now target-aware: targets are
expanded by Home Assistant's own extractor, so entity / device / area /
floor / label all work (plus the legacy `entry_id` field for one release),
and an untargeted call with more than one TV configured is a
`ServiceValidationError` instead of a coin flip.
"""
from __future__ import annotations

import asyncio
import logging
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable

import voluptuous as vol

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

try:  # Home Assistant >= 2025.9
    from homeassistant.helpers.target import (  # type: ignore[attr-defined]
        TargetSelection,
        async_extract_referenced_entity_ids as _async_extract_referenced,
    )

    @callback
    def _async_selected_entities(hass: HomeAssistant, call: ServiceCall):
        """Expand a service call's target into entity ids."""
        return _async_extract_referenced(hass, TargetSelection(call.data))

except ImportError:  # pragma: no cover - HA < 2025.9 (compat floor 2024.11)
    from homeassistant.helpers.service import (
        async_extract_referenced_entity_ids as _async_extract_referenced_service,
    )

    @callback
    def _async_selected_entities(hass: HomeAssistant, call: ServiceCall):
        """Expand a service call's target into entity ids."""
        return _async_extract_referenced_service(hass, call)

from .const import (
    APPS,
    ATTR_CONTENT_ID,
    ATTR_FILE_PATH,
    ATTR_FILE_TYPE,
    ATTR_LOCAL_DATA_STALE,
    ATTR_MATTE_COLOR,
    ATTR_MATTE_TYPE,
    compose_matte_id,
    ATTR_SLIDESHOW_DURATION,
    DEFAULT_SLIDESHOW_CATEGORY,
    DEFAULT_SLIDESHOW_DURATION,
    DEFAULT_SLIDESHOW_SHUFFLE,
    DOMAIN,
    MATTE_COLORS,
    MATTE_TYPES,
    SERVICE_DELETE_ARTWORK,
    SERVICE_LAUNCH_APP,
    SERVICE_RANDOM_ARTWORK,
    SERVICE_SELECT_ARTWORK,
    SERVICE_SELECT_SOURCE,
    SERVICE_SEND_KEY,
    SERVICE_SET_BRIGHTNESS,
    SERVICE_SET_FAVORITE,
    SERVICE_SET_MATTE,
    SERVICE_SET_MOTION_SENSITIVITY,
    SERVICE_SET_SLIDESHOW,
    SERVICE_UPLOAD_IMAGE,
    ArtModeStatus,
    TVState,
)
from .coordinator import SamsungFrameCoordinator
from .core.errors import CommandError, FrameTVError
from .core.state_machine import StateEvent
from .entity import FrameTVEntity
from .samsungtvws.exceptions import ConnectionFailure, HttpApiError, ResponseError

_LOGGER = logging.getLogger(__name__)

# Failures that mean "the TV or the cloud let us down", never "the user typed
# something wrong" (P#9).
INFRASTRUCTURE_ERRORS = (
    OSError,
    ConnectionError,
    asyncio.TimeoutError,
    FrameTVError,
    CommandError,
    ConnectionFailure,
    ResponseError,
    HttpApiError,
)

# A blind volume-step fallback used to run up to 20 keys behind a 0.5s
# debounce - a 10 second blocking service call (P#18).
MAX_VOLUME_STEP_KEYS = 5

CONF_ENTRY_ID = "entry_id"

# D2: the locked state table. UNKNOWN is deliberately absent — no truth means
# "keep what we last proved and say so", not "guess".
_STATE_MAP: dict[TVState, MediaPlayerState] = {
    TVState.ON: MediaPlayerState.ON,
    TVState.ART_MODE: MediaPlayerState.IDLE,
    # "off-or-art, panel unknown": idle is the safe rendering because a
    # dashboard toggle on idle powers OFF, which is harmless when the panel is
    # already dark and correct when it is lit.
    TVState.STANDBY: MediaPlayerState.IDLE,
    TVState.OFF: MediaPlayerState.OFF,
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up media player and the integration services."""
    coordinator: SamsungFrameCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([FrameTVMediaPlayer(coordinator, entry)])
    _async_register_services(hass)


class FrameTVMediaPlayer(FrameTVEntity, MediaPlayerEntity):
    """Media player for Samsung Frame TV."""

    _attr_supported_features = (
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.VOLUME_STEP
    )

    def __init__(self, coordinator: SamsungFrameCoordinator, entry: ConfigEntry) -> None:
        """Initialize the media player."""
        super().__init__(coordinator, entry, "media_player")
        # The primary entity of the device carries the device's own name:
        # `_attr_name = None` with has_entity_name is HA's way of saying so.
        self._attr_translation_key = None
        self._attr_name = None
        self._last_known_state: MediaPlayerState | None = None

    @property
    def state(self) -> MediaPlayerState | None:
        """Map the coordinator's power truth per D2.

        Read from the coordinator PROPERTIES, never `coordinator.data`: a
        listener can fire while `data` still holds the previous poll.
        """
        mapped = _STATE_MAP.get(self.coordinator.tv_state)
        if mapped is not None:
            self._last_known_state = mapped
            return mapped
        # UNKNOWN: no evidence at all. Hold the last state we could prove
        # rather than inventing an OFF that automations would act on.
        return self._last_known_state

    @property
    def assumed_state(self) -> bool:
        """True while the displayed state is a memory, not an observation.

        A property rather than `_attr_assumed_state` so it can never be read
        in a different order than `state` during a state write.
        """
        return self.coordinator.tv_state not in _STATE_MAP

    @property
    def source(self) -> str | None:
        """Return the current input source."""
        return self.coordinator.current_source

    @property
    def source_list(self) -> list[str]:
        """Return the list of selectable sources."""
        return self.coordinator.source_names

    @property
    def volume_level(self) -> float | None:
        """Return the volume level, 0..1."""
        vol_level = self.coordinator.volume_level
        return vol_level / 100 if vol_level is not None else None

    @property
    def is_volume_muted(self) -> bool | None:
        """Return mute state, or None until mute has actually been observed.

        Reporting False for "never seen" rendered an unknown mute as
        explicitly unmuted (P#20).
        """
        return self.coordinator.is_muted

    async def async_turn_on(self) -> None:
        """Turn the TV on."""
        # Raise so failed service calls are visible in automation traces
        # instead of silently reporting success.
        try:
            await self.coordinator.async_power_on()
        except CommandError as err:
            raise HomeAssistantError(f"Power on failed: {err}") from err

    async def async_turn_off(self) -> None:
        """Turn the TV off."""
        try:
            await self.coordinator.async_power_off()
        except CommandError as err:
            raise HomeAssistantError(f"Power off failed: {err}") from err

    async def async_toggle(self) -> None:
        """Toggle power from the panel's real state (P#5).

        HA's default toggle turns ON whenever `state` is OFF or None, so a
        single misclassified poll on a lit art panel produced a full wake at
        3am. Anything we believe is lit — including the ambiguous
        "off-or-art" STANDBY, per D2 — powers off instead; only a confirmed
        dark panel (or a remembered OFF while evidence is missing) powers on.
        """
        if self.coordinator.tv_state in (
            TVState.ON,
            TVState.ART_MODE,
            TVState.STANDBY,
        ):
            await self.async_turn_off()
            return
        if self.coordinator.tv_state == TVState.OFF:
            await self.async_turn_on()
            return
        # UNKNOWN: fall back to the last state we could prove.
        if self.state in (MediaPlayerState.OFF, None):
            await self.async_turn_on()
        else:
            await self.async_turn_off()

    async def async_select_source(self, source: str) -> None:
        """Select an input source."""
        try:
            await self.coordinator.async_select_source(source)
        except CommandError as err:
            raise HomeAssistantError(f"Select source failed: {err}") from err

    async def async_volume_up(self) -> None:
        """Step the volume up."""
        try:
            await self.coordinator.async_send_key("KEY_VOLUP")
        except CommandError as err:
            raise HomeAssistantError(f"Volume up failed: {err}") from err

    async def async_volume_down(self) -> None:
        """Step the volume down."""
        try:
            await self.coordinator.async_send_key("KEY_VOLDOWN")
        except CommandError as err:
            raise HomeAssistantError(f"Volume down failed: {err}") from err

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute."""
        # Absolute set (SmartThings mute/unmute), NOT a blind KEY_MUTE
        # toggle - "ensure muted" automations must converge, not flip.
        try:
            await self.coordinator.async_set_mute(mute)
        except CommandError as err:
            raise HomeAssistantError(f"Set mute failed: {err}") from err

    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level (0-1).

        Uses SmartThings API if available, otherwise falls back to
        approximating with volume up/down keys.
        """
        target_volume = int(volume * 100)

        # Try SmartThings API first
        if self.coordinator.smartthings_enabled:
            if await self.coordinator.async_set_volume_level(target_volume):
                return

        # Fallback: use volume keys to approximate
        current_vol = self.coordinator.volume_level
        if current_vol is None:
            raise HomeAssistantError(
                "Cannot set an absolute volume level: the current volume is "
                "unknown and SmartThings is unavailable. Use volume_up / "
                "volume_down instead."
            )

        diff = target_volume - current_vol
        key = "KEY_VOLUP" if diff > 0 else "KEY_VOLDOWN"
        steps = min(abs(diff), MAX_VOLUME_STEP_KEYS)
        if abs(diff) > MAX_VOLUME_STEP_KEYS:
            _LOGGER.warning(
                "Volume change of %d steps requested; sending %d keys and "
                "leaving the rest (each key is debounced, so a full sweep "
                "would block the service call for seconds)",
                abs(diff),
                steps,
            )

        try:
            for _ in range(steps):
                await self.coordinator.async_send_key(key)
        except CommandError as err:
            raise HomeAssistantError(f"Set volume failed: {err}") from err

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the power truth behind the state (D2)."""
        coordinator = self.coordinator
        data = coordinator.data or {}
        attrs: dict[str, Any] = {
            "art_mode_supported": coordinator.art_mode_supported,
            "art_mode_status": coordinator.art_mode_status.value,
            "art_mode_active": coordinator.art_mode_status == ArtModeStatus.ON,
            "panel_state": coordinator.panel_state,
            "power_source_of_truth": coordinator.power_source_of_truth,
            "pending_command": coordinator.pending_command,
            "local_data_stale": bool(data.get(ATTR_LOCAL_DATA_STALE, False)),
            "smartthings_enabled": coordinator.smartthings_enabled,
        }
        if coordinator.current_artwork:
            attrs["current_artwork"] = coordinator.current_artwork.get("content_id")
        return attrs


# =========================================================================
# Services
# =========================================================================


_untargeted_call_warned = False


@callback
def _resolve_coordinators(
    hass: HomeAssistant, call: ServiceCall
) -> list[SamsungFrameCoordinator]:
    """Resolve the coordinators a service call is aimed at.

    Targets are resolved through Home Assistant's own extractor, so
    entity / device / **area / floor / label** all behave the way they do for
    any other service. The legacy `entry_id` data field is still honoured for
    one release. An untargeted call is only obeyed while exactly one TV is
    configured; with two it used to silently pick the first one (P#10).
    """
    coordinators: dict[str, SamsungFrameCoordinator] = dict(
        hass.data.get(DOMAIN, {})
    )
    if not coordinators:
        raise ServiceValidationError("No Samsung Frame TV is configured")

    data = call.data
    entry_ids: list[str] = []
    has_target = any(field in data for field in cv.ENTITY_SERVICE_FIELDS)

    if has_target:
        selected = _async_selected_entities(hass, call)
        ent_reg = er.async_get(hass)

        def _entry_id_of(entity_id: str) -> str | None:
            registry_entry = ent_reg.async_get(entity_id)
            if registry_entry is None:
                return None
            config_entry_id = registry_entry.config_entry_id
            return config_entry_id if config_entry_id in coordinators else None

        # Explicitly named entities must be ours — a typo should not silently
        # do nothing.
        for entity_id in sorted(selected.referenced):
            entry_id = _entry_id_of(entity_id)
            if entry_id is None:
                raise ServiceValidationError(
                    f"{entity_id} is not a Samsung Frame TV entity"
                )
            entry_ids.append(entry_id)

        # Entities reached via a device / area / floor / label: everything
        # else in that area is simply not for us.
        for entity_id in sorted(selected.indirectly_referenced):
            if (entry_id := _entry_id_of(entity_id)) is not None:
                entry_ids.append(entry_id)

    if legacy_entry_id := data.get(CONF_ENTRY_ID):
        if legacy_entry_id not in coordinators:
            raise ServiceValidationError(
                f"Unknown Samsung Frame TV config entry: {legacy_entry_id}"
            )
        entry_ids.append(legacy_entry_id)
        has_target = True

    if not entry_ids:
        if has_target:
            # A target was given and no TV of ours is in it. Falling through
            # to "the only TV" here would run the command on a TV the user
            # did not aim at.
            raise ServiceValidationError(
                "No Samsung Frame TV matched the target of this service call"
            )
        if len(coordinators) > 1:
            raise ServiceValidationError(
                "Several Samsung Frame TVs are configured; target one with "
                "an entity, device or area."
            )
        global _untargeted_call_warned  # noqa: PLW0603 - warn once per run
        if not _untargeted_call_warned:
            _untargeted_call_warned = True
            _LOGGER.warning(
                "A %s service was called without a target. This still works "
                "with a single TV configured, but is deprecated: add "
                "target.entity_id (the media_player entity) to the call",
                DOMAIN,
            )
        entry_ids = list(coordinators)

    # dict.fromkeys: de-duplicate while keeping the caller's order.
    return [coordinators[entry_id] for entry_id in dict.fromkeys(entry_ids)]


async def _svc_upload_image(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Upload an image to the TV gallery."""
    path = Path(data[ATTR_FILE_PATH])

    # Genuine user-input errors below: these stay ServiceValidationError.
    if not hass.config.is_allowed_path(str(path)):
        raise ServiceValidationError(
            f"Path not allowed: {path}. Configure allowlist_external_dirs in "
            "configuration.yaml"
        )

    # Existence check + read in ONE executor job: even a stat blocks the
    # event loop when allowlisted dirs sit on a hung network mount.
    def _read_image() -> bytes:
        if not path.exists():
            raise FileNotFoundError(str(path))
        return path.read_bytes()

    try:
        image = await hass.async_add_executor_job(_read_image)
    except FileNotFoundError:
        raise ServiceValidationError(f"File not found: {path}") from None
    except PermissionError as err:
        raise ServiceValidationError(
            f"Permission denied reading {path}: {err}"
        ) from err
    except OSError as err:
        raise ServiceValidationError(f"Failed to read file {path}: {err}") from err

    matte = None
    if data.get(ATTR_MATTE_TYPE):
        matte = compose_matte_id(
            data[ATTR_MATTE_TYPE], data.get(ATTR_MATTE_COLOR, "")
        )

    result = await coordinator.async_upload_image(
        image, data.get(ATTR_FILE_TYPE, "JPEG"), matte
    )
    if not result:
        raise HomeAssistantError("Upload completed but no content_id returned")


async def _svc_select_artwork(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Show an artwork."""
    await coordinator.async_select_artwork(data[ATTR_CONTENT_ID])


async def _svc_delete_artwork(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Delete an artwork."""
    await coordinator.async_delete_artwork(data[ATTR_CONTENT_ID])


async def _svc_set_matte(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Set the matte of an artwork."""
    await coordinator.async_set_matte(
        data[ATTR_CONTENT_ID],
        data[ATTR_MATTE_TYPE],
        data.get(ATTR_MATTE_COLOR, "neutral"),
    )


async def _svc_set_slideshow(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Configure the slideshow."""
    # services.yaml passes the category as a string ("2", "4", "8").
    category = data.get("category", DEFAULT_SLIDESHOW_CATEGORY)
    if isinstance(category, str):
        category = int(category)
    await coordinator.async_set_slideshow(
        duration=data.get(ATTR_SLIDESHOW_DURATION, DEFAULT_SLIDESHOW_DURATION),
        shuffle=data.get("shuffle", DEFAULT_SLIDESHOW_SHUFFLE),
        category=category,
    )


async def _svc_select_source(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Select an input source."""
    await coordinator.async_select_source(data["source"])


async def _svc_launch_app(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Launch a streaming app."""
    app_id = APPS.get(data["app"])
    if not app_id:
        raise ServiceValidationError(f"Unknown app: {data['app']}")
    await coordinator.async_launch_app(app_id)


async def _svc_send_key(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Send a raw remote key.

    KEY_POWER used to leave the state machine desynchronised until the next
    poll (P#28). It is not a plain "off" key on a Frame: pressed while the TV
    is genuinely ON it drops the panel into art mode, and only from art (or
    the ambiguous off-or-art STANDBY) does it actually go dark.
    """
    # Upper-case FIRST: the prefix test is case-sensitive, so a lowercase
    # `key_power` used to become `KEY_KEY_POWER` — a key the TV silently
    # ignores while the transport-level send still reports success, and one
    # that skipped the KEY_POWER state synthesis below (C11).
    key = data["key"].upper()
    if not key.startswith("KEY_"):
        key = f"KEY_{key}"

    event: StateEvent | None = None
    if key == "KEY_POWER":
        if coordinator.tv_state == TVState.ON:
            event = StateEvent.CMD_ENTER_ART_MODE
        elif coordinator.tv_state in (TVState.ART_MODE, TVState.STANDBY):
            event = StateEvent.CMD_POWER_OFF

    await coordinator.async_send_key(key)

    if event is not None:
        # The coordinator exposes no public dispatch entry point; this is a
        # deliberate, commented reach so the transition is recorded with the
        # same optimistic/timeout handling as the buttons.
        coordinator._state_machine.process_event(event)
        # ...and resolve the transition promptly instead of leaving the
        # entity on a pending command for a whole poll interval.
        await coordinator.async_request_refresh()


async def _svc_random_artwork(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Show a random artwork."""
    await coordinator.async_select_random_artwork()


async def _svc_set_favorite(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Favourite or un-favourite an artwork."""
    await coordinator.async_set_favorite_artwork(
        data[ATTR_CONTENT_ID], data["is_favorite"]
    )


async def _svc_set_brightness(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Set the art-mode brightness."""
    await coordinator.async_set_art_brightness(data["brightness"])


async def _svc_set_motion_sensitivity(
    hass: HomeAssistant, coordinator: SamsungFrameCoordinator, data: dict[str, Any]
) -> None:
    """Set the motion-sensor sensitivity."""
    await coordinator.async_set_motion_sensitivity(data["sensitivity"])


ServiceHandler = Callable[
    [HomeAssistant, SamsungFrameCoordinator, dict], Awaitable[None]
]

# Targets accepted by every service. Home Assistant merges a call's `target:`
# block into the service data, so ALL FIVE target keys have to validate — a
# schema that only knew entity_id/device_id rejected an area or label target
# outright with a raw voluptuous error. `entry_id` is the legacy field, kept
# for one release so existing scripts keep working.
_TARGET_FIELDS = {
    **cv.ENTITY_SERVICE_FIELDS,
    vol.Optional(CONF_ENTRY_ID): cv.string,
}


def _schema(fields: dict | None = None) -> vol.Schema:
    """Build a service schema with the shared target fields."""
    return vol.Schema({**(fields or {}), **_TARGET_FIELDS})


SERVICE_DEFINITIONS: dict[str, tuple[vol.Schema, ServiceHandler]] = {
    SERVICE_UPLOAD_IMAGE: (
        _schema({
            vol.Required(ATTR_FILE_PATH): cv.string,
            vol.Optional(ATTR_FILE_TYPE, default="JPEG"): vol.In(["JPEG", "PNG"]),
            vol.Optional(ATTR_MATTE_TYPE): vol.In(MATTE_TYPES),
            vol.Optional(ATTR_MATTE_COLOR): vol.In(MATTE_COLORS),
        }),
        _svc_upload_image,
    ),
    SERVICE_SELECT_ARTWORK: (
        _schema({vol.Required(ATTR_CONTENT_ID): cv.string}),
        _svc_select_artwork,
    ),
    SERVICE_DELETE_ARTWORK: (
        _schema({vol.Required(ATTR_CONTENT_ID): cv.string}),
        _svc_delete_artwork,
    ),
    SERVICE_SET_MATTE: (
        _schema({
            vol.Required(ATTR_CONTENT_ID): cv.string,
            vol.Required(ATTR_MATTE_TYPE): vol.In(MATTE_TYPES),
            vol.Optional(ATTR_MATTE_COLOR, default="neutral"): vol.In(MATTE_COLORS),
        }),
        _svc_set_matte,
    ),
    SERVICE_SET_SLIDESHOW: (
        _schema({
            vol.Optional(
                ATTR_SLIDESHOW_DURATION, default=DEFAULT_SLIDESHOW_DURATION
            ): vol.All(vol.Coerce(int), vol.Range(min=0, max=60)),
            vol.Optional("shuffle", default=DEFAULT_SLIDESHOW_SHUFFLE): cv.boolean,
            vol.Optional("category", default=DEFAULT_SLIDESHOW_CATEGORY): vol.Any(
                vol.Coerce(int), vol.In(["2", "4", "8"])
            ),
        }),
        _svc_set_slideshow,
    ),
    SERVICE_SELECT_SOURCE: (
        # Any string: the coordinator serves dynamic SmartThings sources.
        _schema({vol.Required("source"): cv.string}),
        _svc_select_source,
    ),
    SERVICE_LAUNCH_APP: (
        _schema({vol.Required("app"): vol.In(list(APPS.keys()))}),
        _svc_launch_app,
    ),
    SERVICE_SEND_KEY: (
        _schema({vol.Required("key"): cv.string}),
        _svc_send_key,
    ),
    SERVICE_RANDOM_ARTWORK: (_schema(), _svc_random_artwork),
    SERVICE_SET_FAVORITE: (
        _schema({
            vol.Required(ATTR_CONTENT_ID): cv.string,
            vol.Required("is_favorite"): cv.boolean,
        }),
        _svc_set_favorite,
    ),
    SERVICE_SET_BRIGHTNESS: (
        _schema({
            vol.Required("brightness"): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=100)
            )
        }),
        _svc_set_brightness,
    ),
    SERVICE_SET_MOTION_SENSITIVITY: (
        _schema({
            vol.Required("sensitivity"): vol.In(["off", "low", "medium", "high"])
        }),
        _svc_set_motion_sensitivity,
    ),
}


async def _async_service_dispatch(
    hass: HomeAssistant, service: str, call: ServiceCall
) -> None:
    """Run one service against every targeted TV."""
    _schema_unused, handler = SERVICE_DEFINITIONS[service]
    data = dict(call.data)
    for coordinator in _resolve_coordinators(hass, call):
        try:
            await handler(hass, coordinator, data)
        except ServiceValidationError:
            raise
        except INFRASTRUCTURE_ERRORS as err:
            _LOGGER.error("Samsung Frame TV service %s failed: %s", service, err)
            raise HomeAssistantError(f"{service} failed: {err}") from err


@callback
def _async_register_services(hass: HomeAssistant) -> None:
    """Register the integration services once."""
    if hass.services.has_service(DOMAIN, SERVICE_UPLOAD_IMAGE):
        return
    for service, (schema, _handler) in SERVICE_DEFINITIONS.items():
        hass.services.async_register(
            DOMAIN,
            service,
            partial(_async_service_dispatch, hass, service),
            schema=schema,
        )
