"""Tests for SmartThings device-health awareness (2026-07-18 fixes).

Covers the Living Room TV incident: SmartThings device health reported
OFFLINE while the status endpoint kept serving stale switch=on data, so the
entity showed idle/on and power_on "succeeded" against a dead cloud path.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.helpers.update_coordinator import UpdateFailed

from samsung_frame_art_v2.const import TVState
from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator
from samsung_frame_art_v2.core.state_machine import StateEvent

from .conftest import build_coordinator, build_entry, build_hass

# This file's default MAC is None (unlike the shared builders' fake-MAC
# default) because TestMacDiscovery specifically exercises the "no MAC yet"
# path; individual tests opt into a MAC explicitly where they need one.


def _build_entry(mac: str | None = None) -> MagicMock:
    """Create a minimal config entry mock."""
    return build_entry(mac=mac)


def _build_hass() -> MagicMock:
    return build_hass()


def _build_coordinator(mac: str | None = None) -> SamsungFrameCoordinator:
    return build_coordinator(mac=mac)


class TestHealthAwareUpdate:
    """Coordinator update path honors SmartThings device health."""

    @pytest.mark.asyncio
    async def test_offline_health_ignores_stale_cloud_state_and_goes_unavailable(self) -> None:
        """health=OFFLINE + local unreachable => UpdateFailed, no stale state."""
        coordinator = _build_coordinator()
        # Stale cloud says "on" - must never be consulted
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={"switch": "on", "tvChannelName": "art"}
        )
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = False
        coordinator._ws_manager.connect = AsyncMock(return_value=False)
        coordinator._ws_manager.disconnect = AsyncMock()

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        coordinator._st_client.get_device_status.assert_not_awaited()
        coordinator._ws_manager.connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_offline_health_closes_existing_socket_without_local_reads(self) -> None:
        """A socket is transport, not current power truth."""
        coordinator = _build_coordinator()
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        coordinator._st_client.get_device_status = AsyncMock()
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = True
        coordinator._ws_manager.disconnect = AsyncMock()
        coordinator._art_api = None
        coordinator._async_discover_mac = AsyncMock()

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        coordinator._ws_manager.disconnect.assert_awaited_once_with(notify=False)
        coordinator._async_discover_mac.assert_not_awaited()
        coordinator._st_client.get_device_status.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_online_health_keeps_normal_smartthings_path(self) -> None:
        """health=ONLINE => status is fetched and processed as before."""
        coordinator = _build_coordinator()
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={"switch": "off", "tvChannelName": ""}
        )

        data = await coordinator._async_update_data()

        # Switch off => early return with OFF state, still available
        coordinator._st_client.get_device_status.assert_awaited()
        assert data is not None

    @pytest.mark.asyncio
    async def test_unknown_health_does_not_trust_smartthings_status(self) -> None:
        """Unknown health cannot authorize stale status or a local connect.

        v3.3 (C#6): health `None` means UNKNOWN, not OFFLINE, so the status
        read now happens — its contract always said callers must not treat
        None as offline. What it still may not do is establish a state or
        open a socket from an untimestamped document.
        """
        coordinator = _build_coordinator()
        coordinator._st_client.async_is_online = AsyncMock(return_value=None)
        coordinator._st_client.get_device_status = AsyncMock(
            return_value={"switch": "off", "tvChannelName": ""}
        )
        coordinator._ws_manager = MagicMock()
        coordinator._ws_manager.is_connected = False
        coordinator._ws_manager.connect = AsyncMock(return_value=False)
        coordinator._ws_manager.disconnect = AsyncMock()

        data = await coordinator._async_update_data()

        coordinator._ws_manager.connect.assert_not_awaited()
        assert coordinator.tv_state == TVState.UNKNOWN
        assert data["local_data_stale"] is True


class TestPowerOnHealthGate:
    """power_on must not trust the cloud when the device is cloud-offline."""

    @pytest.mark.asyncio
    async def test_power_on_skips_cloud_and_falls_through_to_wol_when_offline(self) -> None:
        coordinator = _build_coordinator(mac="aa:bb:cc:dd:ee:ff")
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        coordinator._st_client.power_on = AsyncMock(return_value=True)
        # async_power_on() ends with async_request_refresh(); with the real
        # (unshimmed) DataUpdateCoordinator/Debouncer that refresh actually
        # runs inline and would otherwise try a real WS connect through the
        # same shared `hass.async_add_executor_job` mock this test asserts
        # on. Keep that refresh's WS attempt out of the way, same pattern as
        # TestDeviceHealth above.
        coordinator._ws_manager.connect = AsyncMock(return_value=False)

        await coordinator.async_power_on()

        # Cloud power_on must NOT be called; WoL executor job must be
        coordinator._st_client.power_on.assert_not_awaited()
        coordinator.hass.async_add_executor_job.assert_awaited_once_with(
            coordinator._send_wol
        )

    @pytest.mark.asyncio
    async def test_power_on_uses_cloud_when_online(self) -> None:
        coordinator = _build_coordinator(mac="aa:bb:cc:dd:ee:ff")
        coordinator._st_client.async_is_online = AsyncMock(return_value=True)
        coordinator._st_client.power_on = AsyncMock(return_value=True)
        # See comment in the sibling test above.
        coordinator._ws_manager.connect = AsyncMock(return_value=False)

        await coordinator.async_power_on()

        coordinator._st_client.power_on.assert_awaited_once()
        coordinator.hass.async_add_executor_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_power_on_offline_without_mac_raises(self) -> None:
        from samsung_frame_art_v2.core.errors import CommandError

        coordinator = _build_coordinator(mac=None)
        coordinator._st_client.async_is_online = AsyncMock(return_value=False)
        coordinator._st_client.power_on = AsyncMock(return_value=True)

        with pytest.raises(CommandError):
            await coordinator.async_power_on()

        coordinator._st_client.power_on.assert_not_awaited()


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


class TestSmartThingsHealthClient:
    """SmartThingsClient health endpoint behavior."""

    @pytest.mark.asyncio
    async def test_is_online_maps_states_and_caches(self) -> None:
        from samsung_frame_art_v2.api.smartthings import (
            SmartThingsClient,
            SmartThingsConfig,
        )

        client = SmartThingsClient(
            _build_hass(), SmartThingsConfig(device_id="device-1", entry_id="st-entry-1")
        )
        client._request = AsyncMock(return_value={"state": "OFFLINE"})

        assert await client.async_is_online() is False
        # Second call within TTL served from cache
        assert await client.async_is_online() is False
        assert client._request.await_count == 1

        # Force bypasses the cache
        client._request = AsyncMock(return_value={"state": "ONLINE"})
        assert await client.async_is_online(force=True) is True

    @pytest.mark.asyncio
    async def test_is_online_unknown_when_request_fails(self) -> None:
        from samsung_frame_art_v2.api.smartthings import (
            SmartThingsClient,
            SmartThingsConfig,
        )

        client = SmartThingsClient(
            _build_hass(), SmartThingsConfig(device_id="device-1", entry_id="st-entry-1")
        )
        client._request = AsyncMock(return_value=None)

        assert await client.async_is_online() is None

    def test_status_parser_preserves_power_timestamps(self) -> None:
        from samsung_frame_art_v2.api.smartthings import (
            SmartThingsClient,
            SmartThingsConfig,
        )

        client = SmartThingsClient(
            _build_hass(), SmartThingsConfig(device_id="device-1", entry_id="st-entry-1")
        )
        # Nested `/status` shape — the flat `/states` document this test used
        # to feed never carried timestamps at all (S#1).
        status = client._parse_status(
            {
                "components": {
                    "main": {
                        "switch": {
                            "switch": {
                                "value": "on",
                                "timestamp": "2026-07-26T12:34:56.000Z",
                            }
                        },
                        "tvChannel": {
                            "tvChannelName": {
                                "value": "art",
                                "timestamp": "2026-07-26T12:34:55.000Z",
                            }
                        },
                    }
                }
            }
        )

        assert status["_switch_timestamp"] == "2026-07-26T12:34:56.000Z"
        assert (
            status["_tvChannelName_timestamp"]
            == "2026-07-26T12:34:55.000Z"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", ["UNKNOWN", "unknown", "", "DEGRADED"])
    async def test_is_online_rejects_unrecognized_health_states(
        self, state: str
    ) -> None:
        from samsung_frame_art_v2.api.smartthings import (
            SmartThingsClient,
            SmartThingsConfig,
        )

        client = SmartThingsClient(
            _build_hass(), SmartThingsConfig(device_id="device-1", entry_id="st-entry-1")
        )
        client._request = AsyncMock(return_value={"state": state})

        assert await client.async_is_online() is None
