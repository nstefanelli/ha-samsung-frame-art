"""MAC auto-population from the TV REST API (for Wake-on-LAN).

Split out of the former test_device_health.py, whose SmartThings device
health coverage went away with SmartThings support in v3.7.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

from .conftest import build_coordinator


def _build_coordinator(mac: str | None = None) -> SamsungFrameCoordinator:
    return build_coordinator(mac=mac)


class TestMacDiscovery:
    """MAC auto-population from the TV REST API."""

    @pytest.mark.asyncio
    async def test_discover_mac_populates_and_persists_when_loaded(self) -> None:
        from homeassistant.config_entries import ConfigEntryState

        coordinator = _build_coordinator(mac=None)
        coordinator.entry.state = ConfigEntryState.LOADED
        assert coordinator.mac is None

        info = {"device": {"wifiMac": "AA:BB:CC:DD:EE:FF"}}
        with patch(
            "samsung_frame_art_v2.coordinator.SamsungTVAsyncRest"
        ) as rest_cls, patch(
            "samsung_frame_art_v2.coordinator.async_get_clientsession"
        ):
            rest_cls.return_value.rest_device_info = AsyncMock(return_value=info)
            await coordinator._async_discover_mac()

        assert coordinator.mac == "aa:bb:cc:dd:ee:ff"
        coordinator.hass.config_entries.async_update_entry.assert_called_once()
        _, kwargs = coordinator.hass.config_entries.async_update_entry.call_args
        assert kwargs["data"]["mac"] == "aa:bb:cc:dd:ee:ff"

    @pytest.mark.asyncio
    async def test_discover_mac_rejects_unusable_values(self) -> None:
        coordinator = _build_coordinator(mac=None)

        info = {"device": {"wifiMac": "none"}}
        with patch(
            "samsung_frame_art_v2.coordinator.SamsungTVAsyncRest"
        ) as rest_cls, patch(
            "samsung_frame_art_v2.coordinator.async_get_clientsession"
        ):
            rest_cls.return_value.rest_device_info = AsyncMock(return_value=info)
            await coordinator._async_discover_mac()

        assert coordinator.mac is None
        coordinator.hass.config_entries.async_update_entry.assert_not_called()

    @pytest.mark.asyncio
    async def test_discover_mac_noop_when_mac_known(self) -> None:
        coordinator = _build_coordinator(mac="aa:bb:cc:dd:ee:ff")

        with patch(
            "samsung_frame_art_v2.coordinator.SamsungTVAsyncRest"
        ) as rest_cls:
            await coordinator._async_discover_mac()
            rest_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_discover_mac_rate_limits_retries(self) -> None:
        coordinator = _build_coordinator(mac=None)

        with patch(
            "samsung_frame_art_v2.coordinator.SamsungTVAsyncRest"
        ) as rest_cls, patch(
            "samsung_frame_art_v2.coordinator.async_get_clientsession"
        ):
            rest_cls.return_value.rest_device_info = AsyncMock(
                side_effect=OSError("unreachable")
            )
            await coordinator._async_discover_mac()
            await coordinator._async_discover_mac()

        assert rest_cls.return_value.rest_device_info.await_count == 1
