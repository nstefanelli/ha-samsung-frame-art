"""Regression tests for WebSocketManager connection lifecycle.

Covers the 2026-07-05 review findings:
- C1: connect() must not report success (or reset backoff) unless the
  connections actually established — handshake failures inside the listen
  tasks used to be invisible.
- C2: reconnect paths must tear down the previous clients/tasks, and
  ArtModeAPI must always drive the *live* art client, not a cached one.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from unittest.mock import AsyncMock, MagicMock

import pytest

from samsung_frame_art_v2.api.websocket import WebSocketManager, WebSocketConfig
from samsung_frame_art_v2.api.art_mode import ArtModeAPI


class FakeHass:
    """Minimal hass stand-in for WebSocketManager."""

    def __init__(self) -> None:
        self.loop = asyncio.get_event_loop()

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


class FakeClient:
    """Fake samsungtvws async client."""

    def __init__(self, fail_connect: bool = False) -> None:
        self.fail_connect = fail_connect
        self.closed = False
        self.callbacks: dict = {}
        self._recv_loop: asyncio.Task | None = None
        # Transport truth, independent of the manager's _is_connected flag
        self.alive = True
        self.sent: list = []
        self.send_error: BaseException | None = None

    def set_callback(self, event, cb) -> None:
        self.callbacks[event] = cb

    def is_alive(self) -> bool:
        return self.alive

    async def send_command(self, command) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(command)

    async def start_listening(self) -> bool:
        if self.fail_connect:
            raise ConnectionRefusedError("TV unreachable")
        # Mimic the vendored lib: spawn a recv loop that runs until closed
        self._stop = asyncio.Event()
        self._recv_loop = asyncio.ensure_future(self._stop.wait())
        return True

    async def close(self) -> None:
        self.closed = True
        if self._recv_loop is not None:
            self._stop.set()
            await self._recv_loop
            self._recv_loop = None


def _make_manager(clients: list[FakeClient], **kwargs) -> WebSocketManager:
    """Build a manager whose _create_clients pops fake client pairs."""
    manager = WebSocketManager(
        FakeHass(),
        WebSocketConfig(host="127.0.0.1", connect_timeout=1.0),
        **kwargs,
    )
    manager._create_clients = lambda: (clients.pop(0), clients.pop(0))
    return manager


class TestConnectEstablishment:
    """C1: connect() reflects real connection state."""

    @pytest.mark.asyncio
    async def test_connect_failure_returns_false_and_records_backoff(self) -> None:
        """A handshake failure must not leave the manager 'connected'."""
        changes: list[bool] = []
        manager = _make_manager(
            [FakeClient(fail_connect=True), FakeClient()],
            on_connection_change=changes.append,
        )

        assert await manager.connect() is False
        assert manager.is_connected is False
        assert manager._backoff.failure_count == 1
        assert True not in changes

    @pytest.mark.asyncio
    async def test_connect_success_marks_connected(self) -> None:
        changes: list[bool] = []
        manager = _make_manager(
            [FakeClient(), FakeClient()],
            on_connection_change=changes.append,
        )

        assert await manager.connect() is True
        assert manager.is_connected is True
        assert manager._backoff.failure_count == 0
        assert changes == [True]

        await manager.disconnect()
        assert manager.is_connected is False

    @pytest.mark.asyncio
    async def test_art_handshake_failure_also_fails_connect(self) -> None:
        """The second (art) connection failing must fail the whole connect.

        `connect()` reports full-session truth: with the art channel down
        there is no art data, so the session is not "connected" — even
        though the remote channel survives in degraded mode (C18, see
        TestC18RemoteChannelSurvivesArtFailure).
        """
        manager = _make_manager([FakeClient(), FakeClient(fail_connect=True)])

        assert await manager.connect() is False
        assert manager.is_connected is False
        assert manager._backoff.failure_count == 1

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_concurrent_connects_create_one_client_pair(self) -> None:
        changes: list[bool] = []
        clients = [FakeClient(), FakeClient()]
        manager = _make_manager(
            clients,
            on_connection_change=changes.append,
        )

        assert await asyncio.gather(manager.connect(), manager.connect()) == [
            True,
            True,
        ]
        assert clients == []
        assert changes == [True]

        await manager.disconnect()


class TestReconnectTeardown:
    """C2: reconnects fully tear down the previous connection."""

    @pytest.mark.asyncio
    async def test_reconnect_closes_previous_clients_and_tasks(self) -> None:
        first_remote, first_art = FakeClient(), FakeClient()
        second_remote, second_art = FakeClient(), FakeClient()
        manager = _make_manager([first_remote, first_art, second_remote, second_art])

        assert await manager.connect() is True
        first_remote_task = manager._remote_task
        first_art_task = manager._art_task

        # Simulate connection death (recv loop exit flips the flag, closes nothing)
        manager._mark_dead("test")
        assert manager.is_connected is False
        assert first_remote.closed is False  # this is the leak being tested

        # Next connect must clean up the dead session first
        assert await manager.connect() is True
        assert first_remote.closed is True
        assert first_art.closed is True
        assert first_remote_task.done()
        assert first_art_task.done()
        assert manager.remote is second_remote
        assert manager.art is second_art

        await manager.disconnect()


class TestArtModeAPILiveClient:
    """C2: ArtModeAPI resolves the live art client per call."""

    def test_art_api_tracks_manager_client(self) -> None:
        manager = MagicMock()
        api = ArtModeAPI(manager)

        old_client = MagicMock()
        manager.art = old_client
        assert api._art is old_client
        assert api.is_available is True

        # Reconnect swaps the client — the wrapper must follow
        new_client = MagicMock()
        manager.art = new_client
        assert api._art is new_client

        # Disconnected — the wrapper must report unavailable, not use a stale client
        manager.art = None
        assert api._art is None
        assert api.is_available is False

    @pytest.mark.asyncio
    async def test_art_api_noops_when_disconnected(self) -> None:
        manager = MagicMock()
        manager.art = None
        api = ArtModeAPI(manager)

        data = await api.check_status_only()
        assert data.art_mode_status == "unavailable"
        assert await api.select_artwork("content_123") is False


class TestDisconnectSerialization:
    """W#3: disconnect() must serialize against an in-flight connect()."""

    @pytest.mark.asyncio
    async def test_disconnect_waits_for_inflight_connect(self) -> None:
        gate = asyncio.Event()

        class SlowClient(FakeClient):
            async def start_listening(self) -> bool:
                await gate.wait()
                return await super().start_listening()

        remote, art = SlowClient(), FakeClient()
        manager = _make_manager([remote, art])

        connect_task = asyncio.ensure_future(manager.connect())
        await asyncio.sleep(0.02)  # connect() is now blocked mid-handshake

        disconnect_task = asyncio.ensure_future(manager.disconnect())
        await asyncio.sleep(0.02)

        # Must be queued behind the connect lock, not tearing down clients
        # from under the handshake.
        assert not disconnect_task.done()
        assert manager.is_connected is False

        gate.set()
        assert await connect_task is True
        await disconnect_task

        # Final state is consistent: nothing left half-built.
        assert manager.is_connected is False
        assert manager.remote is None
        assert manager.art is None
        assert remote.closed is True
        assert art.closed is True

    @pytest.mark.asyncio
    async def test_connect_internal_teardown_does_not_deadlock(self) -> None:
        """_async_connect's pre-teardown must not re-acquire the lock."""
        manager = _make_manager([FakeClient(), FakeClient(), FakeClient(), FakeClient()])

        assert await asyncio.wait_for(manager.connect(), timeout=1) is True
        manager._mark_dead("test")
        assert await asyncio.wait_for(manager.connect(), timeout=1) is True

        await asyncio.wait_for(manager.disconnect(), timeout=1)

    @pytest.mark.asyncio
    async def test_reconnect_does_not_deadlock(self) -> None:
        manager = _make_manager([FakeClient(), FakeClient(), FakeClient(), FakeClient()])

        assert await asyncio.wait_for(manager.connect(), timeout=1) is True
        assert await asyncio.wait_for(manager.reconnect(), timeout=1) is True
        assert manager.is_connected is True

        await asyncio.wait_for(manager.disconnect(), timeout=1)

    @pytest.mark.asyncio
    async def test_reconnect_is_atomic_under_one_lock(self) -> None:
        """A connect() racing reconnect() must not slip in between."""
        clients = [FakeClient(), FakeClient(), FakeClient(), FakeClient()]
        manager = _make_manager(clients)

        assert await manager.connect() is True
        results = await asyncio.gather(manager.reconnect(), manager.connect())
        assert results == [True, True]
        # Exactly one new pair was created (reconnect's), not two.
        assert len(clients) == 0
        assert manager.is_connected is True

        await manager.disconnect()


class TestSendKeyTransportGate:
    """W#2: send_key/run_app gate on transport truth, never auto-reopen."""

    @pytest.mark.asyncio
    async def test_send_key_dead_transport_returns_false(self) -> None:
        manager = _make_manager([FakeClient(), FakeClient()])
        assert await manager.connect() is True

        remote = manager.remote
        remote.alive = False  # socket died; the manager flag still lags

        assert await manager.send_key("KEY_POWER") is False
        # The vendored auto-reopen lives inside send_command — never reached.
        assert remote.sent == []
        # Lagging flag corrected
        assert manager.is_connected is False

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_send_key_marks_dead_on_transport_error(self) -> None:
        manager = _make_manager([FakeClient(), FakeClient()])
        assert await manager.connect() is True

        manager.remote.send_error = OSError("broken pipe")

        assert await manager.send_key("KEY_POWER") is False
        assert manager.is_connected is False

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_send_key_success_sends_remote_control_command(self) -> None:
        manager = _make_manager([FakeClient(), FakeClient()])
        assert await manager.connect() is True

        assert await manager.send_key("KEY_POWER") is True
        payload = json.loads(manager.remote.sent[0].get_payload())
        assert payload["method"] == "ms.remote.control"
        assert payload["params"]["DataOfCmd"] == "KEY_POWER"

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_run_app_emits_launch_command(self) -> None:
        """W#1: run_app must not call a nonexistent client method."""
        manager = _make_manager([FakeClient(), FakeClient()])
        assert await manager.connect() is True

        assert await manager.run_app("3201907018807") is True
        payload = json.loads(manager.remote.sent[0].get_payload())
        assert payload["method"] == "ms.channel.emit"
        assert payload["params"]["event"] == "ed.apps.launch"
        assert payload["params"]["to"] == "host"
        assert payload["params"]["data"]["appId"] == "3201907018807"
        assert payload["params"]["data"]["action_type"] == "DEEP_LINK"

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_run_app_dead_transport_returns_false(self) -> None:
        manager = _make_manager([FakeClient(), FakeClient()])
        assert await manager.connect() is True

        remote = manager.remote
        remote.alive = False

        assert await manager.run_app("3201907018807") is False
        assert remote.sent == []
        assert manager.is_connected is False

        await manager.disconnect()


class TestVendoredConnectionHardening:
    """W#7/W#10/W#11/W#14/W#29 in the vendored samsungtvws tree."""

    @pytest.mark.asyncio
    async def test_close_clears_recv_loop_after_abnormal_death(self) -> None:
        from samsung_frame_art_v2.samsungtvws.async_connection import (
            SamsungTVWSAsyncConnection,
        )

        conn = SamsungTVWSAsyncConnection("127.0.0.1", endpoint="test")
        socket = MagicMock()
        socket.close = AsyncMock()
        conn.connection = socket
        conn.is_alive = MagicMock(return_value=True)

        async def _boom() -> None:
            raise RuntimeError("recv loop died")

        conn._recv_loop = asyncio.ensure_future(_boom())
        await asyncio.sleep(0)

        await conn.close()  # must not raise

        assert conn._recv_loop is None
        assert conn.connection is None

    def test_is_alive_false_when_closing(self) -> None:
        from websockets.protocol import State

        from samsung_frame_art_v2.samsungtvws.async_connection import (
            SamsungTVWSAsyncConnection,
        )

        conn = SamsungTVWSAsyncConnection("127.0.0.1", endpoint="test")
        conn.connection = MagicMock()

        conn.connection.state = State.OPEN
        assert conn.is_alive() is True

        conn.connection.state = State.CLOSING
        assert conn.is_alive() is False

    @pytest.mark.asyncio
    async def test_send_art_request_displaces_pending_future(self) -> None:
        from samsung_frame_art_v2.samsungtvws.async_art import SamsungTVAsyncArt

        art = SamsungTVAsyncArt(host="127.0.0.1")
        art.start_listening = AsyncMock(return_value=False)
        art.send_command = AsyncMock()

        orphan: asyncio.Future = asyncio.Future()
        art.pending_requests["favorite_changed"] = orphan

        await art._send_art_request(
            {"request": "set_favourite"},
            wait_for_event="favorite_changed",
            timeout=0.01,
        )

        # Displaced, not cancelled: a CancelledError here would escape the
        # displaced caller's wait_for and blow out of the service handler.
        assert orphan.done() is True
        assert orphan.cancelled() is False
        assert isinstance(orphan.exception(), asyncio.TimeoutError)

    @pytest.mark.asyncio
    async def test_displaced_caller_fails_like_a_normal_timeout(self) -> None:
        """The loser of a key collision must see None, never CancelledError."""
        from samsung_frame_art_v2.samsungtvws.async_art import SamsungTVAsyncArt

        art = SamsungTVAsyncArt(host="127.0.0.1")
        art.start_listening = AsyncMock(return_value=False)
        art.send_command = AsyncMock()

        first = asyncio.ensure_future(
            art._send_art_request(
                {"request": "set_favourite"},
                wait_for_event="favorite_changed",
                timeout=30,
            )
        )
        await asyncio.sleep(0.01)  # first is now parked on its future
        assert "favorite_changed" in art.pending_requests

        second = asyncio.ensure_future(
            art._send_art_request(
                {"request": "set_favourite"},
                wait_for_event="favorite_changed",
                timeout=0.05,
            )
        )

        assert await first is None  # clean failure, no CancelledError
        # The displaced caller must not have torn out the winner's future
        assert await second is None
        assert art.pending_requests == {}

    def test_token_file_written_atomically_with_safe_perms(self, tmp_path) -> None:
        from samsung_frame_art_v2.samsungtvws.async_connection import (
            _write_token_file,
        )

        token_file = tmp_path / "token"
        _write_token_file(str(token_file), "abc123")

        assert token_file.read_text() == "abc123"
        assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
        # No temp files left behind
        assert [p.name for p in tmp_path.iterdir()] == ["token"]

    def test_read_token_file_strips_trailing_newline(self, tmp_path) -> None:
        from samsung_frame_art_v2.samsungtvws.async_connection import _read_token_file

        token_file = tmp_path / "token"
        token_file.write_text("abc123\n")

        assert _read_token_file(str(token_file)) == "abc123"


class TestArtModeAPITransportGate:
    """is_available must gate on the art socket, not just the manager flag."""

    @pytest.mark.asyncio
    async def test_dead_art_socket_blocks_every_call(self) -> None:
        manager = MagicMock()
        manager.is_connected = True  # lagging flag: monitor hasn't run yet
        art = MagicMock()
        art.is_alive.return_value = False
        art.open = AsyncMock()
        art.get_artmode = AsyncMock(return_value="on")
        art.start_listening = AsyncMock()
        manager.art = art
        api = ArtModeAPI(manager)

        assert api.is_available is False

        # Nothing may touch the client — vendored async_art.start_listening
        # would call open() and hand the TV a brand-new, untracked socket.
        assert (await api.check_status_only()).art_mode_status == "unavailable"
        assert (await api.fetch_all()).art_mode_status == "unavailable"
        assert await api.select_artwork("content_1") is False
        assert await api.set_photo_filter("content_1", "filter_1") is False
        assert await api.set_motion_sensitivity("high") is False
        art.open.assert_not_called()
        art.start_listening.assert_not_called()
        art.get_artmode.assert_not_called()

    def test_available_when_socket_alive(self) -> None:
        manager = MagicMock()
        manager.is_connected = True
        manager.art = MagicMock()
        manager.art.is_alive.return_value = True
        api = ArtModeAPI(manager)

        assert api.is_available is True


class TestArtModeAPIWrappers:
    """W#13: photo filter / motion sensitivity go through ArtModeAPI."""

    @pytest.mark.asyncio
    async def test_set_photo_filter_gated_and_returns_bool(self) -> None:
        manager = MagicMock()
        manager.is_connected = False
        manager.art = MagicMock()
        api = ArtModeAPI(manager)

        assert await api.set_photo_filter("content_1", "filter_1") is False
        manager.art.set_photo_filter.assert_not_called()

        manager.is_connected = True
        manager.art.set_photo_filter = AsyncMock(return_value={"filter_id": "f1"})
        assert await api.set_photo_filter("content_1", "filter_1") is True
        manager.art.set_photo_filter.assert_awaited_once_with("content_1", "filter_1")

    @pytest.mark.asyncio
    async def test_set_photo_filter_false_when_tv_never_answered(self) -> None:
        manager = MagicMock()
        manager.is_connected = True
        manager.art = MagicMock()
        manager.art.set_photo_filter = AsyncMock(return_value=None)
        api = ArtModeAPI(manager)

        assert await api.set_photo_filter("content_1", "filter_1") is False
        assert api.failure_count == 1

    @pytest.mark.asyncio
    async def test_set_motion_sensitivity_maps_friendly_names(self) -> None:
        manager = MagicMock()
        manager.is_connected = True
        manager.art = MagicMock()
        manager.art.set_motion_sensitivity = AsyncMock()
        api = ArtModeAPI(manager)

        assert await api.set_motion_sensitivity("high") is True
        manager.art.set_motion_sensitivity.assert_awaited_once_with("3")

        # Already-numeric TV values pass straight through
        manager.art.set_motion_sensitivity.reset_mock()
        assert await api.set_motion_sensitivity("1") is True
        manager.art.set_motion_sensitivity.assert_awaited_once_with("1")

    @pytest.mark.asyncio
    async def test_wrapper_failure_records_backoff(self) -> None:
        manager = MagicMock()
        manager.is_connected = True
        manager.art = MagicMock()
        manager.art.set_motion_sensitivity = AsyncMock(side_effect=OSError("dead"))
        api = ArtModeAPI(manager)

        assert await api.set_motion_sensitivity("high") is False
        assert api.failure_count == 1


class TestArtModeDataProvenance:
    """W→C#10: cached art data is labelled as such."""

    @pytest.mark.asyncio
    async def test_from_cache_flag(self) -> None:
        from samsung_frame_art_v2.api.art_mode import ArtModeData

        assert ArtModeData().from_cache is False

        manager = MagicMock()
        manager.is_connected = True
        manager.art = MagicMock()
        manager.art.get_artmode = AsyncMock(return_value="on")
        manager.art.available = AsyncMock(return_value=[])
        manager.art.get_current = AsyncMock(return_value=None)
        manager.art.get_slideshow_status = AsyncMock(return_value=None)
        manager.art.get_brightness = AsyncMock(return_value=5)
        manager.art.get_artmode_settings = AsyncMock(return_value={"value": "2"})
        api = ArtModeAPI(manager)

        live = await api.fetch_all()
        assert live.from_cache is False

        # Force backoff — the cached return path must be flagged
        api._backoff.record_failure()
        cached = await api.fetch_all()
        assert cached.from_cache is True


class TestC18RemoteChannelSurvivesArtFailure:
    """C18: a dead art channel must not disable the remote channel.

    On a 2025 Frame Pro the `com.samsung.art-app` channel can be
    unconnectable while the TV sits on a normal input, yet KEY_POWER — the
    key that *enters* art mode — only needs `samsung.remote.control`. The
    v3.3 both-channel gate threw away a perfectly working remote transport
    and made art mode unreachable (observed live 2026-08-23).

    The contract under test: an art-channel connect failure degrades to
    "remote usable, session not connected" instead of full teardown.
    `is_connected` (which gates art-data freshness and art-entity
    availability) must stay False.
    """

    @pytest.mark.asyncio
    async def test_send_key_works_when_art_channel_fails(self) -> None:
        remote, art = FakeClient(), FakeClient(fail_connect=True)
        manager = _make_manager([remote, art])

        assert await manager.connect() is False  # not a full session
        assert manager.is_connected is False  # art gating intact
        assert manager.remote_connected is True  # the new signal

        assert await manager.send_key("KEY_POWER") is True
        payload = json.loads(remote.sent[0].get_payload())
        assert payload["method"] == "ms.remote.control"
        assert payload["params"]["DataOfCmd"] == "KEY_POWER"

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_art_failure_closes_art_client_but_keeps_remote(self) -> None:
        remote, art = FakeClient(), FakeClient(fail_connect=True)
        manager = _make_manager([remote, art])

        await manager.connect()

        assert remote.closed is False
        assert art.closed is True
        assert manager.remote is remote
        assert manager.art is None

        await manager.disconnect()
        assert remote.closed is True
        assert manager.remote_connected is False

    @pytest.mark.asyncio
    async def test_art_failure_still_records_backoff(self) -> None:
        """Art retries must stay paced, and a backoff-blocked retry must
        not tear down the working remote channel."""
        remote, art = FakeClient(), FakeClient(fail_connect=True)
        manager = _make_manager([remote, art])

        await manager.connect()
        assert manager._backoff.failure_count == 1

        # Immediately retried connect is blocked by backoff...
        assert await manager.connect() is False
        # ...and the degraded remote channel survives it.
        assert manager.remote_connected is True
        assert remote.closed is False

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_remote_failure_is_still_a_full_failure(self) -> None:
        remote, art = FakeClient(fail_connect=True), FakeClient()
        manager = _make_manager([remote, art])

        assert await manager.connect() is False
        assert manager.remote_connected is False
        assert manager.remote is None
        assert await manager.send_key("KEY_POWER") is False

    @pytest.mark.asyncio
    async def test_degraded_remote_death_gates_send_key(self) -> None:
        """The live-transport check still applies in degraded mode."""
        remote, art = FakeClient(), FakeClient(fail_connect=True)
        manager = _make_manager([remote, art])
        await manager.connect()

        remote.alive = False
        assert await manager.send_key("KEY_POWER") is False
        assert remote.sent == []
        assert manager.remote_connected is False

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_full_connect_publishes_remote_connected_and_mark_dead_clears_it(
        self,
    ) -> None:
        manager = _make_manager([FakeClient(), FakeClient()])
        assert await manager.connect() is True
        assert manager.remote_connected is True

        manager._mark_dead("test")
        assert manager.remote_connected is False
        assert manager.is_connected is False

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_degraded_then_recovery_reconnects_fully(self) -> None:
        first_remote = FakeClient()
        manager = _make_manager(
            [first_remote, FakeClient(fail_connect=True), FakeClient(), FakeClient()]
        )

        await manager.connect()
        assert manager.remote_connected is True

        # Art channel comes back (e.g. the TV entered art mode): the next
        # allowed connect replaces the degraded session with a full one.
        manager._backoff.record_success()
        assert await manager.connect() is True
        assert first_remote.closed is True
        assert manager.is_connected is True
        assert manager.remote_connected is True

        await manager.disconnect()

    @pytest.mark.asyncio
    async def test_get_stats_reports_remote_channel(self) -> None:
        remote, art = FakeClient(), FakeClient(fail_connect=True)
        manager = _make_manager([remote, art])
        await manager.connect()

        stats = manager.get_stats()
        assert stats["is_connected"] is False
        assert stats["remote_connected"] is True

        await manager.disconnect()
