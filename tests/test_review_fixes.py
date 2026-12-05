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
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from samsung_frame_art_v2.const import (
    ArtModeStatus,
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
            coordinator._send_wol, []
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
        # C18: the KEY_POWER fallback now gates on the remote channel.
        coordinator._ws_manager.remote_connected = False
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
        # The exit-art-mode path requires a panel POSITIVELY confirmed to be
        # lit and showing art: a merely remembered ART_MODE means "art or
        # dark" and now takes the real power-on branch instead.
        coordinator._art_confirmed_at = time.time()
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


# =========================================================================
# Phase 3 — C3 + C4 (2026-08-22 review, fixed 2026-08-23)
# =========================================================================


def _art_api(**art_methods):
    """An ArtModeAPI over a live-looking manager with stubbed art methods."""
    from samsung_frame_art_v2.api.art_mode import ArtModeAPI

    manager = MagicMock()
    manager.is_connected = True
    manager.art = MagicMock()
    manager.art.is_alive.return_value = True
    for name, mock in art_methods.items():
        setattr(manager.art, name, mock)
    return ArtModeAPI(manager), manager


def _vendored_art(reply):
    """A vendored art client whose d2d request resolves to `reply`."""
    from samsung_frame_art_v2.samsungtvws.async_art import SamsungTVAsyncArt

    art = SamsungTVAsyncArt(host="127.0.0.1")
    art._send_art_request = AsyncMock(return_value=reply)
    return art


class TestNoReplyIsFailure:
    """C3 — three setters reported success with zero TV confirmation.

    `select_image`, `delete`/`delete_list` and `change_matte` discarded the
    d2d reply, and `wait_for_response` turns a no-reply into a silent None
    after its internal 2s timeout — so the wrapper saw no exception and
    returned True. v3.3.0 fixed exactly this for `set_photo_filter`; these
    three were the stragglers.
    """

    @pytest.mark.asyncio
    async def test_select_image_raises_when_tv_never_answered(self) -> None:
        from samsung_frame_art_v2.samsungtvws import exceptions

        art = _vendored_art(None)
        with pytest.raises(exceptions.ResponseError):
            await art.select_image("content_1")

    @pytest.mark.asyncio
    async def test_delete_raises_when_tv_never_answered(self) -> None:
        from samsung_frame_art_v2.samsungtvws import exceptions

        art = _vendored_art(None)
        with pytest.raises(exceptions.ResponseError):
            await art.delete("content_1")

    @pytest.mark.asyncio
    async def test_change_matte_raises_when_tv_never_answered(self) -> None:
        from samsung_frame_art_v2.samsungtvws import exceptions

        art = _vendored_art(None)
        with pytest.raises(exceptions.ResponseError):
            await art.change_matte("content_1", "modern_neutral")

    @pytest.mark.asyncio
    async def test_answered_requests_still_succeed(self) -> None:
        art = _vendored_art({"content_id": "content_1"})

        assert await art.select_image("content_1")
        assert await art.delete("content_1")
        assert await art.change_matte("content_1", "modern_neutral")

    @pytest.mark.asyncio
    async def test_select_artwork_wrapper_is_false_on_no_reply(self) -> None:
        api, _ = _art_api(select_image=AsyncMock(return_value=None))
        assert await api.select_artwork("content_1") is False

    @pytest.mark.asyncio
    async def test_delete_artwork_wrapper_is_false_on_no_reply(self) -> None:
        api, _ = _art_api(delete=AsyncMock(return_value=None))
        assert await api.delete_artwork("content_1") is False

    @pytest.mark.asyncio
    async def test_set_matte_wrapper_is_false_on_no_reply(self) -> None:
        api, _ = _art_api(change_matte=AsyncMock(return_value=None))
        assert await api.set_matte("content_1", "modern") is False

    @pytest.mark.asyncio
    async def test_wrappers_still_succeed_on_a_real_reply(self) -> None:
        api, _ = _art_api(
            select_image=AsyncMock(return_value={"ok": 1}),
            delete=AsyncMock(return_value={"ok": 1}),
            change_matte=AsyncMock(return_value={"ok": 1}),
        )
        assert await api.select_artwork("content_1") is True
        assert await api.delete_artwork("content_1") is True
        assert await api.set_matte("content_1", "modern") is True


class TestMatteNone:
    """C4 — `matte_type: "none"` composed to the invalid id `none_neutral`.

    `"none"` is a first-class option in `MATTE_TYPES` and the vendored
    contract's explicit no-matte value, but `matte_color` defaults to
    `"neutral"` at every layer, so bare `"none"` was unreachable through the
    service or the select — removing a matte could never work.
    """

    def test_none_never_takes_a_color_suffix(self) -> None:
        from samsung_frame_art_v2.const import compose_matte_id

        assert compose_matte_id("none", "neutral") == "none"
        assert compose_matte_id("none", "polar") == "none"
        assert compose_matte_id("none", "") == "none"
        assert compose_matte_id("none", None) == "none"

    def test_other_types_still_compose_with_their_color(self) -> None:
        from samsung_frame_art_v2.const import compose_matte_id

        assert compose_matte_id("modern", "neutral") == "modern_neutral"
        assert compose_matte_id("flexible", "polar") == "flexible_polar"
        assert compose_matte_id("modern", "") == "modern"
        assert compose_matte_id("modern", None) == "modern"

    @pytest.mark.asyncio
    async def test_set_matte_sends_bare_none_to_the_tv(self) -> None:
        change_matte = AsyncMock(return_value={"ok": 1})
        api, manager = _art_api(change_matte=change_matte)

        # The color the select and the service both default to.
        assert await api.set_matte("content_1", "none", "neutral") is True

        manager.art.change_matte.assert_awaited_once_with("content_1", "none")


# =========================================================================
# Phase 3 — minors C10-C14, C16 (2026-08-22 review, fixed 2026-08-23)
# =========================================================================


class TestArtSensorsDoNotInventValues:
    """C10 — `artwork_count` reported a confident 0 with the art WS down.

    The sensor extends the cloud-truth base (effectively always available),
    but its value comes from art-WebSocket-only data that `_clear_art_caches`
    empties on every disconnect. `native_value` returned an int
    unconditionally, so a dead or never-paired socket produced an *available*
    MEASUREMENT sensor stating 0 — written to long-term statistics. That is
    the live symptom during the living-room pairing breakage: `artwork_count`
    sitting at 0 in recorder history for days.
    """

    @staticmethod
    def _sensors(coordinator):
        from samsung_frame_art_v2 import sensor as sensor_mod

        coordinator._st_enabled = True

        return (
            sensor_mod.FrameTVArtworkCountSensor(coordinator, coordinator.entry),
            sensor_mod.FrameTVCurrentArtworkSensor(coordinator, coordinator.entry),
        )

    def test_count_is_unknown_not_zero_without_a_session(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock(is_connected=False)
        count, _current = self._sensors(coordinator)

        assert count.native_value is None

    def test_count_is_reported_when_the_session_is_live(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock(is_connected=True)
        coordinator._note_artwork_list([{"content_id": "a"}, {"content_id": "b"}])
        count, _current = self._sensors(coordinator)

        assert count.native_value == 2

    def test_a_live_session_with_no_artwork_still_reports_zero(self) -> None:
        """Zero is a real reading when we can actually see the gallery."""
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock(is_connected=True)
        coordinator._note_artwork_list([])
        count, _current = self._sensors(coordinator)

        assert count.native_value == 0


class TestSendKeyNormalisation:
    """C11 — a lowercase `key_power` became `KEY_KEY_POWER`.

    `startswith("KEY_")` is case-sensitive and the schema is bare
    `cv.string`, so a lowercase spelling was double-prefixed. The TV ignores
    the unknown key and the transport-level send succeeds, so the service
    reported success for a silent no-op — and the mangled key also skipped
    the KEY_POWER state-synthesis block.
    """

    @pytest.mark.asyncio
    async def test_lowercase_key_is_not_double_prefixed(self) -> None:
        from samsung_frame_art_v2.media_player import _svc_send_key

        coordinator = MagicMock()
        coordinator.async_send_key = AsyncMock()
        coordinator.tv_state = TVState.OFF

        await _svc_send_key(MagicMock(), coordinator, {"key": "key_power"})

        coordinator.async_send_key.assert_awaited_once_with("KEY_POWER")

    @pytest.mark.asyncio
    async def test_lowercase_key_still_synthesises_state(self) -> None:
        """The mangled key used to skip the KEY_POWER handling entirely."""
        from samsung_frame_art_v2.media_player import _svc_send_key

        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock(is_connected=True)
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator.async_send_key = AsyncMock()
        coordinator.async_request_refresh = AsyncMock()

        await _svc_send_key(MagicMock(), coordinator, {"key": "key_power"})

        assert (
            coordinator._state_machine.state
            == TVPowerState.ENTERING_ART_MODE
        )

    @pytest.mark.asyncio
    async def test_bare_lowercase_names_still_get_the_prefix(self) -> None:
        from samsung_frame_art_v2.media_player import _svc_send_key

        coordinator = MagicMock()
        coordinator.async_send_key = AsyncMock()
        coordinator.tv_state = TVState.OFF

        await _svc_send_key(MagicMock(), coordinator, {"key": "volup"})

        coordinator.async_send_key.assert_awaited_once_with("KEY_VOLUP")


class TestArtworkChangedIsDeferredNotDropped:
    """C12 — the trigger was lost when the push landed mid-transition.

    `_fire_trigger_event` returns silently while transitional, but the
    content_changed handler advanced `_previous_artwork_id` unconditionally —
    so the poll-side detector then saw no delta and never fired either.
    Suppression plus baseline-advance turns "defer" into "drop".
    """

    def test_baseline_is_not_advanced_by_a_suppressed_trigger(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock(is_connected=True)
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._previous_artwork_id = "art-1"
        coordinator._state_machine.process_event(
            StateEvent.CMD_ENTER_ART_MODE
        )
        assert coordinator._state_machine.state.is_transitional

        coordinator._on_art_event("content_changed", {"content_id": "art-2"})

        # The push is still recorded as the current artwork...
        assert coordinator.current_artwork == {"content_id": "art-2"}
        # ...but the trigger baseline still remembers the pre-change id, so
        # the poll-side detector can still see the delta and fire.
        assert coordinator._previous_artwork_id == "art-1"

    def test_baseline_advances_when_the_trigger_actually_fires(self) -> None:
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock(is_connected=True)
        coordinator._state_machine.force_state(
            TVPowerState.ART_MODE, source="test"
        )
        coordinator._previous_artwork_id = "art-1"
        coordinator._get_device_id = MagicMock(return_value="dev-1")

        coordinator._on_art_event("content_changed", {"content_id": "art-2"})

        assert coordinator._previous_artwork_id == "art-2"


class TestTransportErrorsAreReported:
    """C13 — most art operations swallowed transport errors.

    Only `check_status_only`, `set_photo_filter` and `set_motion_sensitivity`
    had the dedicated `(ConnectionClosed, OSError) -> _report_transport_error`
    branch; everything else let those fall into the generic handler, so a
    dead art channel stayed invisible to the manager. The persistent case is
    a send-side `OSError` on a socket whose read side is still healthy, which
    the keepalive monitor never reaps.
    """

    @pytest.mark.parametrize(
        ("method", "art_method", "args"),
        [
            ("select_artwork", "select_image", ("content_1",)),
            ("delete_artwork", "delete", ("content_1",)),
            ("set_matte", "change_matte", ("content_1", "modern")),
            ("set_brightness", "set_brightness", (5,)),
            ("set_slideshow", "set_slideshow_status", ()),
            ("set_favorite", "set_favourite", ("content_1", True)),
        ],
    )
    @pytest.mark.asyncio
    async def test_send_side_oserror_marks_the_transport_dead(
        self, method: str, art_method: str, args: tuple
    ) -> None:
        api, manager = _art_api(
            **{art_method: AsyncMock(side_effect=OSError("send failed"))}
        )

        assert await getattr(api, method)(*args) is False

        manager.mark_transport_dead.assert_called_once()

    @pytest.mark.asyncio
    async def test_upload_reports_a_dead_transport(self) -> None:
        api, manager = _art_api(upload=AsyncMock(side_effect=OSError("gone")))

        assert await api.upload_image(b"jpegbytes") is None

        manager.mark_transport_dead.assert_called_once()

    @pytest.mark.asyncio
    async def test_fetch_all_status_gate_reports_a_dead_transport(self) -> None:
        api, manager = _art_api(
            get_artmode=AsyncMock(side_effect=OSError("gone"))
        )

        assert (await api.fetch_all()).art_mode_status == "unavailable"

        manager.mark_transport_dead.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_failing_sub_fetch_reports_a_dead_transport(self) -> None:
        api, manager = _art_api(
            get_artmode=AsyncMock(return_value="on"),
            available=AsyncMock(side_effect=OSError("gone")),
            get_current=AsyncMock(return_value={"content_id": "a"}),
            get_slideshow_status=AsyncMock(return_value={}),
            get_brightness=AsyncMock(return_value=5),
            get_artmode_settings=AsyncMock(return_value="high"),
        )

        await api.fetch_all()

        manager.mark_transport_dead.assert_called()


class TestCloseResolvesWaitersSafely:
    """C14 — `close()` cancelled pending futures.

    The fork's own displaced-waiter patch explains why that is wrong: a
    waiter parked in `wait_for_response` gets `CancelledError`, which is a
    `BaseException` and is caught by neither the `TimeoutError` handler nor
    ArtModeAPI's `except Exception` — so it tears out of the service handler
    as raw task cancellation instead of the clean `CommandError`. The trigger
    is real: a poll that classifies confirmed OFF disconnects, and
    `disconnect` awaits `close()` while a request future is registered.
    """

    @pytest.mark.asyncio
    async def test_pending_waiter_gets_a_timeout_not_a_cancellation(
        self,
    ) -> None:
        from samsung_frame_art_v2.samsungtvws.async_art import SamsungTVAsyncArt

        art = SamsungTVAsyncArt(host="127.0.0.1")
        waiter = asyncio.ensure_future(
            art.wait_for_response("req-1", timeout=30)
        )
        await asyncio.sleep(0)
        assert "req-1" in art.pending_requests

        await art.close()

        # wait_for_response converts its own TimeoutError into a None result;
        # what must NOT happen is CancelledError escaping to the caller.
        assert await waiter is None
        assert art.pending_requests == {}


class TestRateLimiterFirstCall:
    """C16 — `_last_call = 0` is indistinguishable from "called at boot".

    `time.monotonic()` starts near zero on a freshly booted host, so the
    never-called sentinel reads as a call that just happened, and `acquire()`
    sleeps out the whole window rather than skipping it. Same bug class the
    project already root-caused for `_last_mac_discovery_attempt`.
    """

    def test_first_call_is_allowed_however_recently_the_host_booted(
        self,
    ) -> None:
        """`monotonic()` is small right after boot; that is not a call.

        Asserted against a huge interval so the test cannot pass merely
        because the CI host happens to have been up for a while.
        """
        from samsung_frame_art_v2.core.retry import RateLimiter

        limiter = RateLimiter(min_interval=86_400.0)

        assert limiter.time_until_allowed == 0

    @pytest.mark.asyncio
    async def test_second_call_still_waits(self) -> None:
        from samsung_frame_art_v2.core.retry import RateLimiter

        limiter = RateLimiter(min_interval=86_400.0)

        await limiter.acquire()

        assert limiter.time_until_allowed > 86_000.0


class TestBackoffDelayMaths:
    """Characterisation tests for the delay curve shared by both callers.

    `ExponentialBackoff.record_failure` and `retry_async` carried verbatim
    copies of the same exponent/cap/jitter arithmetic, which the 2026-08-23
    sweep collapsed into `_compute_delay`. Nothing pinned the numbers before
    that, so these tests exist to make the refactor falsifiable: with jitter
    disabled the curve is exact, and both callers must sit on it.
    """

    @staticmethod
    def _cfg(**kw):
        from samsung_frame_art_v2.core.retry import BackoffConfig

        return BackoffConfig(
            **{
                "initial_delay": 2.0,
                "multiplier": 3.0,
                "max_delay": 100.0,
                "jitter_factor": 0.0,
                **kw,
            }
        )

    def test_curve_is_initial_times_multiplier_to_the_exponent(self) -> None:
        from samsung_frame_art_v2.core.retry import _compute_delay

        cfg = self._cfg()
        assert _compute_delay(cfg, 0) == 2.0
        assert _compute_delay(cfg, 1) == 6.0
        assert _compute_delay(cfg, 2) == 18.0

    def test_curve_is_capped_at_max_delay(self) -> None:
        from samsung_frame_art_v2.core.retry import _compute_delay

        assert _compute_delay(self._cfg(), 10) == 100.0

    def test_jitter_stays_inside_its_band_and_above_the_floor(self) -> None:
        from samsung_frame_art_v2.core.retry import _compute_delay

        cfg = self._cfg(jitter_factor=0.25)
        for _ in range(200):
            assert 1.5 <= _compute_delay(cfg, 0) <= 2.5
        tiny = self._cfg(initial_delay=0.01, jitter_factor=1.0)
        for _ in range(200):
            assert _compute_delay(tiny, 0) >= 0.1

    def test_record_failure_counts_from_the_first_failure(self) -> None:
        """Failure 1 must be `initial_delay`, not `initial * multiplier`."""
        from samsung_frame_art_v2.core.retry import ExponentialBackoff

        backoff = ExponentialBackoff(self._cfg())

        assert backoff.record_failure() == 2.0
        assert backoff.record_failure() == 6.0
        assert backoff.record_failure() == 18.0

    @pytest.mark.asyncio
    async def test_retry_async_sits_on_the_same_curve(self) -> None:
        """The first *retry* also waits `initial_delay`, not one step in."""
        from samsung_frame_art_v2.core.retry import retry_async

        delays: list[float] = []

        async def always_fails():
            raise OSError("nope")

        with pytest.raises(OSError):
            await retry_async(
                always_fails,
                config=self._cfg(
                    initial_delay=0.001, multiplier=3.0, max_retries=3
                ),
                retry_exceptions=(OSError,),
                on_retry=lambda attempt, err, delay: delays.append(delay),
            )

        assert delays == pytest.approx([0.001, 0.003, 0.009], rel=1e-6)


# =========================================================================
# v3.4.1 — findings from the 2026-08-23 live perf measurement
# =========================================================================


class TestArtworkCountNeedsAnObservation:
    """C17 — a second false-zero path, found live on 2026-08-23.

    C10 fixed "the art WebSocket is down" by returning None when
    disconnected. Measurement found the other half: the bedroom TV, powered
    and WS **connected** but on a regular input rather than art mode,
    reported `artwork_count: 0` against a gallery holding 41 artworks.
    `_artwork_list` is only populated while `tv_state == ART_MODE`, and
    `_clear_art_caches()` had emptied it on the previous disconnect — so an
    empty list meant "never looked", not "nothing there", and the sensor
    could not tell those apart.
    """

    def test_count_is_unknown_until_the_gallery_is_actually_read(self) -> None:
        coordinator = _build_coordinator()

        assert coordinator.artwork_count is None

    def test_count_is_unknown_while_connected_but_not_in_art_mode(self) -> None:
        """The measured case: connected, powered, on an input."""
        coordinator = _build_coordinator()
        coordinator._ws_manager = MagicMock(is_connected=True)
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")

        assert coordinator.artwork_count is None

    def test_an_observed_gallery_reports_its_size(self) -> None:
        coordinator = _build_coordinator()
        coordinator._note_artwork_list([{"content_id": "a"}, {"content_id": "b"}])

        assert coordinator.artwork_count == 2

    def test_an_observed_empty_gallery_really_is_zero(self) -> None:
        """Zero is a real reading once we have actually looked."""
        coordinator = _build_coordinator()
        coordinator._note_artwork_list([])

        assert coordinator.artwork_count == 0

    def test_losing_the_session_makes_the_count_unknown_again(self) -> None:
        coordinator = _build_coordinator()
        coordinator._note_artwork_list([{"content_id": "a"}])
        assert coordinator.artwork_count == 1

        coordinator._clear_art_caches()

        assert coordinator.artwork_count is None

    def test_random_artwork_button_survives_an_unknown_count(self) -> None:
        """`artwork_count > 1` would raise TypeError against None."""
        from samsung_frame_art_v2.button import FrameTVRandomArtworkButton

        coordinator = _build_coordinator()
        coordinator._st_enabled = True
        coordinator._ws_manager = MagicMock(is_connected=True)

        button = FrameTVRandomArtworkButton(coordinator, coordinator.entry)

        assert button.available is False


class TestCommandsDoNotQueueBehindADoomedHandshake:
    """Perf 8, measured 2026-08-23.

    `connect()` holds `_connect_lock` for the whole handshake, and on the
    living-room TV that handshake takes a measured 16.4s before timing out
    (the art socket alone eats exactly its 15s `connect_timeout`). The
    post-power-off `disconnect()` serialises on the same lock, so a power-off
    the user just pressed sat behind a connect attempt that was going to fail
    anyway. The power-off itself had already succeeded at the cloud — only
    the local teardown was waiting.

    `wait_for` is the wrong tool here: it would cancel the teardown, possibly
    while it holds the lock, which is the exact hazard the lock exists to
    prevent. Hand it to the loop instead, so it still runs to completion.
    """

    @staticmethod
    def _powered_off_coordinator(*, connect_in_progress: bool):
        coordinator = _build_coordinator()
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")
        coordinator._st_client.power_off = AsyncMock(return_value=True)
        coordinator._st_client.invalidate_health_cache = MagicMock()
        coordinator.async_request_refresh = AsyncMock()
        manager = MagicMock()
        manager.is_connected = True
        manager.connect_in_progress = connect_in_progress
        manager.disconnect = AsyncMock()
        coordinator._ws_manager = manager
        return coordinator, manager

    @pytest.mark.asyncio
    async def test_power_off_does_not_await_a_blocked_disconnect(self) -> None:
        coordinator, manager = self._powered_off_coordinator(
            connect_in_progress=True
        )

        await coordinator.async_power_off()

        # Still torn down — just handed to the loop instead of awaited.
        coordinator.hass.async_create_task.assert_called_once()
        manager.disconnect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_power_off_awaits_the_disconnect_when_nothing_blocks(
        self,
    ) -> None:
        """Unchanged behaviour when there is no connect in flight."""
        coordinator, manager = self._powered_off_coordinator(
            connect_in_progress=False
        )

        await coordinator.async_power_off()

        manager.disconnect.assert_awaited_once()
        coordinator.hass.async_create_task.assert_not_called()

    def test_manager_reports_a_connect_in_progress(self) -> None:
        """The predicate is the lock itself — no second piece of state."""
        from samsung_frame_art_v2.api.websocket import (
            WebSocketConfig,
            WebSocketManager,
        )

        manager = WebSocketManager(MagicMock(), WebSocketConfig(host="1.2.3.4"))

        assert manager.connect_in_progress is False


class TestArtApiTimeoutIsGone:
    """Perf 7 was refuted by measurement, so the constant has no job.

    The claim was that `check_status_only` burns a guaranteed 4s default
    timeout on every poll while the TV sits on an HDMI input. Measured in
    exactly that state on 2026-08-23 — powered, `art_mode_status: off`, WS
    connected — a full refresh took 0.39s. There is no 4s burn to fix, so the
    ponytail lane's call to delete the unused constant stands.
    """

    def test_constant_is_removed(self) -> None:
        from samsung_frame_art_v2 import const

        assert not hasattr(const, "ART_API_TIMEOUT")
