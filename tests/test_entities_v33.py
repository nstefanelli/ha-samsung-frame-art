"""v3.3 entity-platform truthfulness suite (task 5).

Covers findings P#2, P#5-11 and P#17-32 from
`docs/plans/data/2026-08-04-samsung-frame-e2e/04-platforms-ux.md`:

* the D2 media_player state table (including `assumed_state` when there is no
  power truth at all) and the explicit `async_toggle` override,
* the D3 availability split between `FrameTVEntity` and `FrameTVArtEntity`,
* service targeting with two configured TVs,
* `CommandError` surfacing as `HomeAssistantError` from every platform,
* the enum/category/unit metadata that makes the entities legible.
"""
from __future__ import annotations

import contextlib
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.components.media_player import MediaPlayerState
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from samsung_frame_art_v2.const import (
    DOMAIN,
    ArtModeStatus,
    TVState,
)
from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator
from samsung_frame_art_v2.core.errors import CommandError, FrameTVError
from samsung_frame_art_v2.core.state_machine import TVPowerState

from .conftest import build_hass


# =========================================================================
# Fixtures
# =========================================================================


def _build_entry(entry_id: str = "entry-1", host: str = "192.168.1.100") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.version = 1
    entry.domain = DOMAIN
    entry.title = "Test Frame TV"
    entry.data = {
        "host": host,
        "name": "Test Frame TV",
        "port": 8002,
        "mac": "aa:bb:cc:dd:ee:ff",
        "smartthings_device_id": "device-1",
        "smartthings_entry_id": "st-entry-1",
    }
    entry.options = {}
    return entry


def _build_hass() -> MagicMock:
    # Delegates to the shared builder (T#7 item 5) for a real
    # `async_run_hass_job`/`async_create_task` so `async_request_refresh()`
    # doesn't crash if the real `DataUpdateCoordinator` is ever wired up
    # here; this file adds `hass.data` on top, which the shared one doesn't
    # need (nothing else touches it).
    hass = build_hass()
    hass.data = {}
    return hass


def _build_coordinator(
    entry: MagicMock | None = None, hass: MagicMock | None = None
) -> SamsungFrameCoordinator:
    coordinator = SamsungFrameCoordinator(
        hass or _build_hass(),
        entry or _build_entry(),
        st_data=object(),
        st_entry_id="st-entry-1",
    )
    coordinator._st_client = MagicMock()
    coordinator._st_client.async_is_online = AsyncMock(return_value=True)
    coordinator._async_discover_mac = AsyncMock()
    coordinator._art_api = None
    coordinator._ws_manager = MagicMock()
    coordinator._ws_manager.is_connected = False
    # Supplied by the real DataUpdateCoordinator base; the repo-level test
    # stub replaces that base, so the platform-visible parts are set here.
    coordinator.last_update_success = True
    coordinator.update_interval = timedelta(seconds=30)
    return coordinator


def _player(coordinator: SamsungFrameCoordinator, entry: MagicMock | None = None):
    from samsung_frame_art_v2.media_player import FrameTVMediaPlayer

    player = FrameTVMediaPlayer(coordinator, entry or coordinator.entry)
    player.hass = coordinator.hass
    return player


def _force(coordinator: SamsungFrameCoordinator, state: TVPowerState) -> None:
    coordinator._state_machine.force_state(state, source="test")


def _call(**data):
    """A ServiceCall stand-in carrying `data`."""
    from homeassistant.core import ServiceCall

    call = MagicMock(spec=ServiceCall)
    call.data = dict(data)
    return call


@contextlib.contextmanager
def _targets(*, referenced=(), indirect=(), registry: dict[str, str] | None = None):
    """Stand in for HA's target extractor plus the entity registry.

    `registry` maps entity_id -> config entry id; anything missing from it is
    an entity we do not own.
    """
    from samsung_frame_art_v2 import media_player as mp

    selected = SimpleNamespace(
        referenced=set(referenced), indirectly_referenced=set(indirect)
    )
    reg = MagicMock()
    reg.async_get.side_effect = lambda entity_id: (
        MagicMock(config_entry_id=(registry or {})[entity_id])
        if entity_id in (registry or {})
        else None
    )
    with patch.object(mp, "_async_selected_entities", return_value=selected):
        with patch.object(mp.er, "async_get", return_value=reg):
            yield


# =========================================================================
# D2 — media_player state mapping
# =========================================================================


class TestD2StateMapping:
    """The state table locked in context-shared.md."""

    @pytest.mark.parametrize(
        ("power_state", "expected"),
        [
            (TVPowerState.ON, MediaPlayerState.ON),
            (TVPowerState.ART_MODE, MediaPlayerState.IDLE),
            (TVPowerState.STANDBY, MediaPlayerState.IDLE),
            (TVPowerState.OFF, MediaPlayerState.OFF),
        ],
    )
    def test_state_table(self, power_state, expected) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, power_state)
        player = _player(coordinator)

        assert player.state is expected
        assert player.assumed_state is False

    def test_art_mode_is_idle_with_art_mode_active_attribute(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)
        player = _player(coordinator)

        assert player.state is MediaPlayerState.IDLE
        assert player.extra_state_attributes["art_mode_active"] is True
        assert player.extra_state_attributes["panel_state"] == "art"

    def test_standby_is_idle_with_unknown_panel(self) -> None:
        """STANDBY means off-or-art: idle, and we say the panel is unknown."""
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.STANDBY)
        player = _player(coordinator)

        assert player.state is MediaPlayerState.IDLE
        assert player.extra_state_attributes["panel_state"] == "unknown"
        assert player.extra_state_attributes["art_mode_active"] is False

    def test_unknown_keeps_last_known_state_and_assumes(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.ON)
        player = _player(coordinator)
        assert player.state is MediaPlayerState.ON

        _force(coordinator, TVPowerState.UNKNOWN)

        assert player.state is MediaPlayerState.ON
        assert player.assumed_state is True

    def test_unknown_without_any_prior_truth_is_none(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.UNKNOWN)
        player = _player(coordinator)

        assert player.state is None
        assert player.assumed_state is True

    def test_never_reports_removed_standby_state(self) -> None:
        """MediaPlayerState.STANDBY was removed in HA 2026.8."""
        coordinator = _build_coordinator()
        removed = getattr(MediaPlayerState, "STANDBY", object())
        for power_state in TVPowerState:
            _force(coordinator, power_state)
            player = _player(coordinator)
            assert player.state is not removed

    def test_attributes_expose_the_power_truth(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.ON)
        coordinator.data = coordinator._build_data(local_data_stale=True)
        player = _player(coordinator)

        attrs = player.extra_state_attributes
        assert attrs["power_source_of_truth"] in (
            "smartthings",
            "websocket",
            "cached",
        )
        assert attrs["local_data_stale"] is True
        assert attrs["pending_command"] is None
        assert attrs["panel_state"] == "on"

    def test_pending_command_is_published(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.POWERING_ON)
        player = _player(coordinator)

        assert player.extra_state_attributes["pending_command"] == "power_on"


# =========================================================================
# P#5 — explicit toggle override
# =========================================================================


class TestToggleOverride:
    """Toggle must never wake a lit panel at 3am."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "power_state",
        [TVPowerState.ON, TVPowerState.ART_MODE, TVPowerState.STANDBY],
    )
    async def test_lit_or_ambiguous_panels_turn_off(self, power_state) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, power_state)
        coordinator.async_power_on = AsyncMock()
        coordinator.async_power_off = AsyncMock()
        player = _player(coordinator)

        await player.async_toggle()

        coordinator.async_power_on.assert_not_awaited()
        coordinator.async_power_off.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_confirmed_dark_turns_on(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.OFF)
        coordinator.async_power_on = AsyncMock()
        coordinator.async_power_off = AsyncMock()
        player = _player(coordinator)

        await player.async_toggle()

        coordinator.async_power_on.assert_awaited_once()
        coordinator.async_power_off.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unknown_follows_the_last_known_state(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.OFF)
        coordinator.async_power_on = AsyncMock()
        coordinator.async_power_off = AsyncMock()
        player = _player(coordinator)
        assert player.state is MediaPlayerState.OFF

        _force(coordinator, TVPowerState.UNKNOWN)
        await player.async_toggle()

        coordinator.async_power_on.assert_awaited_once()


# =========================================================================
# D3 — availability matrix
# =========================================================================


def _bases():
    from samsung_frame_art_v2.entity import FrameTVArtEntity, FrameTVEntity

    class _Plain(FrameTVEntity):
        pass

    class _Art(FrameTVArtEntity):
        pass

    return _Plain, _Art


class TestAvailabilityMatrix:
    """P#2/P#7/D3 — local WS loss must not hide cloud-backed entities."""

    def _entities(self, coordinator):
        plain_cls, art_cls = _bases()
        entry = coordinator.entry
        return plain_cls(coordinator, entry, "plain"), art_cls(
            coordinator, entry, "art"
        )

    def test_cloud_ok_ws_down(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        coordinator.last_update_success = False
        coordinator._ws_manager.is_connected = False
        plain, art = self._entities(coordinator)

        assert plain.available is True
        assert art.available is False

    def test_cloud_down_ws_down(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_enabled = False
        coordinator.last_update_success = False
        coordinator._ws_manager.is_connected = False
        plain, art = self._entities(coordinator)

        assert plain.available is False
        assert art.available is False

    def test_cloud_down_ws_up(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_enabled = False
        coordinator.last_update_success = True
        coordinator._ws_manager.is_connected = True
        plain, art = self._entities(coordinator)

        assert plain.available is True
        assert art.available is True

    def test_media_player_stays_available_without_local_session(self) -> None:
        """P#2: an unavailable entity is silently skipped by service calls.

        Note what this pins, since it is stronger than it looks (C6): with
        SmartThings configured, `smartthings_enabled` is a constructor-time
        constant that nothing ever mutates, so the first operand of
        `FrameTVEntity.available` is permanently True and the entity can
        never go unavailable — not for a failed poll, and not for a sustained
        cloud outage either. That is deliberate, and the CHANGELOG entry that
        promised an unavailable-after-3-failures behaviour was amended to
        match the code rather than the code being changed to match it.
        """
        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        coordinator.last_update_success = False
        player = _player(coordinator)

        assert player.available is True

    def test_source_select_is_not_gated_on_power(self) -> None:
        from samsung_frame_art_v2.select import FrameTVSourceSelect

        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        coordinator.last_update_success = False
        _force(coordinator, TVPowerState.OFF)

        assert FrameTVSourceSelect(coordinator, coordinator.entry).available is True

    def test_art_mode_switch_is_available_while_the_ws_is_down(self) -> None:
        """The old gate hid the toggle exactly when art mode was on."""
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        coordinator._art_mode_supported = True
        coordinator._ws_manager.is_connected = False
        _force(coordinator, TVPowerState.ART_MODE)

        assert FrameTVArtModeSwitch(coordinator, coordinator.entry).available is True


# =========================================================================
# P#17 — entity naming
# =========================================================================


class TestEntityNaming:
    def test_every_entity_has_entity_name_and_translation_key(self) -> None:
        from samsung_frame_art_v2 import binary_sensor, button, number, select
        from samsung_frame_art_v2 import sensor as sensor_mod
        from samsung_frame_art_v2 import switch

        coordinator = _build_coordinator()
        entry = coordinator.entry
        entities = [
            *[cls(coordinator, entry) for cls in (
                select.FrameTVSourceSelect,
                select.FrameTVArtworkSelect,
                select.FrameTVMatteTypeSelect,
                select.FrameTVMatteColorSelect,
                select.FrameTVPhotoFilterSelect,
                select.FrameTVMotionSensitivitySelect,
                sensor_mod.FrameTVStateSensor,
                sensor_mod.FrameTVArtModeSensor,
                sensor_mod.FrameTVCurrentArtworkSensor,
                sensor_mod.FrameTVArtworkCountSensor,
                sensor_mod.FrameTVCurrentSourceSensor,
                sensor_mod.FrameTVAmbientLightSensor,
                sensor_mod.FrameTVConnectionStatusSensor,
                sensor_mod.FrameTVLastUpdateSensor,
                sensor_mod.FrameTVErrorCountSensor,
                sensor_mod.FrameTVUpdateDurationSensor,
                binary_sensor.FrameTVArtModeActiveSensor,
                binary_sensor.FrameTVMotionSensor,
                switch.FrameTVArtModeSwitch,
                switch.FrameTVSlideshowSwitch,
                number.FrameTVBrightnessNumber,
                button.FrameTVRandomArtworkButton,
            )],
        ]

        for entity in entities:
            assert entity._attr_has_entity_name is True, type(entity)
            assert entity.translation_key, type(entity)
            # Names come from strings.json now, never hand-concatenated.
            # `_attr_name` must stay UNSET: setting it (even to None)
            # short-circuits Entity._name_internal() before the translation
            # key is consulted.
            assert not hasattr(entity, "_attr_name"), type(entity)

    def test_unique_ids_are_rooted_on_the_smartthings_device_id(self) -> None:
        """Task 6 (D4/P#4) re-rooted identity off the IP.

        Only the PREFIX moved: the `_state` half doubles as the translation
        key and as what `async_migrate_entry` rewrites against.
        """
        from samsung_frame_art_v2.sensor import FrameTVStateSensor

        coordinator = _build_coordinator()
        sensor = FrameTVStateSensor(coordinator, coordinator.entry)

        assert sensor.unique_id == "device-1_state"

    def test_media_player_takes_the_device_name(self) -> None:
        coordinator = _build_coordinator()
        player = _player(coordinator)

        assert player._attr_has_entity_name is True
        assert player.name is None


# =========================================================================
# P#8/P#9 — error typing
# =========================================================================


class TestErrorSurfacing:
    def test_frame_tv_error_is_a_home_assistant_error(self) -> None:
        assert issubclass(FrameTVError, HomeAssistantError)
        assert issubclass(CommandError, HomeAssistantError)

    @pytest.mark.asyncio
    async def test_switch_wraps_command_error(self) -> None:
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        coordinator.async_set_art_mode = AsyncMock(
            side_effect=CommandError("nope", command="art")
        )
        switch = FrameTVArtModeSwitch(coordinator, coordinator.entry)
        switch.async_write_ha_state = MagicMock()

        with pytest.raises(HomeAssistantError):
            await switch.async_turn_on()

    @pytest.mark.asyncio
    async def test_number_wraps_command_error(self) -> None:
        from samsung_frame_art_v2.number import FrameTVBrightnessNumber

        coordinator = _build_coordinator()
        coordinator.async_set_art_brightness = AsyncMock(
            side_effect=CommandError("nope", command="brightness")
        )
        number = FrameTVBrightnessNumber(coordinator, coordinator.entry)

        with pytest.raises(HomeAssistantError):
            await number.async_set_native_value(50)

    @pytest.mark.asyncio
    async def test_button_wraps_command_error(self) -> None:
        from samsung_frame_art_v2.button import FrameTVButton

        coordinator = _build_coordinator()
        action = AsyncMock(side_effect=CommandError("nope", command="press"))
        button = FrameTVButton(
            coordinator, coordinator.entry, "power_on", "mdi:power", action
        )

        with pytest.raises(HomeAssistantError):
            await button.async_press()

    @pytest.mark.asyncio
    async def test_random_artwork_button_wraps_command_error(self) -> None:
        from samsung_frame_art_v2.button import FrameTVRandomArtworkButton

        coordinator = _build_coordinator()
        coordinator.async_select_random_artwork = AsyncMock(
            side_effect=CommandError("nope", command="random")
        )
        button = FrameTVRandomArtworkButton(coordinator, coordinator.entry)

        with pytest.raises(HomeAssistantError):
            await button.async_press()


# =========================================================================
# P#10 — service targeting
# =========================================================================


class TestServiceTargeting:
    def _two_tvs(self):
        hass = _build_hass()
        entry_a = _build_entry("entry-a", "192.168.1.100")
        entry_b = _build_entry("entry-b", "192.168.1.101")
        coord_a = _build_coordinator(entry_a, hass)
        coord_b = _build_coordinator(entry_b, hass)
        hass.data = {DOMAIN: {"entry-a": coord_a, "entry-b": coord_b}}
        return hass, coord_a, coord_b

    def test_entity_id_selects_the_right_tv(self) -> None:
        from samsung_frame_art_v2 import media_player as mp

        hass, _coord_a, coord_b = self._two_tvs()

        with _targets(
            referenced=["media_player.bedroom_tv"],
            registry={"media_player.bedroom_tv": "entry-b"},
        ):
            resolved = mp._resolve_coordinators(
                hass, _call(entity_id=["media_player.bedroom_tv"])
            )

        assert resolved == [coord_b]

    def test_area_target_selects_the_right_tv(self) -> None:
        """Area/floor/label targets arrive as indirectly referenced entities."""
        from samsung_frame_art_v2 import media_player as mp

        hass, _coord_a, coord_b = self._two_tvs()

        with _targets(
            indirect=["media_player.bedroom_tv", "light.bedroom_lamp"],
            registry={"media_player.bedroom_tv": "entry-b"},
        ):
            resolved = mp._resolve_coordinators(hass, _call(area_id="bedroom"))

        assert resolved == [coord_b]

    def test_target_that_matches_no_tv_is_a_validation_error(self) -> None:
        """Never fall back to "the only TV" when a target was given."""
        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        coordinator = _build_coordinator(hass=hass)
        hass.data = {DOMAIN: {"entry-1": coordinator}}

        with _targets(indirect=["light.kitchen"], registry={}):
            with pytest.raises(ServiceValidationError):
                mp._resolve_coordinators(hass, _call(area_id="kitchen"))

    @pytest.mark.parametrize(
        "target",
        [
            {"entity_id": "media_player.living_room_tv"},
            {"entity_id": ["media_player.a", "media_player.b"]},
            {"device_id": "abc123"},
            {"area_id": "living_room"},
            {"floor_id": "ground_floor"},
            {"label_id": "frames"},
        ],
    )
    def test_schemas_accept_every_target_key(self, target) -> None:
        """HA merges `target:` into the service data before validation.

        A schema that only knew entity_id/device_id rejected an area, floor
        or label target with a raw voluptuous error before the handler ever
        ran.
        """
        from samsung_frame_art_v2 import media_player as mp

        payloads = {
            "upload_image": {"file_path": "/media/a.jpg"},
            "select_artwork": {"content_id": "MY_F0001"},
            "delete_artwork": {"content_id": "MY_F0001"},
            "set_matte": {"content_id": "MY_F0001", "matte_type": "modern"},
            "set_slideshow": {},
            "select_source": {"source": "HDMI 1"},
            "launch_app": {"app": "Netflix"},
            "send_key": {"key": "KEY_MUTE"},
            "random_artwork": {},
            "set_favorite": {"content_id": "MY_F0001", "is_favorite": True},
            "set_brightness": {"brightness": 40},
            "set_motion_sensitivity": {"sensitivity": "low"},
        }
        for service, (schema, _handler) in mp.SERVICE_DEFINITIONS.items():
            validated = schema({**payloads[service], **target})
            for key in target:
                assert key in validated, (service, key)

    def test_legacy_entry_id_still_selects(self) -> None:
        from samsung_frame_art_v2 import media_player as mp

        hass, coord_a, _coord_b = self._two_tvs()

        assert mp._resolve_coordinators(hass, _call(entry_id="entry-a")) == [
            coord_a
        ]

    def test_two_tvs_and_no_target_is_a_validation_error(self) -> None:
        from samsung_frame_art_v2 import media_player as mp

        hass, _coord_a, _coord_b = self._two_tvs()

        with pytest.raises(ServiceValidationError):
            mp._resolve_coordinators(hass, _call())

    def test_single_tv_and_no_target_still_works(self) -> None:
        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        coordinator = _build_coordinator(hass=hass)
        hass.data = {DOMAIN: {"entry-1": coordinator}}

        assert mp._resolve_coordinators(hass, _call()) == [coordinator]

    def test_unknown_entity_target_is_a_validation_error(self) -> None:
        from samsung_frame_art_v2 import media_player as mp

        hass, _a, _b = self._two_tvs()

        with _targets(referenced=["light.kitchen"], registry={}):
            with pytest.raises(ServiceValidationError):
                mp._resolve_coordinators(hass, _call(entity_id=["light.kitchen"]))

    def test_no_tv_configured_is_a_validation_error(self) -> None:
        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        hass.data = {DOMAIN: {}}

        with pytest.raises(ServiceValidationError):
            mp._resolve_coordinators(hass, _call())

    def test_every_service_is_registered_with_a_schema(self) -> None:
        from samsung_frame_art_v2 import media_player as mp

        assert len(mp.SERVICE_DEFINITIONS) == 12
        for name, (schema, handler) in mp.SERVICE_DEFINITIONS.items():
            assert schema is not None, name
            assert callable(handler), name

    @pytest.mark.asyncio
    async def test_service_runs_against_the_targeted_coordinator(self) -> None:
        from homeassistant.core import ServiceCall

        from samsung_frame_art_v2 import media_player as mp

        hass, coord_a, coord_b = self._two_tvs()
        coord_a.async_select_artwork = AsyncMock()
        coord_b.async_select_artwork = AsyncMock()

        call = MagicMock(spec=ServiceCall)
        call.data = {"content_id": "MY_F0001", "entry_id": "entry-b"}
        call.service = "select_artwork"

        await mp._async_service_dispatch(hass, "select_artwork", call)

        coord_a.async_select_artwork.assert_not_awaited()
        coord_b.async_select_artwork.assert_awaited_once_with("MY_F0001")

    @pytest.mark.asyncio
    async def test_infrastructure_failure_is_a_home_assistant_error(self) -> None:
        """P#9 — connection failures are not user-input validation errors."""
        from homeassistant.core import ServiceCall

        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        coordinator = _build_coordinator(hass=hass)
        hass.data = {DOMAIN: {"entry-1": coordinator}}
        coordinator.async_select_artwork = AsyncMock(
            side_effect=CommandError("TV unreachable", command="select_artwork")
        )

        call = MagicMock(spec=ServiceCall)
        call.data = {"content_id": "MY_F0001"}
        call.service = "select_artwork"

        with pytest.raises(HomeAssistantError) as err:
            await mp._async_service_dispatch(hass, "select_artwork", call)
        assert not isinstance(err.value, ServiceValidationError)

    @pytest.mark.asyncio
    async def test_unknown_app_is_a_validation_error(self) -> None:
        from homeassistant.core import ServiceCall

        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        coordinator = _build_coordinator(hass=hass)
        coordinator.async_launch_app = AsyncMock()
        hass.data = {DOMAIN: {"entry-1": coordinator}}

        call = MagicMock(spec=ServiceCall)
        call.data = {"app": "NotAnApp"}
        call.service = "launch_app"

        with pytest.raises(ServiceValidationError):
            await mp._async_service_dispatch(hass, "launch_app", call)


# =========================================================================
# P#28 — send_key KEY_POWER feeds the state machine
# =========================================================================


class TestSendKeyPower:
    @pytest.mark.asyncio
    async def test_key_power_while_on_enters_art_mode(self) -> None:
        from homeassistant.core import ServiceCall

        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        coordinator = _build_coordinator(hass=hass)
        hass.data = {DOMAIN: {"entry-1": coordinator}}
        _force(coordinator, TVPowerState.ON)
        coordinator.async_send_key = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        call = MagicMock(spec=ServiceCall)
        call.data = {"key": "KEY_POWER"}
        call.service = "send_key"

        await mp._async_service_dispatch(hass, "send_key", call)

        coordinator.async_send_key.assert_awaited_once_with("KEY_POWER")
        assert coordinator._state_machine.state is TVPowerState.ENTERING_ART_MODE
        # Resolve the transition now, not a poll interval later.
        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_key_power_in_art_mode_powers_off(self) -> None:
        from homeassistant.core import ServiceCall

        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        coordinator = _build_coordinator(hass=hass)
        hass.data = {DOMAIN: {"entry-1": coordinator}}
        _force(coordinator, TVPowerState.ART_MODE)
        coordinator.async_send_key = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        call = MagicMock(spec=ServiceCall)
        call.data = {"key": "power"}
        call.service = "send_key"

        await mp._async_service_dispatch(hass, "send_key", call)

        coordinator.async_send_key.assert_awaited_once_with("KEY_POWER")
        assert coordinator._state_machine.state is TVPowerState.POWERING_OFF
        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ordinary_keys_do_not_touch_the_state_machine(self) -> None:
        from homeassistant.core import ServiceCall

        from samsung_frame_art_v2 import media_player as mp

        hass = _build_hass()
        coordinator = _build_coordinator(hass=hass)
        hass.data = {DOMAIN: {"entry-1": coordinator}}
        _force(coordinator, TVPowerState.ON)
        coordinator.async_send_key = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        call = MagicMock(spec=ServiceCall)
        call.data = {"key": "VOLUP"}
        call.service = "send_key"

        await mp._async_service_dispatch(hass, "send_key", call)

        coordinator.async_send_key.assert_awaited_once_with("KEY_VOLUP")
        assert coordinator._state_machine.state is TVPowerState.ON
        coordinator.async_request_refresh.assert_not_awaited()


# =========================================================================
# P#18-20 — volume
# =========================================================================


class TestVolume:
    @pytest.mark.asyncio
    async def test_volume_step_fallback_is_capped(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_enabled = False
        coordinator._volume_level = 0
        coordinator.async_send_key = AsyncMock()
        player = _player(coordinator)

        await player.async_set_volume_level(0.5)

        assert coordinator.async_send_key.await_count == 5

    @pytest.mark.asyncio
    async def test_volume_up_wraps_command_error(self) -> None:
        coordinator = _build_coordinator()
        coordinator.async_send_key = AsyncMock(
            side_effect=CommandError("no session", command="KEY_VOLUP")
        )
        player = _player(coordinator)

        with pytest.raises(HomeAssistantError):
            await player.async_volume_up()

    def test_mute_is_none_until_observed(self) -> None:
        coordinator = _build_coordinator()
        player = _player(coordinator)

        assert player.is_volume_muted is None

        coordinator._is_muted = True
        assert player.is_volume_muted is True


# =========================================================================
# P#21-26 — platform metadata
# =========================================================================


class TestSelectGuards:
    def test_current_option_outside_options_is_none(self) -> None:
        from samsung_frame_art_v2.select import FrameTVPhotoFilterSelect

        coordinator = _build_coordinator()
        coordinator._current_artwork = {"content_id": "x", "filter_id": "unheard_of"}
        select = FrameTVPhotoFilterSelect(coordinator, coordinator.entry)

        assert select.current_option is None

    def test_matte_type_outside_options_is_none(self) -> None:
        from samsung_frame_art_v2.select import FrameTVMatteTypeSelect

        coordinator = _build_coordinator()
        coordinator._current_artwork = {"content_id": "x", "matte_id": "weird_polar"}
        select = FrameTVMatteTypeSelect(coordinator, coordinator.entry)

        assert select.current_option is None

    def test_source_option_outside_options_is_none(self) -> None:
        from samsung_frame_art_v2.select import FrameTVSourceSelect

        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        coordinator._st_input_source = "HDMI9"
        select = FrameTVSourceSelect(coordinator, coordinator.entry)

        assert select.current_option is None


class TestSensorMetadata:
    def test_art_mode_status_sensor_reports_unknown_not_unavailable(self) -> None:
        """The coordinator's UNAVAILABLE is "we cannot say", not a dead entity.

        Publishing the literal string "unavailable" on an entity that IS
        available reads as broken, so the sensor renders it as "unknown".
        """
        from samsung_frame_art_v2.sensor import FrameTVArtModeSensor

        coordinator = _build_coordinator()
        sensor = FrameTVArtModeSensor(coordinator, coordinator.entry)

        assert sensor.device_class is SensorDeviceClass.ENUM
        assert set(sensor.options) == {"on", "off", "unknown"}
        assert "unavailable" not in sensor.options

        for power_state in (
            TVPowerState.STANDBY,
            TVPowerState.OFF,
            TVPowerState.UNKNOWN,
        ):
            _force(coordinator, power_state)
            assert coordinator.art_mode_status is ArtModeStatus.UNAVAILABLE
            assert sensor.native_value == "unknown"
            assert sensor.native_value in sensor.options

        _force(coordinator, TVPowerState.ART_MODE)
        assert sensor.native_value == "on"
        _force(coordinator, TVPowerState.ON)
        assert sensor.native_value == "off"

    def test_state_sensor_is_an_enum_over_tv_states(self) -> None:
        from samsung_frame_art_v2.sensor import FrameTVStateSensor

        coordinator = _build_coordinator()
        sensor = FrameTVStateSensor(coordinator, coordinator.entry)

        assert sensor.device_class is SensorDeviceClass.ENUM
        assert set(sensor.options) == {s.value for s in TVState}
        for power_state in TVPowerState:
            _force(coordinator, power_state)
            assert sensor.native_value in sensor.options

    def test_connection_status_sensor_is_an_enum(self) -> None:
        from samsung_frame_art_v2.sensor import FrameTVConnectionStatusSensor

        coordinator = _build_coordinator()
        sensor = FrameTVConnectionStatusSensor(coordinator, coordinator.entry)

        assert sensor.device_class is SensorDeviceClass.ENUM
        assert sensor.native_value in sensor.options

    def test_primary_state_sensors_are_not_diagnostic(self) -> None:
        from samsung_frame_art_v2.binary_sensor import FrameTVArtModeActiveSensor
        from samsung_frame_art_v2.sensor import (
            FrameTVCurrentArtworkSensor,
            FrameTVCurrentSourceSensor,
        )

        coordinator = _build_coordinator()
        for cls in (
            FrameTVCurrentArtworkSensor,
            FrameTVCurrentSourceSensor,
            FrameTVArtModeActiveSensor,
        ):
            assert cls(coordinator, coordinator.entry).entity_category is None, cls

    def test_update_interval_sensor_has_no_measurement_class(self) -> None:
        from samsung_frame_art_v2.sensor import FrameTVUpdateDurationSensor

        coordinator = _build_coordinator()
        sensor = FrameTVUpdateDurationSensor(coordinator, coordinator.entry)

        assert sensor.state_class is not SensorStateClass.MEASUREMENT
        assert sensor.entity_category is EntityCategory.DIAGNOSTIC

    def test_connection_sensor_does_not_leak_the_host(self) -> None:
        from samsung_frame_art_v2.sensor import FrameTVConnectionStatusSensor

        coordinator = _build_coordinator()
        sensor = FrameTVConnectionStatusSensor(coordinator, coordinator.entry)

        assert "host" not in sensor.extra_state_attributes


class TestBinarySensorMetadata:
    def test_art_mode_active_is_a_running_class(self) -> None:
        from homeassistant.components.binary_sensor import BinarySensorDeviceClass

        from samsung_frame_art_v2.binary_sensor import FrameTVArtModeActiveSensor

        coordinator = _build_coordinator()
        sensor = FrameTVArtModeActiveSensor(coordinator, coordinator.entry)

        assert sensor.device_class is BinarySensorDeviceClass.RUNNING

    def test_motion_sensor_is_deliberately_not_a_motion_class(self) -> None:
        from samsung_frame_art_v2.binary_sensor import FrameTVMotionSensor

        coordinator = _build_coordinator()
        sensor = FrameTVMotionSensor(coordinator, coordinator.entry)

        assert sensor.device_class is None


class TestNumberMetadata:
    def test_brightness_is_a_config_percentage(self) -> None:
        from homeassistant.const import PERCENTAGE

        from samsung_frame_art_v2.number import FrameTVBrightnessNumber

        coordinator = _build_coordinator()
        number = FrameTVBrightnessNumber(coordinator, coordinator.entry)

        assert number.entity_category is EntityCategory.CONFIG
        assert number.native_unit_of_measurement == PERCENTAGE

    def test_brightness_is_unavailable_without_a_reading(self) -> None:
        from samsung_frame_art_v2.number import FrameTVBrightnessNumber

        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        coordinator._ws_manager.is_connected = True
        coordinator._art_brightness = None
        number = FrameTVBrightnessNumber(coordinator, coordinator.entry)

        assert number.available is False

        coordinator._art_brightness = 40
        assert number.available is True


class TestSwitchBehaviour:
    @pytest.mark.asyncio
    async def test_slideshow_uses_the_shared_defaults(self) -> None:
        from samsung_frame_art_v2.const import (
            DEFAULT_SLIDESHOW_CATEGORY,
            DEFAULT_SLIDESHOW_DURATION,
            DEFAULT_SLIDESHOW_SHUFFLE,
        )
        from samsung_frame_art_v2.switch import FrameTVSlideshowSwitch

        coordinator = _build_coordinator()
        coordinator.async_set_slideshow = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()
        switch = FrameTVSlideshowSwitch(coordinator, coordinator.entry)
        switch.async_write_ha_state = MagicMock()

        await switch.async_turn_on()

        coordinator.async_set_slideshow.assert_awaited_once_with(
            duration=DEFAULT_SLIDESHOW_DURATION,
            shuffle=DEFAULT_SLIDESHOW_SHUFFLE,
            category=DEFAULT_SLIDESHOW_CATEGORY,
        )

    @pytest.mark.asyncio
    async def test_toggle_is_optimistic_and_refreshes(self) -> None:
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        coordinator.async_set_art_mode = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()
        _force(coordinator, TVPowerState.ON)
        switch = FrameTVArtModeSwitch(coordinator, coordinator.entry)
        switch.async_write_ha_state = MagicMock()

        assert switch.is_on is False
        await switch.async_turn_on()

        assert switch.is_on is True  # optimistic, before the next poll
        switch.async_write_ha_state.assert_called()
        coordinator.async_request_refresh.assert_awaited_once()

        # The next coordinator update drops the optimistic value.
        switch._handle_coordinator_update()
        assert switch.is_on is False

    def test_slideshow_switch_is_config_category(self) -> None:
        from samsung_frame_art_v2.switch import FrameTVSlideshowSwitch

        coordinator = _build_coordinator()
        switch = FrameTVSlideshowSwitch(coordinator, coordinator.entry)

        assert switch.entity_category is EntityCategory.CONFIG


# =========================================================================
# P#27 — device triggers
# =========================================================================


class TestDeviceTriggers:
    def test_trigger_types_are_ordered(self) -> None:
        from samsung_frame_art_v2 import device_trigger

        assert isinstance(device_trigger.TRIGGER_TYPES, tuple)
        assert list(device_trigger.TRIGGER_TYPES) == list(
            device_trigger.TRIGGER_TYPES
        )
        assert len(set(device_trigger.TRIGGER_TYPES)) == len(
            device_trigger.TRIGGER_TYPES
        )

    @pytest.mark.asyncio
    async def test_capabilities_declare_an_extra_fields_schema(self) -> None:
        import voluptuous as vol

        from samsung_frame_art_v2 import device_trigger

        capabilities = await device_trigger.async_get_trigger_capabilities(
            MagicMock(), {}
        )

        assert "extra_fields" in capabilities
        assert isinstance(capabilities["extra_fields"], vol.Schema)


# =========================================================================
# P#11 — diagnostics
# =========================================================================


class TestDiagnostics:
    @pytest.mark.asyncio
    async def test_diagnostics_are_redacted_and_summarised(self) -> None:
        from samsung_frame_art_v2 import diagnostics as diag

        hass = _build_hass()
        entry = _build_entry()
        coordinator = _build_coordinator(entry, hass)
        coordinator._note_artwork_list(
            [{"content_id": "MY_F0001", "file_name": "kids_at_the_beach.jpg"}]
        )
        coordinator._ws_manager.get_stats = MagicMock(
            return_value={"host": "192.168.1.100", "connected": False}
        )
        hass.data = {DOMAIN: {entry.entry_id: coordinator}}

        payload = await diag.async_get_config_entry_diagnostics(hass, entry)
        dumped = repr(payload)

        assert "192.168.1.100" not in dumped
        assert "kids_at_the_beach.jpg" not in dumped
        assert "MY_F0001" not in dumped
        assert payload["art_mode"]["artwork_count"] == 1
        assert "coordinator" in payload

    @pytest.mark.asyncio
    async def test_diagnostics_use_public_attributes_only(self) -> None:
        from samsung_frame_art_v2 import diagnostics as diag

        hass = _build_hass()
        entry = _build_entry()
        coordinator = _build_coordinator(entry, hass)
        hass.data = {DOMAIN: {entry.entry_id: coordinator}}

        payload = await diag.async_get_config_entry_diagnostics(hass, entry)

        assert payload["connection"]["port"] == 8002
        assert "smartthings_source_map" not in payload["sources"]

    def test_to_redact_covers_the_identifiers_the_stats_dicts_leak(self) -> None:
        from samsung_frame_art_v2.diagnostics import TO_REDACT

        for key in ("device_id", "deviceId", "mac", "wifiMac", "ip", "ssid",
                    "serial", "host"):
            assert key in TO_REDACT


# =========================================================================
# Service lifecycle across two config entries
# =========================================================================


class TestServiceLifecycle:
    @pytest.mark.asyncio
    async def test_unloading_one_of_two_entries_keeps_the_services(self) -> None:
        """Services are shared: they only go when the last TV goes."""
        from samsung_frame_art_v2 import async_unload_entry
        from samsung_frame_art_v2.media_player import SERVICE_DEFINITIONS

        hass = _build_hass()
        entry_a = _build_entry("entry-a", "192.168.1.100")
        entry_b = _build_entry("entry-b", "192.168.1.101")
        coord_a = _build_coordinator(entry_a, hass)
        coord_b = _build_coordinator(entry_b, hass)
        coord_a.async_shutdown = AsyncMock()
        coord_b.async_shutdown = AsyncMock()
        hass.data = {DOMAIN: {"entry-a": coord_a, "entry-b": coord_b}}
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        hass.services.async_remove = MagicMock()

        assert await async_unload_entry(hass, entry_a) is True
        hass.services.async_remove.assert_not_called()
        assert set(hass.data[DOMAIN]) == {"entry-b"}

        assert await async_unload_entry(hass, entry_b) is True
        assert hass.services.async_remove.call_count == len(SERVICE_DEFINITIONS)

    @pytest.mark.asyncio
    async def test_unload_of_a_never_set_up_entry_removes_nothing(self) -> None:
        """A setup that died early never registered the services."""
        from samsung_frame_art_v2 import async_unload_entry

        hass = _build_hass()
        hass.data = {}
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        hass.services.async_remove = MagicMock()

        assert await async_unload_entry(hass, _build_entry()) is True

        hass.services.async_remove.assert_not_called()


# =========================================================================
# Phase 3 — C5 + C8 + C9 (2026-08-22 review, fixed 2026-08-23)
# =========================================================================


class TestArtModeSwitchColdStart:
    """C5 — the switch was hidden for the exact scenario it exists for.

    `art_mode_supported` has one writer in the whole integration:
    `_on_connection_change(connected=True)`. It is never persisted and never
    derived from cloud or model data, so it is False from process start until
    the first successful WebSocket connect of the current runtime — and on a
    panel showing art, that connect can never happen, because the panel drops
    inbound traffic. The class docstring says availability deliberately does
    NOT require the local WebSocket; the gate made it require exactly that.
    """

    def test_switch_is_available_before_the_first_ws_connect(self) -> None:
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        # Cold start: nothing has ever connected this runtime.
        assert coordinator.art_mode_supported is False
        _force(coordinator, TVPowerState.ART_MODE)

        switch = FrameTVArtModeSwitch(coordinator, coordinator.entry)

        assert switch.available is True

    def test_motion_sensor_still_follows_the_local_session(self) -> None:
        """The motion sensor's gate was redundant, not load-bearing.

        It is a `FrameTVArtEntity`, so it is already gated on the live art
        session — the data it reports comes from there.
        """
        from samsung_frame_art_v2.binary_sensor import FrameTVMotionSensor

        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        _force(coordinator, TVPowerState.ART_MODE)
        sensor = FrameTVMotionSensor(coordinator, coordinator.entry)

        coordinator._ws_manager.is_connected = False
        assert sensor.available is False

        coordinator._ws_manager.is_connected = True
        assert sensor.available is True


class TestOptimisticStateDuringTransitions:
    """C8 — the refresh `turn_on` itself schedules wiped the optimistic value.

    `async_turn_on` awaits `async_request_refresh()` immediately and the
    default debouncer is immediate, so that refresh can land before the TV
    has finished switching (Frames take ~2-5s). During ENTERING_ART_MODE the
    reported state is the previous stable ON, so `art_mode_status` reads OFF
    and the switch snapped back mid-transition. The chained hazard is what
    matters: during the blip `_art_mode_toggle_needed(True)` passes again, so
    a second tap sends another KEY_POWER — which darkens a panel that has
    just entered art.
    """

    def test_optimistic_value_survives_its_own_pending_command(self) -> None:
        from samsung_frame_art_v2.core.state_machine import StateEvent
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.ON)
        switch = FrameTVArtModeSwitch(coordinator, coordinator.entry)
        switch.async_write_ha_state = MagicMock()

        switch._set_optimistic(True)
        coordinator._state_machine.process_event(StateEvent.CMD_ENTER_ART_MODE)
        assert coordinator.pending_command == "enter_art_mode"

        # A refresh that carried no art evidence at all.
        switch._handle_coordinator_update()

        assert switch.is_on is True

    def test_optimistic_value_clears_once_the_transition_resolves(self) -> None:
        from samsung_frame_art_v2.core.state_machine import StateEvent
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.ON)
        switch = FrameTVArtModeSwitch(coordinator, coordinator.entry)
        switch.async_write_ha_state = MagicMock()

        switch._set_optimistic(True)
        coordinator._state_machine.process_event(StateEvent.CMD_ENTER_ART_MODE)
        switch._handle_coordinator_update()
        assert switch.is_on is True

        # The TV answered: transition resolved, real evidence now available.
        _force(coordinator, TVPowerState.ART_MODE)
        switch._handle_coordinator_update()

        assert switch._optimistic_state is None
        assert switch.is_on is True  # now from the coordinator, not optimism

    def test_opposite_pending_command_does_not_protect_the_value(self) -> None:
        """Only the direction the user asked for is worth holding."""
        from samsung_frame_art_v2.core.state_machine import StateEvent
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.ART_MODE)
        switch = FrameTVArtModeSwitch(coordinator, coordinator.entry)
        switch.async_write_ha_state = MagicMock()

        switch._set_optimistic(True)
        coordinator._state_machine.process_event(StateEvent.CMD_EXIT_ART_MODE)

        switch._handle_coordinator_update()

        assert switch._optimistic_state is None


class TestSilentArtModeRefusal:
    """C9 — a refused command reported success and flipped the switch.

    `async_set_art_mode` is a documented silent no-op whenever
    `_art_mode_toggle_needed` refuses (any non-WS-confirmed panel: STANDBY,
    OFF, UNKNOWN), because KEY_POWER at a dark panel would wake it. The
    switch could not tell "sent" from "refused", so a refused enable still
    wrote `is_on=True`, and the enter/exit buttons completed cleanly —
    recording success in an automation trace for an action that did nothing.
    """

    @pytest.mark.asyncio
    async def test_refused_toggle_reports_refusal(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.STANDBY)

        assert await coordinator.async_set_art_mode(True) is False

    @pytest.mark.asyncio
    async def test_dispatched_toggle_reports_success(self) -> None:
        coordinator = _build_coordinator()
        _force(coordinator, TVPowerState.ON)
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)

        assert await coordinator.async_set_art_mode(True) is True

    @pytest.mark.asyncio
    async def test_switch_does_not_flip_on_a_refusal(self) -> None:
        from samsung_frame_art_v2.switch import FrameTVArtModeSwitch

        coordinator = _build_coordinator()
        coordinator.async_set_art_mode = AsyncMock(return_value=False)
        coordinator.async_request_refresh = AsyncMock()
        _force(coordinator, TVPowerState.STANDBY)
        switch = FrameTVArtModeSwitch(coordinator, coordinator.entry)
        switch.async_write_ha_state = MagicMock()

        with pytest.raises(HomeAssistantError):
            await switch.async_turn_on()

        assert switch._optimistic_state is None

    @pytest.mark.asyncio
    async def test_button_surfaces_a_refusal(self) -> None:
        """A trace must not record a successful press for a no-op."""
        from samsung_frame_art_v2.button import FrameTVButton

        coordinator = _build_coordinator()
        coordinator.async_set_art_mode = AsyncMock(return_value=False)
        _force(coordinator, TVPowerState.STANDBY)
        pressed = FrameTVButton(
            coordinator,
            coordinator.entry,
            "enter_art_mode",
            "mdi:image-frame",
            partial(coordinator.async_set_art_mode, True),
        )

        with pytest.raises(HomeAssistantError):
            await pressed.async_press()
