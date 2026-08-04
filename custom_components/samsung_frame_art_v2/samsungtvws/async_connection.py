"""
SamsungTVWS - Samsung Smart TV WS API wrapper

Copyright (C) 2019 DSR! <xchwarze@gmail.com>

SPDX-License-Identifier: LGPL-3.0
"""

import asyncio
import contextlib
import json
import logging
import os
import tempfile
from types import TracebackType
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Union

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from . import connection, exceptions, helper
from .command import SamsungTVCommand, SamsungTVSleepCommand
from .event import (
    IGNORE_EVENTS_AT_STARTUP,
    MS_CHANNEL_CONNECT_EVENT,
    MS_CHANNEL_UNAUTHORIZED,
    MS_CHANNEL_TIMEOUT
)
from .helper import get_ssl_context

_LOGGING = logging.getLogger(__name__)


def _read_token_file(token_file: str) -> Optional[str]:
    """Read token from file (blocking I/O helper).

    Local patch (2026-08-04): strip the line. A trailing newline used to be
    interpolated straight into the wss:// token query parameter.
    """
    try:
        with open(token_file) as f:
            return f.readline().strip()
    except OSError:
        return None


def _write_token_file(token_file: str, token: str) -> None:
    """Write token to file atomically with owner-only permissions.

    Local patch (2026-08-04): the token is a TV credential and the old
    open("w") truncated the live file first — an interrupted write (HA
    restart, full disk) left an empty/partial token behind and forced
    re-pairing on the TV. Write a sibling temp file, chmod 0600, then
    os.replace (atomic within the same directory).
    """
    directory = os.path.dirname(os.path.abspath(token_file)) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".token-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(token)
            # Flush + fsync before the rename: os.replace is atomic with
            # respect to the directory entry, not to the data still sitting
            # in the page cache. Without this a power loss can leave the new
            # name pointing at an empty file.
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, token_file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


class SamsungTVWSAsyncConnection(connection.SamsungTVWSBaseConnection):
    connection: Optional[ClientConnection]
    _recv_loop: Optional["asyncio.Task[None]"]

    async def __aenter__(self) -> "SamsungTVWSAsyncConnection":
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        await self.close()

    async def _get_token_async(self) -> Optional[str]:
        """Get token without blocking the event loop."""
        if self.token_file is not None:
            return await asyncio.to_thread(_read_token_file, self.token_file)
        return self.token

    async def _set_token_async(self, token: str) -> None:
        """Set token without blocking the event loop."""
        _LOGGING.info("New token %s", token)
        if self.token_file is not None:
            _LOGGING.debug("Save token to file: %s", token)
            await asyncio.to_thread(_write_token_file, self.token_file, token)
        else:
            self.token = token

    async def _format_websocket_url_async(self, app: str) -> str:
        """Format websocket URL without blocking the event loop."""
        params = {
            "host": self.host,
            "port": self.port,
            "app": app,
            "name": helper.serialize_string(self.name),
            "token": await self._get_token_async(),
        }

        if self._is_ssl_connection():
            return self._SSL_URL_FORMAT.format(**params)
        else:
            return self._URL_FORMAT.format(**params)

    async def _check_for_token_async(self, response: Dict[str, Any]) -> None:
        """Check for token in response without blocking the event loop."""
        token = response.get("data", {}).get("token")
        if token:
            _LOGGING.debug("Got token %s", token)
            await self._set_token_async(token)

    async def open(self) -> ClientConnection:
        if self.is_alive():
            # someone else already created a new connection
            return self.connection

        url = await self._format_websocket_url_async(self.endpoint)

        _LOGGING.debug("WS url %s", url)
        connect_kwargs: Dict[str, Any] = {}
        if self._is_ssl_connection():
            connect_kwargs["ssl"] = get_ssl_context()
        connection = await connect(url, open_timeout=self.timeout, **connect_kwargs)

        # self.connection is not assigned until the handshake completes, so
        # self.close() cannot clean up the socket if anything below fails or
        # this coroutine is cancelled (e.g. an outer timeout). Close the local
        # connection explicitly — leaked sockets exhaust the TV's session
        # slots and it starts rejecting all clients with ms.channel.timeOut.
        try:
            event: Optional[str] = None
            while event is None or event in IGNORE_EVENTS_AT_STARTUP:
                data = await connection.recv()
                response = helper.process_api_response(data)
                event = response.get("event", "*")
                assert event
                self._websocket_event(event, response)

            if event == MS_CHANNEL_UNAUTHORIZED:
                raise exceptions.UnauthorizedError(response)

            if event != MS_CHANNEL_CONNECT_EVENT:
                # Unexpected event received during connection routine
                if event == MS_CHANNEL_TIMEOUT:
                    _LOGGING.debug("connection not accepted on TV, or token missing/incorrect")
                raise exceptions.ConnectionFailure(response)

            await self._check_for_token_async(response)
        except BaseException:
            with contextlib.suppress(Exception):
                await connection.close()
            raise

        self.connection = connection
        return connection

    async def start_listening(
        self, callback: Optional[Callable[[str, Any], Optional[Awaitable[None]]]] = None
    ) -> bool:
        """Open, and start listening.

        Returns True when this call started the recv loop, False when one was
        already running (async_art.start_listening depends on that answer).
        """
        if not self._recv_loop:
            if not self.is_alive():
                self.connection = await self.open()

            self._recv_loop = asyncio.ensure_future(
                self._do_start_listening(callback, self.connection)
            )
            return True
        return False

    async def _do_start_listening(
        self,
        callback: Optional[Callable[[str, Any], Optional[Awaitable[None]]]],
        connection: ClientConnection,
    ) -> None:
        """Do start listening."""
        _LOGGING.debug("Listening Connection Started")
        with contextlib.suppress(ConnectionClosed):
            while True:
                data = await connection.recv()
                response = helper.process_api_response(data)
                event = response.get("event", "*")
                self._websocket_event(event, response)
                if callback:
                    awaitable = callback(event, response)
                    if awaitable:
                        await awaitable
        _LOGGING.debug("Listening Connection closed")
        self._recv_loop = None

    async def close(self) -> None:
        # Gate on `connection is not None`, not is_alive(): is_alive() is now
        # OPEN-only, and a socket already in CLOSING still needs its recv loop
        # reaped.
        if self.connection is not None:
            with contextlib.suppress(Exception):
                await self.connection.close()
            if self._recv_loop:
                # A recv loop that died with an exception (not a clean
                # ConnectionClosed) re-raises here; swallow it, the socket is
                # going away either way.
                with contextlib.suppress(Exception):
                    await self._recv_loop
        elif self._recv_loop is not None and not self._recv_loop.done():
            # No socket to close, but a loop is still pending — cancel rather
            # than await, or this would hang forever.
            self._recv_loop.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._recv_loop

        # Local patch (2026-08-04): clear the recv loop UNCONDITIONALLY.
        # _do_start_listening only nulls it on the clean-exit path, so an
        # abnormally dead loop left a done() task behind — start_listening()
        # then short-circuited without ever reopening, and every subsequent
        # art request fell into the vendored auto-reopen (an untracked
        # socket) and timed out forever.
        self._recv_loop = None
        self.connection = None
        _LOGGING.debug("Connection closed.")

    async def send_commands(
        self,
        commands: Sequence[Union[SamsungTVCommand, Dict[str, Any]]],
        key_press_delay: Optional[float] = None,
    ) -> None:
        if not self.is_alive():
            self.connection = await self.open()

        delay = self.key_press_delay if key_press_delay is None else key_press_delay

        for command in commands:
            await self._send_command(self.connection, command, delay)

    async def send_command(
        self,
        command: Union[List[SamsungTVCommand], SamsungTVCommand, Dict[str, Any]],
        key_press_delay: Optional[float] = None,
    ) -> None:
        if isinstance(command, list):
            _LOGGING.warning(
                "Using send_command to send multiple commands is deprecated, "
                "please use send_commands."
            )
            await self.send_commands(command, key_press_delay)
            return

        await self.send_commands([command], key_press_delay)

    @staticmethod
    async def _send_command(
        connection: ClientConnection,
        command: Union[SamsungTVCommand, Dict[str, Any]],
        delay: float,
    ) -> None:
        if isinstance(command, SamsungTVSleepCommand):
            await asyncio.sleep(command.delay)
            return

        if isinstance(command, SamsungTVCommand):
            payload = command.get_payload()
        else:
            payload = json.dumps(command)
        _LOGGING.debug("SamsungTVWS websocket command: %s", payload)
        await connection.send(payload)

        await asyncio.sleep(delay)

    def is_alive(self) -> bool:
        """True only while the socket can actually carry a message.

        Local patch (2026-08-04): was `state is not State.CLOSED`, which also
        accepted CLOSING — a socket mid-teardown reported alive, so callers
        sent into it and got a ConnectionClosed instead of a clean refusal.
        """
        return self.connection is not None and self.connection.state is State.OPEN
