"""v3.3 identity migration suite (task 6, D4 / P#4).

Before v3.3 every identity in this integration was rooted on the TV's IP
address: the config-entry `unique_id`, the device-registry identifiers, and
all 24 entity unique_ids (`{host}_{key}`). A DHCP change therefore orphaned
every entity and silently broke automations, dashboards and device triggers.

v3.3 re-roots identity on the SmartThings device id, which is stable for the
life of the TV, and ships `async_migrate_entry` (entry VERSION 1 -> 2) to
carry the existing registries across without losing entity_ids or history.

Covered here:

* unique_id rewrite `{old_host}_{key}` -> `{st_device_id}_{key}` with
  entity_ids preserved,
* device-registry identifier rewrite (+ MAC connections when known),
* the token file path staying host-based for migrated entries (rewriting it
  would force the user to re-pair the WebSocket on the TV),
* the "no SmartThings device id" branch, which must degrade to a no-op
  version bump rather than bricking the entry,
* collision safety when the target unique_id already exists,
* the single identity-construction sites (`FrameTVEntity._build_unique_id`,
  `get_device_info`, `coordinator._get_device_id`) all agreeing,
* v3.7 (SmartThings removed): the stored SmartThings device id keeps rooting
  existing entries; new entries root on the TV's REST uuid.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import samsung_frame_art_v2 as integration
from samsung_frame_art_v2 import (
    CONFIG_ENTRY_VERSION,
    async_migrate_entry,
    get_device_info,
)
from samsung_frame_art_v2.const import (
    CONF_HOST,
    CONF_MAC,
    CONF_SMARTTHINGS_DEVICE_ID,
    CONF_TOKEN_FILE,
    DOMAIN,
    identity_root,
    token_file_path,
)
from samsung_frame_art_v2.entity import FrameTVEntity


OLD_HOST = "192.168.1.30"
ST_DEVICE_ID = "96a8b1c0-1111-2222-3333-444455556666"
TOKEN_PATH = "/config/.samsung_frame_v2_192_168_1_30_token"


# =========================================================================
# Fakes
# =========================================================================


class _FakeRegistryEntry:
    def __init__(self, entity_id: str, unique_id: str) -> None:
        self.entity_id = entity_id
        self.unique_id = unique_id
        self.config_entry_id = "entry-1"

    @property
    def domain(self) -> str:
        """Matches `RegistryEntry.domain` — the entity domain, not ours."""
        return self.entity_id.split(".", 1)[0]


class _FakeEntityRegistry:
    """Just enough of `EntityRegistry` for the migration call sites.

    Uniqueness is enforced on (domain, unique_id) exactly as the real
    registry does (platform is constant across one config entry).
    """

    def __init__(self, entries: list[_FakeRegistryEntry]) -> None:
        self.entities = {entry.entity_id: entry for entry in entries}
        self.updates: list[tuple[str, str]] = []

    def async_update_entity(self, entity_id: str, **kwargs) -> None:
        new_unique_id = kwargs["new_unique_id"]
        entry = self.entities[entity_id]
        if any(
            other is not entry
            and other.domain == entry.domain
            and other.unique_id == new_unique_id
            for other in self.entities.values()
        ):
            raise ValueError(f"Unique id '{new_unique_id}' is already in use")
        entry.unique_id = new_unique_id
        self.updates.append((entity_id, new_unique_id))


class _FakeDeviceRegistry:
    def __init__(self, device, update_error: Exception | None = None) -> None:
        self._device = device
        self._update_error = update_error
        self.updates: list[tuple[str, dict]] = []

    def async_get_device(self, identifiers=None, connections=None):
        if self._device is None:
            return None
        if identifiers and not (identifiers & self._device.identifiers):
            return None
        return self._device

    def async_update_device(self, device_id: str, **kwargs):
        self.updates.append((device_id, kwargs))
        if self._update_error is not None:
            raise self._update_error
        if "new_identifiers" in kwargs:
            self._device.identifiers = kwargs["new_identifiers"]
        return self._device


def _build_entry(
    *,
    version: int = 1,
    st_device_id: str | None = ST_DEVICE_ID,
    mac: str | None = "aa:bb:cc:dd:ee:ff",
) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.domain = DOMAIN
    entry.version = version
    entry.minor_version = 0
    entry.unique_id = OLD_HOST
    entry.title = "Living Room TV"
    data = {
        CONF_HOST: OLD_HOST,
        "name": "Living Room TV",
        "port": 8002,
        CONF_MAC: mac,
        CONF_TOKEN_FILE: TOKEN_PATH,
        "smartthings_entry_id": "st-entry-1",
    }
    if st_device_id is not None:
        data[CONF_SMARTTHINGS_DEVICE_ID] = st_device_id
    entry.data = data
    entry.options = {}
    return entry


def _entity_entries() -> list[_FakeRegistryEntry]:
    return [
        _FakeRegistryEntry(
            "media_player.living_room_tv", f"{OLD_HOST}_media_player"
        ),
        _FakeRegistryEntry("sensor.living_room_tv_state", f"{OLD_HOST}_state"),
        _FakeRegistryEntry(
            "select.living_room_tv_artwork", f"{OLD_HOST}_artwork"
        ),
    ]


async def _build_and_run(entry, entity_entries, device=None, device_error=None):
    """Run `async_migrate_entry` against fake registries."""
    hass = MagicMock()
    entity_registry = _FakeEntityRegistry(entity_entries)
    device_registry = _FakeDeviceRegistry(device, update_error=device_error)

    with (
        patch.object(integration.er, "async_get", return_value=entity_registry),
        patch.object(
            integration.er,
            "async_entries_for_config_entry",
            return_value=list(entity_registry.entities.values()),
        ),
        patch.object(integration.dr, "async_get", return_value=device_registry),
    ):
        result = await async_migrate_entry(hass, entry)

    return result, hass, entity_registry, device_registry


# =========================================================================
# Entry version + happy-path migration
# =========================================================================


class TestMigrationVersion:
    def test_config_entry_version_is_two(self) -> None:
        from samsung_frame_art_v2.config_flow import SamsungFrameArtConfigFlow

        assert CONFIG_ENTRY_VERSION == 2
        assert SamsungFrameArtConfigFlow.VERSION == CONFIG_ENTRY_VERSION

    @pytest.mark.asyncio
    async def test_already_migrated_entry_is_left_alone(self) -> None:
        entry = _build_entry(version=2)
        hass = MagicMock()
        assert await async_migrate_entry(hass, entry) is True
        hass.config_entries.async_update_entry.assert_not_called()


class TestEntityUniqueIdRewrite:
    @pytest.mark.asyncio
    async def test_unique_ids_are_rerooted_preserving_entity_ids(self) -> None:
        entry = _build_entry()
        entries = _entity_entries()

        hass = MagicMock()
        entity_registry = _FakeEntityRegistry(entries)
        with (
            patch.object(
                integration.er, "async_get", return_value=entity_registry
            ),
            patch.object(
                integration.er,
                "async_entries_for_config_entry",
                return_value=list(entity_registry.entities.values()),
            ),
            patch.object(
                integration.dr, "async_get", return_value=_FakeDeviceRegistry(None)
            ),
        ):
            assert await async_migrate_entry(hass, entry) is True

        assert entity_registry.entities[
            "media_player.living_room_tv"
        ].unique_id == f"{ST_DEVICE_ID}_media_player"
        assert entity_registry.entities[
            "sensor.living_room_tv_state"
        ].unique_id == f"{ST_DEVICE_ID}_state"
        assert entity_registry.entities[
            "select.living_room_tv_artwork"
        ].unique_id == f"{ST_DEVICE_ID}_artwork"
        # entity_ids (and therefore recorder history) are untouched.
        assert set(entity_registry.entities) == {
            "media_player.living_room_tv",
            "sensor.living_room_tv_state",
            "select.living_room_tv_artwork",
        }

    @pytest.mark.asyncio
    async def test_foreign_unique_ids_are_left_alone(self) -> None:
        entry = _build_entry()
        entries = _entity_entries()
        entries.append(
            _FakeRegistryEntry("sensor.something_else", "already_migrated_state")
        )
        result, _hass, registry, _dr = await _build_and_run(entry, entries)

        assert result is True
        assert (
            registry.entities["sensor.something_else"].unique_id
            == "already_migrated_state"
        )

    @pytest.mark.asyncio
    async def test_collision_is_skipped_not_fatal(self) -> None:
        """A pre-existing target unique_id must not abort the migration."""
        entry = _build_entry()
        entries = _entity_entries()
        # A stale duplicate already owns the post-migration unique_id.
        entries.append(
            _FakeRegistryEntry(
                "sensor.living_room_tv_state_2", f"{ST_DEVICE_ID}_state"
            )
        )
        result, _hass, registry, _dr = await _build_and_run(entry, entries)

        assert result is True
        # The colliding one keeps its old id ...
        assert (
            registry.entities["sensor.living_room_tv_state"].unique_id
            == f"{OLD_HOST}_state"
        )
        # ... but everything else still migrated.
        assert (
            registry.entities["media_player.living_room_tv"].unique_id
            == f"{ST_DEVICE_ID}_media_player"
        )

    @pytest.mark.asyncio
    async def test_same_key_in_another_domain_is_not_a_collision(self) -> None:
        """The registry keys uniqueness on (domain, platform, unique_id).

        A `switch.x` holding `{st_id}_state` must not block `sensor.x` from
        migrating to the same string — they are different registry keys.
        """
        entry = _build_entry()
        entries = _entity_entries()
        entries.append(
            _FakeRegistryEntry("switch.living_room_tv_state", f"{ST_DEVICE_ID}_state")
        )
        result, _hass, registry, _dr = await _build_and_run(entry, entries)

        assert result is True
        assert (
            registry.entities["sensor.living_room_tv_state"].unique_id
            == f"{ST_DEVICE_ID}_state"
        )


class TestDeviceRegistryMigration:
    @pytest.mark.asyncio
    async def test_device_identifiers_are_rerooted_with_mac_connections(
        self,
    ) -> None:
        entry = _build_entry()
        device = SimpleNamespace(
            id="dev-1", identifiers={(DOMAIN, OLD_HOST)}, connections=set()
        )
        result, _hass, _registry, device_registry = await _build_and_run(
            entry, _entity_entries(), device=device
        )

        assert result is True
        assert len(device_registry.updates) == 1
        device_id, kwargs = device_registry.updates[0]
        assert device_id == "dev-1"
        assert kwargs["new_identifiers"] == {(DOMAIN, ST_DEVICE_ID)}
        assert kwargs["merge_connections"] == {
            ("mac", "aa:bb:cc:dd:ee:ff")
        }

    @pytest.mark.asyncio
    async def test_no_mac_means_no_connections_written(self) -> None:
        entry = _build_entry(mac=None)
        device = SimpleNamespace(
            id="dev-1", identifiers={(DOMAIN, OLD_HOST)}, connections=set()
        )
        _result, _hass, _registry, device_registry = await _build_and_run(
            entry, _entity_entries(), device=device
        )

        _device_id, kwargs = device_registry.updates[0]
        assert "merge_connections" not in kwargs

    @pytest.mark.asyncio
    async def test_device_collision_does_not_brick_the_entry(
        self, caplog
    ) -> None:
        """A second device already owning the target identifier is survivable.

        `_validate_identifiers` / `_validate_connections` raise
        HomeAssistantError subclasses, and `ConfigEntry.async_migrate` turns
        any escaping exception into MIGRATION_ERROR — which would delete the
        TV and all its entities from Home Assistant. A stale device page is
        the far cheaper failure.
        """
        from homeassistant.helpers.device_registry import (
            DeviceIdentifierCollisionError,
        )

        entry = _build_entry()
        device = SimpleNamespace(
            id="dev-1", identifiers={(DOMAIN, OLD_HOST)}, connections=set()
        )
        entries = _entity_entries()

        with caplog.at_level("WARNING"):
            result, hass, registry, device_registry = await _build_and_run(
                entry,
                entries,
                device=device,
                device_error=DeviceIdentifierCollisionError(
                    {(DOMAIN, ST_DEVICE_ID)}, SimpleNamespace(id="dev-2")
                ),
            )

        assert result is True
        assert "Device registry update skipped during migration" in caplog.text
        # The entity rewrite still happened ...
        assert (
            registry.entities["media_player.living_room_tv"].unique_id
            == f"{ST_DEVICE_ID}_media_player"
        )
        # ... and the entry still reached version 2 with the new unique_id.
        kwargs = hass.config_entries.async_update_entry.call_args.kwargs
        assert kwargs["unique_id"] == ST_DEVICE_ID
        assert kwargs["version"] == 2

    @pytest.mark.asyncio
    async def test_missing_device_is_not_created(self) -> None:
        entry = _build_entry()
        _result, _hass, _registry, device_registry = await _build_and_run(
            entry, _entity_entries(), device=None
        )
        assert device_registry.updates == []

    @pytest.mark.asyncio
    async def test_resetup_after_migration_finds_the_same_device(self) -> None:
        """The post-migration lookup key must be what migration wrote.

        If `get_device_info` and `coordinator._get_device_id` disagreed with
        the migration, HA would create a SECOND device for the same TV.
        """
        entry = _build_entry()
        device = SimpleNamespace(
            id="dev-1", identifiers={(DOMAIN, OLD_HOST)}, connections=set()
        )
        _result, _hass, _registry, device_registry = await _build_and_run(
            entry, _entity_entries(), device=device
        )

        entry.data = {**entry.data}
        coordinator = MagicMock()
        coordinator.mac = None
        info = get_device_info(coordinator, entry)
        assert info["identifiers"] == {(DOMAIN, ST_DEVICE_ID)}
        assert device_registry.async_get_device(
            identifiers=info["identifiers"]
        ) is device


class TestMigrationSafety:
    @pytest.mark.asyncio
    async def test_missing_smartthings_id_degrades_to_a_no_op(self) -> None:
        """No device id: keep host identity, bump the version, do NOT fail.

        Returning False here would put the entry in a migration-error state
        and take the TV out of Home Assistant entirely.
        """
        entry = _build_entry(st_device_id=None)
        result, hass, registry, device_registry = await _build_and_run(
            entry, _entity_entries()
        )

        assert result is True
        assert registry.updates == []
        assert device_registry.updates == []
        hass.config_entries.async_update_entry.assert_called_once()
        kwargs = hass.config_entries.async_update_entry.call_args.kwargs
        assert kwargs["version"] == 2
        assert "unique_id" not in kwargs

    @pytest.mark.asyncio
    async def test_token_file_path_is_not_rewritten(self) -> None:
        """Migrated entries keep the host-based token file (no re-pairing)."""
        entry = _build_entry()
        _result, hass, _registry, _dr = await _build_and_run(entry, _entity_entries())

        kwargs = hass.config_entries.async_update_entry.call_args.kwargs
        assert kwargs["unique_id"] == ST_DEVICE_ID
        assert kwargs["version"] == 2
        # No data rewrite at all -> the stored token_file survives verbatim.
        assert "data" not in kwargs or kwargs["data"][CONF_TOKEN_FILE] == TOKEN_PATH
        assert entry.data[CONF_TOKEN_FILE] == TOKEN_PATH

    @pytest.mark.asyncio
    async def test_new_entries_get_a_device_id_based_token_path(self) -> None:
        """New entries never encode an IP in the token filename."""
        hass = MagicMock()
        hass.config.path = lambda name: f"/config/{name}"
        path = token_file_path(hass, ST_DEVICE_ID)
        assert OLD_HOST.replace(".", "_") not in path
        assert ST_DEVICE_ID.replace("-", "_") in path


# =========================================================================
# The identity construction sites
# =========================================================================


class TestIdentityRoot:
    def test_identity_root_prefers_the_smartthings_device_id(self) -> None:
        assert (
            identity_root(
                {CONF_HOST: OLD_HOST, CONF_SMARTTHINGS_DEVICE_ID: ST_DEVICE_ID}
            )
            == ST_DEVICE_ID
        )

    def test_identity_root_falls_back_to_host(self) -> None:
        """Matches the no-op migration branch, so ids stay consistent."""
        assert identity_root({CONF_HOST: OLD_HOST}) == OLD_HOST
        assert (
            identity_root({CONF_HOST: OLD_HOST, CONF_SMARTTHINGS_DEVICE_ID: ""})
            == OLD_HOST
        )

    def test_entity_unique_ids_use_the_identity_root(self) -> None:
        entry = _build_entry()
        assert (
            FrameTVEntity._build_unique_id(entry, "media_player")
            == f"{ST_DEVICE_ID}_media_player"
        )

    def test_entity_unique_ids_fall_back_to_host(self) -> None:
        entry = _build_entry(st_device_id=None)
        assert (
            FrameTVEntity._build_unique_id(entry, "media_player")
            == f"{OLD_HOST}_media_player"
        )

    def test_coordinator_token_path_prefers_the_stored_one(self) -> None:
        """Migrated entries must keep pairing against the same token file."""
        from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

        hass = MagicMock()
        hass.config.path = lambda name: f"/config/{name}"
        entry = _build_entry()
        coordinator = SamsungFrameCoordinator(hass, entry)
        assert coordinator._token_file == TOKEN_PATH

    def test_coordinator_derives_a_token_path_when_none_is_stored(self) -> None:
        from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

        hass = MagicMock()
        hass.config.path = lambda name: f"/config/{name}"
        entry = _build_entry()
        entry.data = {
            key: value
            for key, value in entry.data.items()
            if key != CONF_TOKEN_FILE
        }
        coordinator = SamsungFrameCoordinator(hass, entry)
        assert coordinator._token_file == token_file_path(hass, ST_DEVICE_ID)

    def test_coordinator_device_lookup_uses_the_identity_root(self) -> None:
        from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

        coordinator = SamsungFrameCoordinator.__new__(SamsungFrameCoordinator)
        coordinator.hass = MagicMock()
        coordinator.entry = MagicMock(entry_id="entry-1")
        coordinator._host = OLD_HOST
        coordinator._identity_root = ST_DEVICE_ID
        coordinator._device_id = None

        device = SimpleNamespace(id="dev-1")
        # Older HA: only async_get_device exists.
        registry = MagicMock(spec=["async_get_device"])
        registry.async_get_device.return_value = device

        with patch(
            "samsung_frame_art_v2.coordinator.dr.async_get", return_value=registry
        ):
            assert coordinator._get_device_id() == "dev-1"

        registry.async_get_device.assert_called_once_with(
            identifiers={(DOMAIN, ST_DEVICE_ID)}
        )

    def test_device_lookup_prefers_the_entry_scoped_api(self) -> None:
        """v3.7.1: async_get_device(identifiers=) is deprecated (HA 2027.8)."""
        from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

        coordinator = SamsungFrameCoordinator.__new__(SamsungFrameCoordinator)
        coordinator.hass = MagicMock()
        coordinator.entry = MagicMock(entry_id="entry-1")
        coordinator._identity_root = ST_DEVICE_ID
        coordinator._device_id = None
        registry = MagicMock(
            spec=["async_get_device", "async_get_device_by_identifier"]
        )
        registry.async_get_device_by_identifier.return_value = SimpleNamespace(
            id="dev-2"
        )
        with patch(
            "samsung_frame_art_v2.coordinator.dr.async_get", return_value=registry
        ):
            assert coordinator._get_device_id() == "dev-2"
        registry.async_get_device_by_identifier.assert_called_once_with(
            (DOMAIN, ST_DEVICE_ID), "entry-1"
        )
        registry.async_get_device.assert_not_called()


# =========================================================================
# v3.7 — SmartThings removed; identities of existing entries must not move
# =========================================================================


TV_UUID = "0a1b2c3d-0000-1111-2222-333344445555"


class TestIdentityStableWithoutSmartThings:
    """A v3.3-v3.6 entry keeps its SmartThings-rooted identity in v3.7."""

    def test_stored_smartthings_id_still_roots_every_identity(self) -> None:
        entry = _build_entry(version=CONFIG_ENTRY_VERSION)
        entry.data = {
            **entry.data,
            # Even an entry that later gained a uuid or an IP Control token
            # must keep its SmartThings root.
            "tv_uuid": TV_UUID,
            "ip_control_token": "fake-token",
        }
        assert identity_root(entry.data) == ST_DEVICE_ID
        assert (
            FrameTVEntity._build_unique_id(entry, "media_player")
            == f"{ST_DEVICE_ID}_media_player"
        )
        coordinator = MagicMock()
        coordinator.mac = None
        assert get_device_info(coordinator, entry)["identifiers"] == {
            (DOMAIN, ST_DEVICE_ID)
        }

    def test_new_entries_root_on_the_tv_uuid(self) -> None:
        data = {CONF_HOST: OLD_HOST, "tv_uuid": TV_UUID}
        assert identity_root(data) == TV_UUID

    @pytest.mark.asyncio
    async def test_current_version_entry_is_not_migrated_or_rewritten(
        self,
    ) -> None:
        entry = _build_entry(version=CONFIG_ENTRY_VERSION)
        before = dict(entry.data)
        hass = MagicMock()
        assert await async_migrate_entry(hass, entry) is True
        hass.config_entries.async_update_entry.assert_not_called()
        assert entry.data == before

    @pytest.mark.asyncio
    async def test_setup_never_rewrites_the_stored_smartthings_keys(self) -> None:
        from samsung_frame_art_v2 import async_setup_entry

        entry = _build_entry(version=CONFIG_ENTRY_VERSION)
        before = dict(entry.data)
        hass = MagicMock()
        hass.data = {}
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        with patch.object(integration, "SamsungFrameCoordinator") as cls, patch.object(
            integration.ir, "async_delete_issue"
        ):
            cls.return_value.async_config_entry_first_refresh = AsyncMock()
            assert await async_setup_entry(hass, entry) is True
        hass.config_entries.async_update_entry.assert_not_called()
        assert entry.data == before

    def test_coordinator_device_lookup_still_uses_the_smartthings_id(self) -> None:
        from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

        hass = MagicMock()
        hass.config.path = lambda name: f"/config/{name}"
        coordinator = SamsungFrameCoordinator(
            hass, _build_entry(version=CONFIG_ENTRY_VERSION)
        )
        assert coordinator._identity_root == ST_DEVICE_ID
        assert coordinator._token_file == TOKEN_PATH


# =========================================================================
# P#16 — WebSocket pairing loss becomes a Repairs issue
# =========================================================================


class TestWebSocketPairingIssue:
    """A TV that refuses the handshake must SAY so, not just go quiet."""

    @staticmethod
    def _coordinator():
        from samsung_frame_art_v2.coordinator import SamsungFrameCoordinator

        hass = MagicMock()
        hass.config.path = lambda name: f"/config/{name}"
        return SamsungFrameCoordinator(hass, _build_entry())

    def test_timeout_classification(self) -> None:
        from samsung_frame_art_v2.api.websocket import _is_pairing_failure
        from samsung_frame_art_v2.samsungtvws.exceptions import (
            ConnectionFailure,
            UnauthorizedError,
        )

        assert _is_pairing_failure(
            ConnectionFailure({"event": "ms.channel.timeOut"})
        )
        assert _is_pairing_failure(UnauthorizedError({"event": "whatever"}))
        # An unreachable TV is a different problem with a different fix.
        assert not _is_pairing_failure(OSError("no route to host"))
        assert not _is_pairing_failure(ConnectionFailure({"event": "ms.error"}))

    def test_issue_is_raised_only_after_three_refusals(self) -> None:
        coordinator = self._coordinator()

        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_create_issue"
        ) as create_issue:
            coordinator._on_ws_pairing_failure(1)
            coordinator._on_ws_pairing_failure(2)
            assert create_issue.call_count == 0
            coordinator._on_ws_pairing_failure(3)
            coordinator._on_ws_pairing_failure(4)

        assert create_issue.call_count == 1
        kwargs = create_issue.call_args.kwargs
        assert kwargs["translation_key"] == "websocket_unauthorized"
        assert kwargs["is_fixable"] is False
        # The remediation text names the exact file to delete.
        assert kwargs["translation_placeholders"]["token_file"] == TOKEN_PATH
        assert create_issue.call_args.args[2] == "websocket_unauthorized_entry-1"

    def test_successful_connect_clears_the_issue(self) -> None:
        coordinator = self._coordinator()
        coordinator._ws_pairing_issue_active = True

        with patch(
            "samsung_frame_art_v2.coordinator.ir.async_delete_issue"
        ) as delete_issue:
            coordinator._on_connection_change(True)

        assert delete_issue.called
        assert coordinator._ws_pairing_issue_active is False

    @pytest.mark.asyncio
    async def test_manager_counts_consecutive_refusals(self) -> None:
        from samsung_frame_art_v2.api.websocket import (
            WebSocketConfig,
            WebSocketManager,
        )
        from samsung_frame_art_v2.samsungtvws.exceptions import ConnectionFailure

        seen: list[int] = []
        hass = MagicMock()
        manager = WebSocketManager(
            hass,
            WebSocketConfig(host="192.168.1.30"),
            on_pairing_failure=seen.append,
        )
        manager._backoff = MagicMock()
        manager._backoff.is_in_backoff = False
        manager._backoff.record_failure.return_value = 1.0
        manager._async_disconnect = AsyncMock()
        manager._create_clients = MagicMock(
            side_effect=ConnectionFailure({"event": "ms.channel.timeOut"})
        )

        async def _executor(func, *args):
            return func(*args)

        hass.async_add_executor_job = _executor

        for _ in range(3):
            assert await manager._async_connect() is False

        assert seen == [1, 2, 3]
        assert manager.pairing_failure_streak == 3
