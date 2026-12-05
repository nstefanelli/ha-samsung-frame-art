"""Tests for Samsung Frame Art Mode v2 coordinator behavior."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from samsung_frame_art_v2.const import DOMAIN
from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator
from samsung_frame_art_v2.core.errors import CommandError
from samsung_frame_art_v2.core.state_machine import StateEvent
from samsung_frame_art_v2.device_trigger import async_get_triggers
from samsung_frame_art_v2.media_player import FrameTVMediaPlayer

from .conftest import build_entry as _build_entry, build_hass as _build_hass


class TestMediaPlayerPowerSemantics:
    """Test Home Assistant media player behavior."""

    @pytest.mark.asyncio
    async def test_media_player_turn_off_uses_true_power_off(self) -> None:
        """turn_off should call direct power off, not an art-mode wrapper."""
        coordinator = MagicMock()
        coordinator.async_power_off = AsyncMock()

        entry = _build_entry()
        player = FrameTVMediaPlayer(coordinator, entry)

        await player.async_turn_off()

        coordinator.async_power_off.assert_awaited_once()


class TestCommandFailures:
    """Test failure propagation."""

    @pytest.mark.asyncio
    async def test_select_source_raises_when_unknown_source(self) -> None:
        """Source selection failures surface as command errors."""
        coordinator = SamsungFrameCoordinator(_build_hass(), _build_entry())
        coordinator._default_source_list = {}

        with pytest.raises(CommandError):
            await coordinator.async_select_source("Unknown Source")


class TestDeviceTriggers:
    """Test device automation triggers."""

    @pytest.mark.asyncio
    async def test_async_get_triggers_supports_tuple_identifiers(self) -> None:
        """Trigger discovery recognizes Home Assistant tuple identifiers."""
        device = MagicMock()
        device.identifiers = {(DOMAIN, "192.168.1.100")}
        device.config_entries = set()

        device_registry = MagicMock()
        device_registry.async_get.return_value = device

        hass = _build_hass()

        from samsung_frame_art_v2 import device_trigger as device_trigger_module

        original_async_get = device_trigger_module.dr.async_get
        device_trigger_module.dr.async_get = MagicMock(return_value=device_registry)
        try:
            triggers = await async_get_triggers(hass, "device-id")
        finally:
            device_trigger_module.dr.async_get = original_async_get

        assert len(triggers) == 5
        assert all(trigger["domain"] == DOMAIN for trigger in triggers)


class TestRepoMetadata:
    """Test current repo metadata."""

    def test_strings_json_exists(self) -> None:
        """strings.json exists for Home Assistant UI labels."""
        strings_path = (
            Path(__file__).parent.parent
            / "custom_components"
            / "samsung_frame_art_v2"
            / "strings.json"
        )
        assert strings_path.exists()


class TestC18RemoteChannelFallbacks:
    """C18: KEY_* fallbacks gate on the remote channel, not the full session.

    `is_connected` means "remote AND art channels alive"; the KEY_POWER /
    KEY_MUTE fallbacks only need the remote channel. Gating them on the full
    session made them unreachable whenever the art channel was down.
    """

    @pytest.mark.asyncio
    async def test_power_off_key_power_fallback_uses_remote_channel(self) -> None:
        from samsung_frame_art_v2.core.state_machine import TVPowerState

        coordinator = SamsungFrameCoordinator(
            _build_hass(), _build_entry()
        )
        coordinator._state_machine.force_state(TVPowerState.ON, source="test")

        ws = MagicMock()
        ws.is_connected = False  # art session down...
        ws.remote_connected = True  # ...but the remote channel is alive
        ws.connect_in_progress = False
        ws.press_key = AsyncMock(return_value=True)
        ws.disconnect = AsyncMock()
        coordinator._ws_manager = ws
        # The held KEY_POWER (v3.5.2) ends once REST stops saying "on".
        coordinator._async_read_local_power_state = AsyncMock(
            return_value="standby"
        )

        await coordinator.async_power_off()

        ws.press_key.assert_awaited_once_with("KEY_POWER")


class TestPowerOnConfirmDoesNotRefutePendingWake:
    """A standby REST read must not cancel an in-flight power-on.

    SmartThings cloud power-ons take ~25-60s to land; the REST PowerState
    probe answers "standby" the whole time. Emitting CONFIRMED_OFF from that
    read dropped the POWERING_ON intent within 150ms (observed live
    2026-08-26), so HA reported the TV "off" during the entire wake and the
    AV layer reacted to the wrong truth — up to and including powering off
    the waking TV. Failure resolution belongs to the state machine's 45s
    transition timeout, not to a dark-panel reading taken mid-wake. The
    probe's job (C#8) is to confirm ON early; only that half survives.
    """

    def _powering_on_coordinator(self):
        from samsung_frame_art_v2.core.state_machine import TVPowerState

        coordinator = SamsungFrameCoordinator(
            _build_hass(), _build_entry()
        )
        coordinator._state_machine.force_state(TVPowerState.OFF, source="test")
        coordinator._state_machine.process_event(StateEvent.CMD_POWER_ON)
        assert coordinator._state_machine.state is TVPowerState.POWERING_ON
        return coordinator

    def _patched_rest(self, power_state):
        from unittest.mock import patch

        rest = MagicMock()
        rest.rest_device_info = AsyncMock(
            return_value={"device": {"PowerState": power_state}}
        )
        return patch(
            "samsung_frame_art_v2.coordinator.SamsungTVAsyncRest",
            MagicMock(return_value=rest),
        )

    @pytest.mark.asyncio
    async def test_standby_read_does_not_cancel_pending_power_on(self) -> None:
        from samsung_frame_art_v2.core.state_machine import TVPowerState

        coordinator = self._powering_on_coordinator()
        with self._patched_rest("standby"):
            result = await coordinator._async_confirm_powering_on()

        assert result is False
        assert coordinator._state_machine.state is TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_off_read_does_not_cancel_pending_power_on(self) -> None:
        from samsung_frame_art_v2.core.state_machine import TVPowerState

        coordinator = self._powering_on_coordinator()
        with self._patched_rest("off"):
            result = await coordinator._async_confirm_powering_on()

        assert result is False
        assert coordinator._state_machine.state is TVPowerState.POWERING_ON

    @pytest.mark.asyncio
    async def test_on_read_still_confirms_power_on(self) -> None:
        from samsung_frame_art_v2.core.state_machine import TVPowerState

        coordinator = self._powering_on_coordinator()
        with self._patched_rest("on"):
            result = await coordinator._async_confirm_powering_on()

        assert result is True
        assert coordinator._state_machine.state is TVPowerState.ON
