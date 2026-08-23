"""Regression tests for the 2026-07-18 e2e review fixes.

Covers docs/2026-07-18-e2e-review.md findings: auth fall-through (A1/A2),
trigger double-fire (B1), connection events (B2), power-off revert (B3),
set_input_source check (B4), WS-fail honesty (C1), cache clearing (C2),
select availability/key remap (C4/E2), absolute mute (E1), debounce wait
(E5), backoff enforcement (E3), pending_requests leak (D2), warm-up
ResponseError (D3), ArtModeAPI gating (D1).
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from samsung_frame_art_v2.const import (
    ArtModeStatus,
    POWER_SOURCE_WEBSOCKET,
    TVState,
)
from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator
from samsung_frame_art_v2.core.errors import AuthenticationError, CommandError
from samsung_frame_art_v2.core.state_machine import StateEvent, TVPowerState

from .conftest import build_coordinator, build_entry, build_hass

_build_entry = build_entry
_build_hass = build_hass


def _build_coordinator() -> SamsungFrameCoordinator:
    return build_coordinator(online=True)


class TestAuthFallThrough:
    """A1: AuthenticationError must trigger fallbacks, not kill them."""

    @pytest.mark.asyncio
    async def test_power_on_auth_error_falls_through_to_wol(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.power_on = AsyncMock(
            side_effect=AuthenticationError("401")
        )
        # async_power_on() ends with async_request_refresh(); with the real
        # (unshimmed) DataUpdateCoordinator/Debouncer that refresh actually
        # runs inline and would otherwise try a real WS connect through the
        # same shared `hass.async_add_executor_job` mock this test asserts
        # on. Keep that refresh's WS attempt out of the way.
        coordinator._ws_manager.connect = AsyncMock(return_value=False)

        await coordinator.async_power_on()

        coordinator.hass.async_add_executor_job.assert_awaited_once_with(
            coordinator._send_wol
        )

    @pytest.mark.asyncio
    async def test_power_off_auth_error_falls_through_to_key_power(self) -> None:
        """An ST auth failure must still reach the KEY_POWER fallback.

        v3.3 note: the fallback now requires a WS-confirmed fully-on TV
        (`art_mode_status == OFF`), because from art or the ambiguous
        off-or-art STANDBY, KEY_POWER turns the panel ON. This test is about
        the auth fall-through, so it starts from a confirmed ON.
        """
        from samsung_frame_art_v2.core.state_machine import TVPowerState

        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.power_off = AsyncMock(
            side_effect=AuthenticationError("401")
        )
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)
        coordinator._ws_manager.disconnect = AsyncMock()

        await coordinator.async_power_off()

        coordinator._ws_manager.send_key.assert_awaited_once_with("KEY_POWER")

    @pytest.mark.asyncio
    async def test_update_auth_error_creates_repair_and_warns_once(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.async_is_online = AsyncMock(
            side_effect=AuthenticationError("401")
        )
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._ws_manager.is_stale = False
        coordinator._ws_manager.disconnect = AsyncMock()
        coordinator._art_api = None
        coordinator._async_discover_mac = AsyncMock()

        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_create_issue"
        ) as create_issue:
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()

        create_issue.assert_called_once()  # once per streak, not per poll
        assert coordinator._st_auth_failed is True

    @pytest.mark.asyncio
    async def test_auth_recovery_clears_repair(self) -> None:
        """v3.3 (S#6): the issue clears on POSITIVE evidence only.

        "No exception was raised" also happens when every call short-circuits
        on backoff and runtime_data answers, which made the issue flap while
        auth was genuinely dead. `last_success_time` only advances on a
        parseable 2xx, so the test now supplies one.
        """
        coordinator = _build_coordinator()
        coordinator._st_auth_failed = True
        coordinator._st_client.last_success_time = 1234.5
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={"switch": "off", "tvChannelName": ""}
        )

        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_delete_issue"
        ) as delete_issue:
            await coordinator._async_update_data()

        delete_issue.assert_called_once()
        assert coordinator._st_auth_failed is False


class TestTriggerIntegrity:
    """B1/B2: no double-fires; transport never changes power state."""

    def test_ws_art_event_does_not_double_fire(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._previous_tv_state = TVState.ON
        coordinator._previous_art_mode_status = ArtModeStatus.OFF
        fired: list[str] = []
        coordinator._fire_trigger_event = lambda t: fired.append(t)
        coordinator.async_set_updated_data = MagicMock()

        coordinator._on_art_event("art_mode_changed", {"status": "on"})
        assert fired == ["art_mode_on"]

        # Next poll's trigger check must NOT re-derive the same transition
        coordinator._check_and_fire_triggers()
        assert fired == ["art_mode_on"]

    def test_connection_change_does_not_drive_state_machine(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ART_MODE, source="test")
        coordinator._artwork_list = [{"content_id": "a"}]
        coordinator._current_artwork = {"content_id": "a"}

        coordinator._on_connection_change(False)

        assert coordinator._state_machine.state == TVPowerState.ART_MODE
        assert coordinator.artwork_list == []
        assert coordinator.current_artwork is None

        coordinator._on_connection_change(True)
        assert coordinator._state_machine.state == TVPowerState.ART_MODE

    def test_connection_loss_does_not_fire_phantom_triggers(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ART_MODE, source="test")
        coordinator._previous_tv_state = TVState.ART_MODE
        coordinator._previous_art_mode_status = ArtModeStatus.ON
        fired: list[str] = []
        coordinator._fire_trigger_event = lambda t: fired.append(t)

        coordinator._on_connection_change(False)
        coordinator._check_and_fire_triggers()

        assert fired == []


class TestPowerOffRevert:
    """B3: total power-off failure reverts the optimistic POWERING_OFF."""

    @pytest.mark.asyncio
    async def test_failed_power_off_reverts_state(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.power_off = AsyncMock(return_value=False)
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = False
        coordinator.async_set_updated_data = MagicMock()

        with pytest.raises(CommandError):
            await coordinator.async_power_off()

        # Not stuck in POWERING_OFF (which displays as OFF for 45s)
        assert coordinator._state_machine.state == TVPowerState.ON


class TestArtModeExitCheck:
    """B4: set_input_source failure must not be treated as success."""

    @pytest.mark.asyncio
    async def test_failed_input_source_falls_through_to_key_power(self) -> None:
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ART_MODE, source="test")
        # The exit-art-mode path requires a *confirmed* art panel: a merely
        # remembered ART_MODE (power truth `cached`) means "art or dark" and
        # now takes the real power-on branch instead.
        coordinator._power_truth_source = POWER_SOURCE_WEBSOCKET
        coordinator._st_input_source = "HDMI3"
        coordinator._st_client.set_input_source = AsyncMock(return_value=False)
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_power_on()

        coordinator._ws_manager.send_key.assert_awaited_once_with("KEY_POWER")


class TestWsFailHonesty:
    """C1: WS connect failure with no SmartThings truth => UpdateFailed."""

    @pytest.mark.asyncio
    async def test_ws_fail_no_st_raises_update_failed(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client = None
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = False
        coordinator._ws_manager.connect = AsyncMock(return_value=False)
        coordinator._ws_manager.disconnect = AsyncMock()

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.connection_failures == 0


class TestCacheClearing:
    """C2: art caches cleared when TV is off."""

    @pytest.mark.asyncio
    async def test_st_off_clears_art_caches(self) -> None:
        """v3.3 (D1): only a CONFIRMED dark panel invalidates art data.

        A bare `switch=off` now classifies as AMBIGUOUS and holds the caches
        (clearing them destroyed the only source that could contradict a
        misread) — see
        `test_power_truth_v33.py::test_ambiguous_off_never_clears_art_caches`.
        Confirmed dark still clears, which is what this test now feeds.
        """
        from datetime import datetime, timezone

        coordinator = _build_coordinator()
        coordinator._artwork_list = [{"content_id": "a"}]
        coordinator._current_artwork = {"content_id": "a"}
        coordinator._art_brightness = 50
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={
                "switch": "off",
                "tvChannelName": "",
                "power_consumption": 0.4,
                "_power_consumption_timestamp": datetime.now(
                    timezone.utc
                ).isoformat(),
            }
        )

        await coordinator._async_update_data()

        assert coordinator.tv_state == TVState.OFF
        assert coordinator.artwork_list == []
        assert coordinator.current_artwork is None
        assert coordinator.art_brightness is None


class TestDebounceWaits:
    """E5: debounce waits instead of dropping."""

    @pytest.mark.asyncio
    async def test_second_command_waits_not_drops(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)

        await coordinator.async_send_key("KEY_VOLUP")
        await coordinator.async_send_key("KEY_POWER")

        assert coordinator._ws_manager.send_key.await_count == 2


class TestAbsoluteMute:
    """E1: async_set_mute is an absolute set."""

    @pytest.mark.asyncio
    async def test_mute_uses_smartthings_absolute_commands(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.mute = AsyncMock(return_value=True)
        coordinator._st_client.unmute = AsyncMock(return_value=True)

        await coordinator.async_set_mute(True)
        coordinator._st_client.mute.assert_awaited_once()
        assert coordinator.is_muted is True

        await coordinator.async_set_mute(False)
        coordinator._st_client.unmute.assert_awaited_once()
        assert coordinator.is_muted is False

    @pytest.mark.asyncio
    async def test_mute_toggle_fallback_noops_when_already_in_state(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client = None
        coordinator._is_muted = True
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)

        await coordinator.async_set_mute(True)

        coordinator._ws_manager.send_key.assert_not_awaited()


class TestSmartThingsBackoffEnforced:
    """E3: read paths respect backoff; commands bypass it."""

    @pytest.mark.asyncio
    async def test_status_skipped_in_backoff_commands_pass(self) -> None:
        from samsung_frame_art_v2.api.smartthings import (
            SmartThingsClient,
            SmartThingsConfig,
        )

        client = SmartThingsClient(
            _build_hass(), SmartThingsConfig(device_id="d", entry_id="e")
        )
        client._request = AsyncMock(return_value={"components": {"main": {}}})
        client._backoff.record_failure()  # activates backoff

        assert await client.get_device_status() is None
        client._request.assert_not_awaited()

        await client.execute_command("switch", "on")
        client._request.assert_awaited()  # commands are NOT gated


class TestVendoredArtPatches:
    """D2/D3: pending_requests leak + warm-up ResponseError."""

    @pytest.mark.asyncio
    async def test_wait_for_response_pops_on_cancellation(self) -> None:
        from samsung_frame_art_v2.samsungtvws.async_art import SamsungTVAsyncArt

        art = SamsungTVAsyncArt(host="127.0.0.1")
        task = asyncio.ensure_future(art.wait_for_response("req-1", timeout=30))
        await asyncio.sleep(0)  # let it register the future
        assert "req-1" in art.pending_requests

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert art.pending_requests == {}

    @pytest.mark.asyncio
    async def test_start_listening_survives_warmup_response_error(self) -> None:
        from samsung_frame_art_v2.samsungtvws import exceptions
        from samsung_frame_art_v2.samsungtvws.async_art import SamsungTVAsyncArt

        art = SamsungTVAsyncArt(host="127.0.0.1")
        art.is_alive = MagicMock(return_value=True)
        art.get_artmode = AsyncMock(
            side_effect=exceptions.ResponseError("No response from TV")
        )
        with patch(
            "samsung_frame_art_v2.samsungtvws.async_connection."
            "SamsungTVWSAsyncConnection.start_listening",
            new=AsyncMock(return_value=True),
        ):
            await art.start_listening()  # must not raise


class TestArtModeAPIGating:
    """D1: is_available requires a connected manager."""

    def test_is_available_false_when_manager_disconnected(self) -> None:
        from samsung_frame_art_v2.api.art_mode import ArtModeAPI

        manager = MagicMock()
        manager.is_connected = False
        manager.art = MagicMock()
        api = ArtModeAPI(manager)
        assert api.is_available is False

        manager.is_connected = True
        assert api.is_available is True

    @pytest.mark.asyncio
    async def test_gated_method_never_touches_client_when_unavailable(self) -> None:
        from samsung_frame_art_v2.api.art_mode import ArtModeAPI

        manager = MagicMock()
        manager.is_connected = False
        manager.art = MagicMock()
        api = ArtModeAPI(manager)

        assert await api.select_artwork("x") is False
        manager.art.select_image.assert_not_called()


class TestMediaPlayerErrorSurfacing:
    """E4/E1: service failures raise HomeAssistantError; mute passes target."""

    @pytest.mark.asyncio
    async def test_turn_on_raises_home_assistant_error(self) -> None:
        from samsung_frame_art_v2.media_player import FrameTVMediaPlayer

        coordinator = MagicMock()
        coordinator.async_power_on = AsyncMock(
            side_effect=CommandError("nope", command="power_on")
        )
        player = FrameTVMediaPlayer(coordinator, _build_entry())

        with pytest.raises(HomeAssistantError):
            await player.async_turn_on()

    @pytest.mark.asyncio
    async def test_mute_passes_target_state(self) -> None:
        from samsung_frame_art_v2.media_player import FrameTVMediaPlayer

        coordinator = MagicMock()
        coordinator.async_set_mute = AsyncMock()
        player = FrameTVMediaPlayer(coordinator, _build_entry())

        await player.async_mute_volume(True)
        coordinator.async_set_mute.assert_awaited_once_with(True)


class TestSelectFixes:
    """C4/E2: availability gating + matte_id/filter_id key remap."""

    def _select_coordinator(self) -> MagicMock:
        coordinator = MagicMock()
        coordinator.last_update_success = True
        coordinator.smartthings_enabled = True
        coordinator.is_connected = True
        coordinator.current_artwork = {
            "content_id": "a",
            "matte_id": "modern_polar",
            "filter_id": "ink",
        }
        return coordinator

    def test_matte_selects_follow_the_local_session(self) -> None:
        """Rewritten for v3.3 D3/P#7.

        This used to assert that the matte selects go unavailable on
        `last_update_success is False`. That is exactly backwards: a poll can
        fail while cloud truth is fine, and the art caches these selects read
        are only stale when the *local* session is gone. The shared
        `FrameTVArtEntity` base now gates them on `is_connected` instead.
        """
        from samsung_frame_art_v2.select import FrameTVMatteTypeSelect

        coordinator = self._select_coordinator()
        select = FrameTVMatteTypeSelect(coordinator, _build_entry())
        assert select.available is True

        coordinator.last_update_success = False
        assert select.available is True

        coordinator.is_connected = False
        assert select.available is False

        # ...and with no evidence source at all it is unavailable regardless.
        coordinator.is_connected = True
        coordinator.smartthings_enabled = False
        assert select.available is False

    def test_matte_and_filter_read_new_keys(self) -> None:
        from samsung_frame_art_v2.select import (
            FrameTVMatteColorSelect,
            FrameTVMatteTypeSelect,
            FrameTVPhotoFilterSelect,
        )

        coordinator = self._select_coordinator()
        entry = _build_entry()
        assert FrameTVMatteTypeSelect(coordinator, entry).current_option == "modern"
        assert FrameTVMatteColorSelect(coordinator, entry).current_option == "polar"
        assert FrameTVPhotoFilterSelect(coordinator, entry).current_option == "ink"

    def test_legacy_keys_still_work(self) -> None:
        from samsung_frame_art_v2.select import FrameTVMatteTypeSelect

        coordinator = self._select_coordinator()
        coordinator.current_artwork = {"content_id": "a", "matte_type": "shadowbox_sand"}
        assert (
            FrameTVMatteTypeSelect(coordinator, _build_entry()).current_option
            == "shadowbox"
        )


class TestTranslations:
    """Strings/translations consistency."""

    def test_translations_match_strings(self) -> None:
        import json

        base = Path(__file__).parent.parent / "custom_components" / "samsung_frame_art_v2"
        strings = json.loads((base / "strings.json").read_text())
        translations = json.loads((base / "translations" / "en.json").read_text())
        assert strings == translations
        assert "smartthings_auth_failed" in strings["issues"]
        # v3.3 P#17: the entity block is no longer dead — every entity has
        # has_entity_name + a translation key, so its name lives here. It was
        # removed in v3.2 precisely because nothing referenced it.
        assert set(strings["entity"]) == {
            "binary_sensor",
            "button",
            "number",
            "select",
            "sensor",
            "switch",
        }
        assert "services" in strings  # P#29: services were untranslatable
        # P#29: async_step_user never shows a form.
        assert "user" not in strings["config"]["step"]


class TestReviewOfReviewFixes:
    """Fixes from the adversarial pass over the fix diff itself."""

    @pytest.mark.asyncio
    async def test_orderly_reconnect_does_not_notify(self) -> None:
        """Routine stale reconnect must not fire connection-lost events."""
        from samsung_frame_art_v2.api.websocket import (
            WebSocketConfig,
            WebSocketManager,
        )

        events: list[bool] = []
        manager = WebSocketManager(
            _build_hass(),
            WebSocketConfig(host="127.0.0.1"),
            on_connection_change=events.append,
        )
        manager._is_connected = True
        manager.connect = AsyncMock(return_value=True)

        await manager.reconnect()

        assert events == []  # no False (orderly), connect() mocked so no True

    @pytest.mark.asyncio
    async def test_unexpected_disconnect_still_notifies(self) -> None:
        from samsung_frame_art_v2.api.websocket import (
            WebSocketConfig,
            WebSocketManager,
        )

        events: list[bool] = []
        manager = WebSocketManager(
            _build_hass(),
            WebSocketConfig(host="127.0.0.1"),
            on_connection_change=events.append,
        )
        manager._is_connected = True

        await manager.disconnect()

        assert events == [False]

    @pytest.mark.asyncio
    async def test_forced_health_check_bypasses_backoff(self) -> None:
        """async_power_on's force=True health check must see through backoff."""
        from samsung_frame_art_v2.api.smartthings import (
            SmartThingsClient,
            SmartThingsConfig,
        )

        client = SmartThingsClient(
            _build_hass(), SmartThingsConfig(device_id="d", entry_id="e")
        )
        client._request = AsyncMock(return_value={"state": "OFFLINE"})
        client._backoff.record_failure()  # backoff active

        assert await client.get_device_health() is None  # unforced: gated
        assert await client.get_device_health(force=True) == "OFFLINE"

    @pytest.mark.asyncio
    async def test_select_source_auth_error_falls_back_to_key(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_source_map = {"HDMI1": "HDMI 1"}
        coordinator._st_client.set_input_source = AsyncMock(
            side_effect=AuthenticationError("401")
        )
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._ws_manager.send_key = AsyncMock(return_value=True)
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_select_source("HDMI 1")

        coordinator._ws_manager.send_key.assert_awaited_once_with("KEY_HDMI1")

    @pytest.mark.asyncio
    async def test_set_volume_auth_error_returns_false(self) -> None:
        coordinator = _build_coordinator()
        coordinator._st_client.set_volume = AsyncMock(
            side_effect=AuthenticationError("401")
        )

        assert await coordinator.async_set_volume_level(30) is False

    @pytest.mark.asyncio
    async def test_concurrent_debounced_commands_are_serialized(self) -> None:
        coordinator = _build_coordinator()
        sent: list[float] = []

        async def _fake_send(key: str) -> bool:
            import time as _time

            sent.append(_time.monotonic())
            return True

        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.send_key = _fake_send

        await asyncio.gather(
            coordinator.async_send_key("KEY_VOLUP"),
            coordinator.async_send_key("KEY_VOLUP"),
        )

        assert len(sent) == 2
        from samsung_frame_art_v2.const import COMMAND_DEBOUNCE_SECONDS

        assert sent[1] - sent[0] >= COMMAND_DEBOUNCE_SECONDS * 0.9
