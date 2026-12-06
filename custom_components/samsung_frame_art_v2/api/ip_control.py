"""Samsung "IP Control" client (v3.7).

`POST https://<host>:1516/` with a JSON-RPC 2.0 body. Measured live on a 2022
Frame (LS03B), 2026-12-05:

* Without `Accept: application/json` the TV answers HTTP 400 with an empty
  body. The certificate is self-signed and older sets only offer 1024-bit
  DHE, so the client does not verify it and lowers OpenSSL's security level.
* `createAccessToken` (no params) shows an Allow prompt on the TV (~60 s) and
  returns `{"AccessToken": "..."}`. A TV keeps ONE token: pairing again
  invalidates the previous one. The prompt only appears while the TV is on
  and NOT in art mode.
* Every other call carries `"AccessToken"` in its params; a missing or
  stale token is answered HTTP 200 with a bare `{"code": -32700,
  "message": "Parse error"}` (no JSON-RPC envelope).
* `<x>Control` without its value param reads, with it sets.
* `inputSourceControl` answers -32601 "Method not found" while the panel is
  in art mode (read and set), and becomes available ~2 s after art mode is
  turned off. Selecting a port with nothing connected is -32002 "Failed".
* Unlike the remote-control WebSocket on 8002, port 1516 answers clients on
  other subnets.

The access token is a credential: it never appears in a log line, an
exception message or `repr()`.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import ssl
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

IP_CONTROL_PORT = 1516
IP_CONTROL_TIMEOUT = 5.0
# The Allow prompt stays up ~60 s; leave room for the user to find the remote.
IP_CONTROL_PAIRING_TIMEOUT = 75.0

# Values `inputSourceControl` accepts that this integration maps from the
# options source list. A source-list value equal to one of these (case
# insensitive) is switched over IP Control instead of remote keys.
IP_CONTROL_INPUTS = ("TV",)
# Newer Frames (e.g. the 2025 LS03FW) number past 4: the panel's own port
# reports as HDMI5 next to the One Connect box's HDMI1-4 (v3.7.3). Accept any
# HDMI<n>; the TV itself rejects a port it does not have (-32002 "Failed").
_HDMI_INPUT = re.compile(r"^HDMI[1-9]$")

_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Connection": "close",
}

# JSON-RPC error codes the TV uses.
_CODE_PARSE_ERROR = -32700  # bare (no envelope) = missing/invalid token
_CODE_UNAUTHORIZED = -32010
_CODE_METHOD_NOT_FOUND = -32601
_CODE_SERVER_ERROR = -32002


class IPControlError(Exception):
    """Base class for IP Control failures."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class IPControlUnauthorized(IPControlError):
    """The token is missing, stale or was replaced by a newer pairing."""


class IPControlMethodUnavailable(IPControlError):
    """The method does not exist right now (e.g. input control in art mode)."""


class IPControlCommandFailed(IPControlError):
    """The TV accepted the call and refused it (e.g. an unconnected input)."""


class IPControlUnreachable(IPControlError):
    """No HTTP answer: TV asleep, network down, or a timeout."""


_SSL_CONTEXT: ssl.SSLContext | None = None


def ip_control_ssl_context() -> ssl.SSLContext:
    """TLS context for the TV's self-signed, weak-DH endpoint.

    No certificate store is loaded (nothing is verified), so building it does
    no file I/O and is safe on the event loop.
    """
    global _SSL_CONTEXT  # noqa: PLW0603 - one shared, immutable context
    if _SSL_CONTEXT is None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            context.set_ciphers("DEFAULT:@SECLEVEL=0")
        except ssl.SSLError:  # pragma: no cover - OpenSSL without SECLEVEL
            _LOGGER.debug("OpenSSL rejected SECLEVEL=0; using default ciphers")
        _SSL_CONTEXT = context
    return _SSL_CONTEXT


def is_ip_control_input(value: str | None) -> bool:
    """Is a source-list value an IP Control input name (TV, HDMI1..HDMI9)?"""
    if not value:
        return False
    name = value.strip().upper()
    return name in IP_CONTROL_INPUTS or bool(_HDMI_INPUT.match(name))


def parse_response(payload: Any) -> Any:
    """Map one decoded response body to its result or a typed error."""
    if not isinstance(payload, dict):
        raise IPControlError("Unexpected IP Control response")
    if "error" in payload:
        error = payload.get("error") or {}
        if not isinstance(error, dict):
            raise IPControlError("IP Control error")
        code = error.get("code")
        message = str(error.get("message") or "")
        data = error.get("data")
        if data:
            message = f"{message} ({data})" if message else str(data)
    elif "code" in payload and "result" not in payload:
        # The TV's answer to a missing/invalid token: no JSON-RPC envelope,
        # just {"code": -32700, "message": "Parse error"}.
        code = payload.get("code")
        if code == _CODE_PARSE_ERROR:
            raise IPControlUnauthorized(
                "IP Control token rejected", code=_CODE_PARSE_ERROR
            )
        message = str(payload.get("message") or "")
    else:
        return payload.get("result")

    if code == _CODE_UNAUTHORIZED:
        raise IPControlUnauthorized(
            message or "IP Control token rejected", code=code
        )
    if code == _CODE_METHOD_NOT_FOUND:
        raise IPControlMethodUnavailable(
            message or "Method not found", code=code
        )
    if code == _CODE_SERVER_ERROR:
        raise IPControlCommandFailed(message or "Server error", code=code)
    raise IPControlError(message or f"IP Control error {code}", code=code)


class IPControlClient:
    """Async JSON-RPC client for one TV. One request in flight at a time."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        token: str | None = None,
        *,
        port: int = IP_CONTROL_PORT,
        timeout: float = IP_CONTROL_TIMEOUT,
    ) -> None:
        self._session = session
        self._host = host
        self._port = port
        self._timeout = timeout
        self._token = token
        self._lock = asyncio.Lock()
        self._ids = itertools.count(1)

    def __repr__(self) -> str:
        return (
            f"IPControlClient(host={self._host!r}, port={self._port}, "
            f"paired={self.paired})"
        )

    @property
    def paired(self) -> bool:
        return bool(self._token)

    @property
    def url(self) -> str:
        return f"https://{self._host}:{self._port}/"

    async def _post(
        self, body: dict[str, Any], timeout: float, *, retry_stale: bool = True
    ) -> Any:
        method = body["method"]
        async with self._lock:
            for attempt in ((1, 2) if retry_stale else (2,)):
                try:
                    async with self._session.post(
                        self.url,
                        data=json.dumps(body),
                        headers=_HEADERS,
                        ssl=ip_control_ssl_context(),
                        timeout=aiohttp.ClientTimeout(total=timeout),
                    ) as resp:
                        status = resp.status
                        text = await resp.text()
                    break
                except aiohttp.ClientConnectorError as err:
                    # Never connected (refused / unreachable): retrying the
                    # same address immediately only doubles the wait (v3.7.6).
                    raise IPControlUnreachable(
                        f"IP Control {method} got no answer: {type(err).__name__}"
                    ) from None
                except (
                    aiohttp.ServerDisconnectedError,
                    aiohttp.ClientOSError,
                ) as err:
                    # The TV closes its end after every reply; HA's shared
                    # session can still hand the next request that dead
                    # socket (seen live on HA 2026.12: artModeControl OK, the
                    # getTVStates right after it -> ServerDisconnectedError /
                    # ClientOSError). The request never reached the TV, so a
                    # single retry on a fresh connection is safe (v3.7.2).
                    if attempt == 2:
                        raise IPControlUnreachable(
                            f"IP Control {method} got no answer: {type(err).__name__}"
                        ) from None
                    _LOGGER.debug(
                        "IP Control %s hit a closed connection; retrying", method
                    )
                    await asyncio.sleep(0.2)
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
                    raise IPControlUnreachable(
                        f"IP Control {method} got no answer: {type(err).__name__}"
                    ) from None
        if status in (401, 403):
            raise IPControlUnauthorized(f"IP Control {method}: HTTP {status}")
        if status != 200:
            raise IPControlError(f"IP Control {method}: HTTP {status}")
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            raise IPControlError(
                f"IP Control {method}: response is not JSON"
            ) from None
        return parse_response(payload)

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Call an authenticated method; returns the JSON-RPC `result`."""
        if not self._token:
            raise IPControlUnauthorized("IP Control is not paired")
        body = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": method,
            "params": {**(params or {}), "AccessToken": self._token},
        }
        _LOGGER.debug("IP Control %s -> %s", method, self._host)
        return await self._post(body, timeout or self._timeout)

    async def async_create_access_token(
        self, timeout: float = IP_CONTROL_PAIRING_TIMEOUT
    ) -> str:
        """Ask the TV for a token; the user must accept the prompt on screen.

        Replaces any token the TV handed out before (it keeps only one).
        """
        body = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": "createAccessToken",
            "params": {},
        }
        # No stale-connection retry for pairing (v3.7.6): a reset after the TV
        # already showed or accepted the prompt would re-ask, and a second
        # token revokes the first.
        result = await self._post(body, timeout, retry_stale=False)
        token = result.get("AccessToken") if isinstance(result, dict) else None
        if not isinstance(token, str) or not token:
            raise IPControlError("Pairing returned no access token")
        self._token = token
        return token

    @staticmethod
    def _field(result: Any, key: str) -> Any:
        if isinstance(result, dict) and key in result:
            return result[key]
        raise IPControlError(f"IP Control response has no {key!r}")

    # --- power -----------------------------------------------------------

    async def get_power(self) -> bool:
        result = await self.call("powerControl")
        return self._field(result, "power") == "powerOn"

    async def set_power(self, on: bool) -> None:
        await self.call(
            "powerControl", {"power": "powerOn" if on else "powerOff"}
        )

    # --- art mode --------------------------------------------------------

    async def get_art_mode(self) -> bool:
        result = await self.call("artModeControl")
        return self._field(result, "artMode") == "artModeOn"

    async def set_art_mode(self, on: bool) -> None:
        await self.call(
            "artModeControl", {"artMode": "artModeOn" if on else "artModeOff"}
        )

    # --- input -----------------------------------------------------------

    async def get_input(self) -> str:
        result = await self.call("inputSourceControl")
        return str(self._field(result, "inputSource"))

    async def set_input(self, source: str) -> None:
        await self.call("inputSourceControl", {"inputSource": source})

    # --- audio -----------------------------------------------------------

    async def get_volume(self) -> int:
        result = await self.call("directVolumeControl")
        return int(self._field(result, "volume"))

    async def set_volume(self, level: int) -> None:
        await self.call(
            "directVolumeControl", {"volume": max(0, min(100, int(level)))}
        )

    async def get_mute(self) -> bool:
        result = await self.call("muteControl")
        return self._field(result, "mute") == "muteOn"

    async def set_mute(self, mute: bool) -> None:
        await self.call("muteControl", {"mute": "muteOn" if mute else "muteOff"})

    # --- combined read ---------------------------------------------------

    async def get_tv_states(self) -> dict[str, Any]:
        """speakerSelect, volume, mute, pictureSize/Mode, soundMode, inputSource.

        Works in art mode too, where inputSource is the LAST input.
        """
        result = await self.call("getTVStates")
        if not isinstance(result, dict):
            raise IPControlError("getTVStates returned no states")
        return result
