"""WebSocket connection manager with health monitoring.

Manages WebSocket connections to Samsung TV for remote control
and art mode operations. Features:
- Separate remote and art mode connections
- Connection health monitoring via activity tracking
- Automatic reconnection with exponential backoff
- Event callback dispatch to coordinator
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Callable, Any

from homeassistant.core import HomeAssistant
from websockets.exceptions import ConnectionClosed

from ..core.retry import ExponentialBackoff, BackoffConfig
from ..samsungtvws.async_remote import SamsungTVWSAsyncRemote
from ..samsungtvws.async_art import SamsungTVAsyncArt
from ..samsungtvws.command import SamsungTVCommand
from ..samsungtvws.event import MS_CHANNEL_TIMEOUT, MS_CHANNEL_UNAUTHORIZED
from ..samsungtvws.exceptions import ConnectionFailure, UnauthorizedError

_LOGGER = logging.getLogger(__name__)


def _is_pairing_failure(err: BaseException) -> bool:
    """Is this connect failure the TV refusing to talk to us at all?

    A Frame answers `ms.channel.timeOut` (or `ms.channel.unauthorized`) when
    the stored token is no longer accepted — the documented Living Room
    failure mode. It is indistinguishable from "unreachable" in the logs but
    needs a completely different fix (accept the prompt on the TV), so it is
    classified here and counted, rather than being lumped into the generic
    connection backoff (P#16).
    """
    if isinstance(err, UnauthorizedError):
        return True
    if isinstance(err, ConnectionFailure):
        for arg in err.args:
            if isinstance(arg, dict) and arg.get("event") in (
                MS_CHANNEL_TIMEOUT,
                MS_CHANNEL_UNAUTHORIZED,
            ):
                return True
    return False


@dataclass
class WebSocketConfig:
    """WebSocket connection configuration.

    Attributes:
        host: TV IP address
        port: WebSocket port (default 8002 for newer TVs)
        token_file: Path to token file for authentication
        name: Client name shown on TV
        connect_timeout: Connection timeout in seconds
    """

    host: str
    port: int = 8002
    token_file: str | None = None
    name: str = "HomeAssistant"
    # Frame TVs in art-mode standby can take >5s to answer the Samsung-level
    # handshake (observed 2026-07-05); keep this comfortably above that.
    connect_timeout: float = 15.0


class WebSocketManager:
    """Manages WebSocket connections to Samsung TV.

    Handles both remote control and art mode WebSocket connections
    with automatic health monitoring and reconnection.

    Key features:
    - Separate connections for remote control and art mode API
    - Activity tracking for stale connection detection
    - Exponential backoff on connection failures
    - Thread-safe event callback dispatch

    Example:
        def on_art_event(event, data):
            if event == "art_mode_changed":
                print(f"Art mode: {data['status']}")

        manager = WebSocketManager(
            hass,
            WebSocketConfig(host="192.168.1.100"),
            on_art_event=on_art_event,
        )

        await manager.connect()
        # ... use manager.remote and manager.art ...
        await manager.disconnect()
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config: WebSocketConfig,
        on_art_event: Callable[[str, dict], None] | None = None,
        on_connection_change: Callable[[bool], None] | None = None,
        on_pairing_failure: Callable[[int], None] | None = None,
    ):
        """Initialize WebSocket manager.

        Args:
            hass: Home Assistant instance
            config: WebSocket configuration
            on_art_event: Callback for art mode events (event_name, data)
            on_connection_change: Callback when connection state changes
            on_pairing_failure: Called with the consecutive-rejection count
                each time the TV refuses the handshake (P#16)
        """
        self._hass = hass
        self._config = config
        self._on_art_event = on_art_event
        self._on_connection_change = on_connection_change
        self._on_pairing_failure = on_pairing_failure

        # Connections
        self._remote: SamsungTVWSAsyncRemote | None = None
        self._art: SamsungTVAsyncArt | None = None

        # Background tasks
        self._remote_task: asyncio.Task | None = None
        self._art_task: asyncio.Task | None = None
        self._connect_lock = asyncio.Lock()

        # State tracking
        self._is_connected = False
        # The remote channel alone (C18): KEY_POWER — the key that ENTERS
        # art mode — needs only samsung.remote.control, so its usability is
        # published independently of the art channel.
        self._remote_connected = False
        # Consecutive handshake rejections; reset by a successful connect.
        self._pairing_failure_streak = 0

        # Backoff for connection failures
        self._backoff = ExponentialBackoff(
            BackoffConfig(
                initial_delay=2.0,
                max_delay=60.0,
                multiplier=2.0,
                max_retries=10,
            )
        )



    @property
    def is_connected(self) -> bool:
        """Check if WebSocket is connected."""
        return self._is_connected

    @property
    def remote_connected(self) -> bool:
        """Is the remote-control channel usable on its own (C18)?

        True whenever the samsung.remote.control handshake completed and its
        recv loop has not been seen dead — including in the degraded state
        where the art channel failed and `is_connected` stays False. Key
        commands (KEY_POWER enters art mode) need only this channel.
        """
        return self._remote_connected

    @property
    def remote(self) -> SamsungTVWSAsyncRemote | None:
        """Remote control connection."""
        return self._remote

    @property
    def art(self) -> SamsungTVAsyncArt | None:
        """Art mode API connection."""
        return self._art

    @property
    def pairing_failure_streak(self) -> int:
        """Consecutive `ms.channel.timeOut`/unauthorized handshake refusals."""
        return self._pairing_failure_streak

    async def connect(self) -> bool:
        """Serialize connection creation and reuse an established session."""
        async with self._connect_lock:
            return await self._async_connect()

    async def _async_connect(self) -> bool:
        """Establish WebSocket connections.

        Creates both remote control and art mode connections.
        Respects backoff if previous connections failed.

        Returns:
            True if connection successful
        """
        if self._is_connected:
            return True

        if self._backoff.is_in_backoff:
            _LOGGER.debug(
                "WebSocket connect blocked by backoff (%.1fs remaining)",
                self._backoff.remaining_backoff,
            )
            return False

        # Full teardown before creating new clients: reconnect paths (e.g.
        # after _mark_dead) reach here with the previous clients, tasks, and
        # callbacks still alive, and they must not survive into the new
        # connection.
        if any(
            (
                self._remote,
                self._art,
                self._remote_task,
                self._art_task,
            )
        ):
            # _async_disconnect, not disconnect(): the lock is already held.
            await self._async_disconnect(notify=True)

        # Phase 1 — the remote-control channel. A handshake failure here
        # (unauthorized, unreachable, user never accepted the pairing prompt)
        # propagates to this try block instead of dying silently inside a
        # task, and is a full connect failure.
        try:
            # Create clients in executor to avoid blocking
            self._remote, self._art = await self._hass.async_add_executor_job(
                self._create_clients
            )

            # Register art event callback
            if self._art and self._on_art_event:
                self._art.set_callback("_all_events", self._handle_art_event)

            await asyncio.wait_for(
                self._remote.start_listening(),
                timeout=self._config.connect_timeout,
            )
            # The recv loop must be alive before the channel counts as
            # usable. A loop can fail immediately after the handshake.
            remote_loop = getattr(self._remote, "_recv_loop", None)
            if remote_loop is None or remote_loop.done():
                raise ConnectionError("WebSocket recv loop ended during setup")

            # The remote channel is usable on its own: KEY_POWER — the key
            # that ENTERS art mode — needs only this channel, so its
            # usability must not depend on the art channel below (C18).
            # Monitor its recv loop from here on.
            self._remote_connected = True
            self._remote_task = asyncio.create_task(
                self._remote_listen_loop(),
                name=f"ws_remote_{self._config.host}",
            )

        except asyncio.CancelledError:
            # except Exception doesn't catch cancellation — without this, a
            # cancelled connect() leaks a live, unmonitored remote connection
            # (TV session slots are scarce; see CLAUDE.md 2026-07-05).
            await self._async_disconnect(notify=True)
            raise
        except Exception as err:
            self._record_connect_failure(err)
            await self._async_disconnect(notify=True)
            return False

        # Phase 2 — the art channel. On a 2025 Frame Pro this channel can be
        # unconnectable while the TV sits on a regular input, so a failure
        # here degrades to "remote usable, session not connected" instead of
        # discarding the working remote channel (C18). `_is_connected` stays
        # False in that case: art-data freshness and art-entity availability
        # keep treating the session as down, and the backoff keeps pacing
        # full-connect retries (which is also what notices art recovery).
        try:
            await asyncio.wait_for(
                self._art.start_listening(),
                timeout=self._config.connect_timeout,
            )

            # Both clients must have a live recv loop before connection truth
            # is published. A loop can fail immediately after the handshake.
            recv_loops = (
                getattr(self._remote, "_recv_loop", None),
                getattr(self._art, "_recv_loop", None),
            )
            if any(loop is None or loop.done() for loop in recv_loops):
                raise ConnectionError("WebSocket recv loop ended during setup")

            self._is_connected = True

            # The art connection is established; monitor its recv loop to
            # detect connection death (the remote monitor already runs).
            self._art_task = asyncio.create_task(
                self._art_listen_loop(),
                name=f"ws_art_{self._config.host}",
            )

            # Let immediately-failed monitor tasks mark the manager dead
            # before announcing a successful connection. The recv-loop
            # re-check is the durable half of the gate: a loop that died
            # after the check above but before the monitors were scheduled
            # would otherwise sail through (sleep(0) alone is one loop
            # iteration and is not a synchronisation primitive).
            await asyncio.sleep(0)
            if not self._is_connected:
                raise ConnectionError("WebSocket died during setup")
            if any(
                loop is None or loop.done()
                for loop in (
                    getattr(self._remote, "_recv_loop", None),
                    getattr(self._art, "_recv_loop", None),
                )
            ):
                raise ConnectionError("WebSocket recv loop ended during setup")

        except asyncio.CancelledError:
            await self._async_disconnect(notify=True)
            raise
        except Exception as err:
            self._record_connect_failure(err)
            remote_loop = (
                getattr(self._remote, "_recv_loop", None) if self._remote else None
            )
            if (
                self._remote_connected
                and remote_loop is not None
                and not remote_loop.done()
            ):
                # Degraded mode: close only the art client. The next
                # successful full connect (or any disconnect) replaces the
                # kept remote session wholesale.
                _LOGGER.warning(
                    "Art channel to %s failed (%s: %s); keeping the remote "
                    "channel usable for key commands",
                    self._config.host,
                    type(err).__name__,
                    err,
                )
                if self._art:
                    try:
                        await self._art.close()
                    except Exception as close_err:
                        _LOGGER.debug(
                            "Error closing art connection: %s", close_err
                        )
                    self._art = None
                return False
            await self._async_disconnect(notify=True)
            return False

        self._backoff.record_success()
        # The TV accepted us, so whatever pairing problem there was is
        # over; the coordinator clears the Repairs issue off the
        # connection-change callback below.
        self._pairing_failure_streak = 0

        if self._on_connection_change:
            try:
                self._on_connection_change(True)
            except Exception as err:
                _LOGGER.error("Error in connection change callback: %s", err)

        _LOGGER.info(
            "WebSocket connected to %s:%d",
            self._config.host,
            self._config.port,
        )
        return True

    def _record_connect_failure(self, err: BaseException) -> None:
        """Backoff + pairing-streak bookkeeping shared by both connect phases."""
        delay = self._backoff.record_failure(err)
        _LOGGER.warning(
            "WebSocket connection to %s failed: %s: %s (backoff: %.1fs)",
            self._config.host,
            type(err).__name__,
            err,
            delay,
        )
        if _is_pairing_failure(err):
            self._pairing_failure_streak += 1
            if self._on_pairing_failure:
                try:
                    self._on_pairing_failure(self._pairing_failure_streak)
                except Exception as callback_err:  # noqa: BLE001
                    _LOGGER.error(
                        "Error in pairing failure callback: %s", callback_err
                    )

    def _create_clients(self) -> tuple[SamsungTVWSAsyncRemote, SamsungTVAsyncArt]:
        """Create WebSocket client instances (runs in executor).

        timeout bounds the vendored open() (open_timeout) — without it any
        auto-reopen inside send paths can hang unboundedly against a TV that
        accepts TCP but never completes the Samsung handshake.

        The art client's key_press_delay is lowered from the library default
        of 1s: art requests are request/response (wait_for_response), and the
        1s post-send sleep ate half of ArtModeAPI's 2s sub-fetch budgets, so
        routine slow replies were cancelled mid-flight. The remote client
        keeps the default — there the delay paces remote-control keys.
        """
        remote = SamsungTVWSAsyncRemote(
            host=self._config.host,
            port=self._config.port,
            token_file=self._config.token_file,
            name=self._config.name,
            timeout=self._config.connect_timeout,
        )
        art = SamsungTVAsyncArt(
            host=self._config.host,
            port=self._config.port,
            token_file=self._config.token_file,
            name=self._config.name,
            timeout=self._config.connect_timeout,
            key_press_delay=0.3,
        )
        return remote, art

    @property
    def connect_in_progress(self) -> bool:
        """Is a connect holding the lock right now?

        A caller that only wants teardown can use this to avoid queueing
        behind a handshake — on an unpaired TV that handshake runs a measured
        16.4s before failing (2026-08-23).
        """
        return self._connect_lock.locked()

    async def disconnect(self, *, notify: bool = True) -> None:
        """Close all WebSocket connections (lock-serialized).

        notify=False suppresses the connection-change callback for ORDERLY
        teardown inside reconnect(): a routine stale-reconnect must not look
        like a connection loss to the coordinator (phantom state flips and
        art-cache wipes every 30 minutes for a TV idling in art mode).

        The lock is load-bearing: a power-off landing while _async_connect is
        awaiting start_listening() used to null the clients mid-handshake —
        leaking a live, untracked TV session (scarce slots) or publishing
        _is_connected=True with _remote/_art already None. Internal callers
        that already hold the lock must use _async_disconnect().
        """
        async with self._connect_lock:
            await self._async_disconnect(notify=notify)

    async def _async_disconnect(self, *, notify: bool = True) -> None:
        """Teardown body. Caller MUST hold _connect_lock."""
        # Flip the flags first so the monitor tasks' _mark_dead no-ops when
        # the recv loops exit during this teardown.
        was_connected = self._is_connected
        self._is_connected = False
        self._remote_connected = False

        # Close connections BEFORE touching the monitor tasks: closing ends
        # the clients' internal recv loops cleanly. Cancelling the monitors
        # first would propagate cancellation into those recv-loop tasks, and
        # client.close() awaiting an already-cancelled recv loop raises
        # CancelledError out of this method, aborting teardown halfway.
        if self._art:
            try:
                await self._art.close()
            except Exception as err:
                _LOGGER.debug("Error closing art connection: %s", err)
            self._art = None

        if self._remote:
            try:
                await self._remote.close()
            except Exception as err:
                _LOGGER.debug("Error closing remote connection: %s", err)
            self._remote = None

        # Reap the monitor tasks (normally already finished by now)
        for task in (self._remote_task, self._art_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as err:
                    _LOGGER.debug("Error cancelling WebSocket task: %s", err)

        self._remote_task = None
        self._art_task = None

        if was_connected:
            _LOGGER.debug("WebSocket disconnected from %s", self._config.host)
            if notify and self._on_connection_change:
                try:
                    self._on_connection_change(False)
                except Exception as err:
                    _LOGGER.error("Error in connection change callback: %s", err)

    async def reconnect(self) -> bool:
        """Force reconnection.

        Teardown and re-connect happen under ONE lock acquisition so no other
        caller can observe (or act on) the disconnected gap in between.

        Returns:
            True if reconnection successful
        """
        _LOGGER.info("WebSocket reconnecting to %s", self._config.host)
        async with self._connect_lock:
            # Orderly teardown: don't notify (see disconnect docstring). If
            # the connect fails, the caller handles it via the False return.
            await self._async_disconnect(notify=False)
            return await self._async_connect()

    def _remote_transport_ready(self, what: str) -> bool:
        """Check transport truth before touching the remote client.

        `_is_connected` is a lagging flag. Between the socket dying and the
        monitor task calling _mark_dead, the vendored send path would happily
        auto-reopen a brand-new TV connection (async_connection.send_commands
        → open()) that this manager neither tracks, monitors, nor closes —
        the session-slot exhaustion class fixed for the art client in
        2026-07-05. Gate on the live transport state as well, and correct the
        stale flag when they disagree.

        The flag gated on is `_remote_connected`, not `_is_connected`: key
        commands need only the remote channel, and a dead art channel must
        not disable KEY_POWER (C18).
        """
        if self._remote is None or not self._remote_connected:
            _LOGGER.warning("Cannot %s: not connected", what)
            return False
        if not self._remote.is_alive():
            _LOGGER.warning("Cannot %s: transport is dead", what)
            self._mark_dead("remote transport not alive")
            return False
        return True

    async def send_key(self, key: str) -> bool:
        """Send a remote key command.

        Args:
            key: Key name (e.g., "KEY_POWER", "KEY_HDMI1")

        Returns:
            True if command sent successfully
        """
        if not self._remote_transport_ready(f"send key {key}"):
            return False

        command = SamsungTVCommand(
            "ms.remote.control",
            {
                "Cmd": "Click",
                "DataOfCmd": key,
                "Option": "false",
                "TypeOfRemote": "SendRemoteKey",
            },
        )
        return await self._send_remote_command(command, f"send key {key}")

    async def hold_key(self, key: str, seconds: float) -> bool:
        """Press and hold a remote key, then release it.

        A held KEY_POWER is how a Frame powers fully off from either the TV
        input or art mode; a click only toggles between the two (v3.5).

        Returns True only when both the press and the release were sent. A
        failed release is logged: the TV ends the hold on its own when the
        session drops, so there is nothing further to undo.
        """
        if not self._remote_transport_ready(f"hold key {key}"):
            return False

        def _command(cmd: str) -> SamsungTVCommand:
            return SamsungTVCommand(
                "ms.remote.control",
                {
                    "Cmd": cmd,
                    "DataOfCmd": key,
                    "Option": "false",
                    "TypeOfRemote": "SendRemoteKey",
                },
            )

        if not await self._send_remote_command(_command("Press"), f"press key {key}"):
            return False
        await asyncio.sleep(seconds)
        released = await self._send_remote_command(
            _command("Release"), f"release key {key}"
        )
        if not released:
            _LOGGER.warning("Release of held %s failed on %s", key, self._config.host)
        return released

    async def run_app(self, app_id: str) -> bool:
        """Launch an application.

        Implemented as an ms.channel.emit / ed.apps.launch command: the async
        vendored client has no run_app() (only the deleted sync class did), so
        the previous implementation raised AttributeError on every call.

        Args:
            app_id: Application ID

        Returns:
            True if command sent successfully
        """
        if not self._remote_transport_ready(f"launch app {app_id}"):
            return False

        command = SamsungTVCommand(
            "ms.channel.emit",
            {
                "event": "ed.apps.launch",
                "to": "host",
                "data": {
                    "action_type": "DEEP_LINK",
                    "appId": app_id,
                    "metaTag": "",
                },
            },
        )
        return await self._send_remote_command(command, f"launch app {app_id}")

    async def _send_remote_command(
        self, command: SamsungTVCommand, what: str
    ) -> bool:
        """Send one command on the remote channel, reporting transport death."""
        try:
            await self._remote.send_command(command)
        except (ConnectionClosed, OSError) as err:
            _LOGGER.error("Error trying to %s: %s: %s", what, type(err).__name__, err)
            self._mark_dead(f"{what} failed: {type(err).__name__}")
            return False
        except Exception as err:
            _LOGGER.error("Error trying to %s: %s", what, err)
            return False

        _LOGGER.debug("Sent command (%s)", what)
        return True

    async def _remote_listen_loop(self) -> None:
        """Monitor the remote connection's recv loop.

        The connection is already open (connect() awaited start_listening);
        this task only watches the internal _recv_loop to detect death.
        """
        try:
            if self._remote:
                await self._wait_for_recv_loop(self._remote)
        except asyncio.CancelledError:
            return  # Don't mark dead on intentional cancellation
        except Exception as err:
            _LOGGER.debug("Remote listening ended: %s", err)
        # recv loop exited — connection is dead
        self._mark_dead("remote connection closed")

    async def _art_listen_loop(self) -> None:
        """Monitor the art connection's recv loop.

        The connection is already open (connect() awaited start_listening);
        this task only watches the internal _recv_loop to detect death.
        """
        try:
            if self._art:
                await self._wait_for_recv_loop(self._art)
        except asyncio.CancelledError:
            return  # Don't mark dead on intentional cancellation
        except Exception as err:
            _LOGGER.debug("Art listening ended: %s", err)
        # recv loop exited — connection is dead
        self._mark_dead("art connection closed")

    @staticmethod
    async def _wait_for_recv_loop(client) -> None:
        """Wait for a client's internal recv loop task to finish.

        The samsungtvws library spawns _recv_loop as a fire-and-forget task
        inside start_listening(). We await it here to detect when the
        WebSocket connection actually drops.
        """
        while True:
            recv_loop = getattr(client, "_recv_loop", None)
            if recv_loop is None:
                # recv_loop not yet created or already finished
                return
            try:
                await recv_loop
                return  # Task completed
            except asyncio.CancelledError:
                raise
            except Exception:
                return  # Task failed — caller handles via _mark_dead

    def mark_transport_dead(self, reason: str) -> None:
        """Public entry point for collaborators that saw the socket die.

        ArtModeAPI uses this when an art call fails with a transport error:
        without it the manager would sit at _is_connected=True until the
        staleness check fires, and every art call in between would risk the
        vendored auto-reopen.
        """
        self._mark_dead(reason)

    def _mark_dead(self, reason: str) -> None:
        """Mark connection as dead when the recv loop exits unexpectedly.

        This ensures we don't sit with _is_connected=True for up to 30 minutes
        waiting for the staleness check to trigger a reconnect.
        """
        if not self._is_connected and not self._remote_connected:
            return
        was_connected = self._is_connected
        _LOGGER.warning("WebSocket connection to %s died: %s", self._config.host, reason)
        self._is_connected = False
        self._remote_connected = False
        # In degraded (remote-only) mode no connection was ever announced,
        # so there is nothing to notify down either.
        if was_connected and self._on_connection_change:
            try:
                self._on_connection_change(False)
            except Exception as err:
                _LOGGER.error("Error in connection change callback: %s", err)

    def _handle_art_event(self, event: str, data: dict) -> None:
        """Handle art mode event from the art WebSocket.

        The vendored client's process_event runs in the event loop (it is
        awaited from the recv-loop task), so there is no thread to hop off:
        the old call_soon_threadsafe + async_create_task detour only delayed
        every art event by two loop iterations. Call the callback directly.
        """
        _LOGGER.debug("Art event received: %s, data: %s", event, data)

        if not self._on_art_event:
            return
        try:
            self._on_art_event(event, data)
        except Exception as err:
            _LOGGER.error("Error in art event callback: %s", err)

    def get_stats(self) -> dict[str, Any]:
        """Get connection statistics for diagnostics."""
        return {
            "host": self._config.host,
            "port": self._config.port,
            "is_connected": self._is_connected,
            "remote_connected": self._remote_connected,
            "backoff_active": self._backoff.is_in_backoff,
            "backoff_remaining": round(self._backoff.remaining_backoff, 1),
            "consecutive_failures": self._backoff.failure_count,
        }
