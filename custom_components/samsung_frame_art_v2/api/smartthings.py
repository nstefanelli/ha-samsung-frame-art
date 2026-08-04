"""SmartThings API client with retry logic and rate limiting.

Provides a reliable interface to the SmartThings API with:
- Automatic retries with exponential backoff
- Rate limiting to prevent API abuse
- Proper error handling and logging
- Token refresh awareness via HA's SmartThings integration
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import config_entry_oauth2_flow

from ..core.retry import BackoffConfig, ExponentialBackoff, RateLimiter, retry_async
from ..core.errors import SmartThingsError, AuthenticationError

_LOGGER = logging.getLogger(__name__)

SMARTTHINGS_API_URL = "https://api.smartthings.com/v1"

#: Maximum time we will honor a 429 Retry-After header before giving up on
#: this poll — a multi-minute sleep would stall the coordinator update.
MAX_RETRY_AFTER_SLEEP = 10.0

#: Per-command statuses inside a HTTP 200 command response that mean the
#: cloud actually took the command (S#8).
ACCEPTED_COMMAND_STATUSES = frozenset({"ACCEPTED", "COMPLETED"})

#: One OAuth2Session per SmartThings config entry, shared by every frame
#: coordinator (S#3). OAuth2Session's refresh lock is instance-level, so a
#: fresh session per request let two coordinators + the built-in SmartThings
#: integration double-POST the same (rotating) refresh token and destroy the
#: grant. Keyed by entry_id; replaced when the entry object is reloaded.
_OAUTH_SESSIONS: dict[str, Any] = {}


def _should_retry(err: Exception) -> bool:
    """Retry predicate: transport errors and 5xx/429 only (S#10).

    4xx responses (403 forbidden, 404 unknown device, 422 bad command) are
    deterministic — retrying them 3x per poll per TV only burns rate limit.
    """
    if isinstance(err, (aiohttp.ClientError, asyncio.TimeoutError)):
        return True
    if isinstance(err, SmartThingsError):
        status = err.status_code
        if status is None:
            return True
        if status == 429:
            return True
        return status >= 500
    return False


def _retry_delay(err: Exception, default_delay: float) -> float:
    """Honor Retry-After on 429, capped at MAX_RETRY_AFTER_SLEEP (S#10)."""
    if isinstance(err, SmartThingsError) and err.status_code == 429:
        retry_after = (err.details or {}).get("retry_after")
        if retry_after is not None:
            try:
                return min(max(float(retry_after), 0.0), MAX_RETRY_AFTER_SLEEP)
            except (TypeError, ValueError):
                return default_delay
    return default_delay


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header expressed in delta-seconds.

    HTTP-date form is intentionally ignored: SmartThings sends seconds, and a
    misparsed date must not become a huge sleep.
    """
    if not value:
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


@dataclass
class SmartThingsConfig:
    """Configuration for SmartThings client.

    Attributes:
        device_id: SmartThings device ID for the TV
        entry_id: Home Assistant config entry ID for SmartThings integration
        request_timeout: Timeout for API requests in seconds
        retry_config: Configuration for retry behavior
        min_status_interval: Minimum seconds between status API calls
    """

    device_id: str
    entry_id: str
    request_timeout: float = 10.0
    retry_config: BackoffConfig = field(
        default_factory=lambda: BackoffConfig(
            initial_delay=1.0,
            max_delay=10.0,
            multiplier=2.0,
            max_retries=2,
        )
    )
    min_status_interval: float = 10.0
    health_cache_ttl: float = 60.0


class SmartThingsClient:
    """SmartThings API client with built-in retry logic.

    Features:
    - Automatic retries with exponential backoff on failures
    - Rate limiting (configurable minimum between status calls)
    - Connection pooling via Home Assistant's aiohttp session
    - Token refresh via HA's built-in SmartThings integration

    Example:
        client = SmartThingsClient(hass, config)

        # Get device status (rate limited)
        status = await client.get_device_status()

        # Execute command (with retries)
        success = await client.power_on()
    """

    def __init__(self, hass: HomeAssistant, config: SmartThingsConfig):
        """Initialize SmartThings client.

        Args:
            hass: Home Assistant instance
            config: Client configuration
        """
        self._hass = hass
        self._config = config
        self._backoff = ExponentialBackoff(config.retry_config)
        self._rate_limiter = RateLimiter(config.min_status_interval)
        self._last_status: dict | None = None
        self._last_status_time: float = 0
        self._last_health: str | None = None
        self._last_health_time: float = 0
        self._token_refresh_failing = False
        self._token_refresh_warned = False
        self._entry_unloaded_logged = False
        self._unhealthy_logged = False
        self._last_success_time: float | None = None
        self._command_failures = 0

    @property
    def device_id(self) -> str:
        """SmartThings device ID."""
        return self._config.device_id

    @property
    def is_in_backoff(self) -> bool:
        """Check if client is in backoff period."""
        return self._backoff.is_in_backoff

    @property
    def last_success_time(self) -> float | None:
        """Monotonic time of the last successful SmartThings round-trip.

        Any GET/POST that returned a parseable 2xx counts. None until the
        client has ever succeeded. Callers use this as *positive evidence*
        that cloud auth works (e.g. to clear an auth Repairs issue) instead of
        inferring success from "no exception was raised".
        """
        return self._last_success_time

    async def _async_get_oauth_session(self, st_entry) -> Any | None:
        """Return the shared OAuth2Session for this SmartThings entry.

        One session per entry_id, so its refresh lock actually serializes the
        refresh-token rotation across both frame coordinators (S#3).
        """
        def _cached() -> Any | None:
            session = _OAUTH_SESSIONS.get(st_entry.entry_id)
            if session is not None and (
                getattr(session, "config_entry", None) is st_entry
            ):
                return session
            return None

        if (session := _cached()) is not None:
            return session

        impl = await config_entry_oauth2_flow.async_get_config_entry_implementation(
            self._hass, st_entry
        )
        # Re-check after the await: two coordinators sharing this ST entry can
        # both miss the cache, and each building its own OAuth2Session (whose
        # refresh lock is instance-level) is exactly the double-refresh that
        # rotates the refresh token out from under the other and kills the
        # grant. Dict get/set are atomic w.r.t. the event loop, so the loser
        # of this race adopts the winner's session.
        if (session := _cached()) is not None:
            return session

        session = config_entry_oauth2_flow.OAuth2Session(self._hass, st_entry, impl)
        _OAUTH_SESSIONS[st_entry.entry_id] = session
        return session

    async def _async_get_token(self) -> str | None:
        """Get a valid access token, refreshing via OAuth2 if expired."""
        st_entry = self._hass.config_entries.async_get_entry(self._config.entry_id)
        if not st_entry:
            # Warn once per streak: a stale/removed entry id means this client
            # is silently dead until the entry is re-resolved.
            if not self._entry_unloaded_logged:
                self._entry_unloaded_logged = True
                _LOGGER.warning(
                    "SmartThings config entry not found: %s", self._config.entry_id
                )
            return None

        if st_entry.state is not ConfigEntryState.LOADED:
            # An unloaded entry has no live token/implementation; calling
            # anyway guarantees a 401 and a spurious auth Repairs issue.
            if not self._entry_unloaded_logged:
                self._entry_unloaded_logged = True
                _LOGGER.warning(
                    "SmartThings config entry %s is %s (not loaded); skipping "
                    "cloud calls until it loads",
                    st_entry.entry_id,
                    getattr(st_entry.state, "value", st_entry.state),
                )
            return None

        self._entry_unloaded_logged = False

        # Try OAuth2 session first — handles auto-refresh when token is expired.
        # The stored access_token has a 24-hour TTL and is often stale.
        try:
            session = await self._async_get_oauth_session(st_entry)
            if session is not None:
                await session.async_ensure_token_valid()
                token = session.token.get("access_token")
                if token:
                    self._token_refresh_failing = False
                    self._token_refresh_warned = False
                    return token
        except Exception as err:
            # Warn once per streak: the stored-token fallback below is
            # near-guaranteed stale, and a silent fallback converts "refresh
            # is broken, reauth needed" into unexplained 401s downstream.
            # The cached session is deliberately kept: rebuilding it on every
            # failed refresh would hand out fresh instance-level locks again
            # and re-open the double-refresh race. A re-auth replaces the
            # config entry object, which invalidates the cache on its own.
            self._token_refresh_failing = True
            if not self._token_refresh_warned:
                self._token_refresh_warned = True
                _LOGGER.warning(
                    "SmartThings OAuth token refresh failed; falling back to "
                    "stored token (24h TTL, may be stale): %s",
                    err,
                )
            else:
                _LOGGER.debug("OAuth2Session refresh failed, falling back to stored token: %s", err)

        # Fallback: use stored token as-is (may be stale). Any successful
        # acquisition path clears the failing flag so diagnostics don't lie
        # about refresh health (S#11).
        token_data = st_entry.data.get("token")
        if isinstance(token_data, dict):
            token = token_data.get("access_token")
            if token:
                self._token_refresh_failing = False
                return token

        if "access_token" in st_entry.data:
            self._token_refresh_failing = False
            return st_entry.data["access_token"]

        _LOGGER.warning(
            "SmartThings token not found. Entry data keys: %s",
            list(st_entry.data.keys()),
        )
        return None

    async def _request(
        self,
        method: str,
        endpoint: str,
        data: dict | None = None,
        use_retry: bool = True,
        gates_reads: bool | None = None,
    ) -> dict | None:
        """Make API request with optional retries.

        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint path
            data: Optional JSON data for POST requests
            use_retry: Whether to use retry logic
            gates_reads: Whether a failure here should activate the read
                backoff gate. Defaults to True for GETs only — a failed
                command must not blind subsequent status reads (S#10).

        Returns:
            Parsed JSON response or None on failure

        Raises:
            AuthenticationError: If token is invalid/expired
            SmartThingsError: For other API errors
        """
        token = await self._async_get_token()
        if not token:
            _LOGGER.warning("No SmartThings access token available")
            return None

        url = f"{SMARTTHINGS_API_URL}{endpoint}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        async def do_request() -> dict:
            session = async_get_clientsession(self._hass)
            timeout = aiohttp.ClientTimeout(total=self._config.request_timeout)

            async with session.request(
                method, url, headers=headers, json=data, timeout=timeout
            ) as resp:
                if resp.status == 401:
                    raise AuthenticationError(
                        "SmartThings token expired or invalid",
                        {"status": 401, "endpoint": endpoint},
                    )
                if resp.status == 429:
                    raise SmartThingsError(
                        "SmartThings rate limit exceeded",
                        status_code=429,
                        details={
                            "endpoint": endpoint,
                            "retry_after": _parse_retry_after(
                                resp.headers.get("Retry-After")
                            ),
                        },
                    )
                if resp.status >= 400:
                    text = await resp.text()
                    raise SmartThingsError(
                        f"SmartThings API error: {text}",
                        status_code=resp.status,
                        details={"endpoint": endpoint, "response": text},
                    )

                return await resp.json()

        try:
            if use_retry:
                result = await retry_async(
                    do_request,
                    self._config.retry_config,
                    on_retry=lambda attempt, err, delay: _LOGGER.debug(
                        "SmartThings %s %s retry %d (%.1fs): %s",
                        method,
                        endpoint,
                        attempt,
                        delay,
                        err,
                    ),
                    retry_exceptions=(
                        aiohttp.ClientError,
                        asyncio.TimeoutError,
                        SmartThingsError,
                    ),
                    should_retry=_should_retry,
                    retry_delay=_retry_delay,
                )
            else:
                result = await do_request()

            self._backoff.record_success()
            self._last_success_time = time.monotonic()
            _LOGGER.debug("SmartThings %s %s success", method, endpoint)
            return result

        except AuthenticationError:
            # Don't retry auth errors - need reauth flow
            raise
        except Exception as err:
            if gates_reads is None:
                gates_reads = method.upper() == "GET"
            if gates_reads:
                self._backoff.record_failure(err)
            else:
                # Command failures are counted for diagnostics only; gating
                # reads on them hid the device state for up to 60s after a
                # rejected command (S#10).
                self._command_failures += 1
            _LOGGER.warning(
                "SmartThings %s %s failed: %s",
                method,
                endpoint,
                err,
            )
            return None

    async def get_device_status(self, force: bool = False) -> dict | None:
        """Get device status with rate limiting.

        Returns parsed status dict or None on failure.
        Rate limiting enforces minimum interval between calls.

        Args:
            force: If True, bypass rate limiting
        """
        # Respect backoff on read paths (commands deliberately bypass it —
        # a user-initiated power command must not be silently skipped).
        if self._backoff.is_in_backoff:
            _LOGGER.debug(
                "SmartThings in backoff (%.1fs remaining), skipping status call",
                self._backoff.remaining_backoff,
            )
            return None

        if not force:
            await self._rate_limiter.acquire()

        # /status (NOT /states): only /status carries per-attribute
        # timestamps, which the power-edge freshness gate requires (S#1).
        endpoint = f"/devices/{self._config.device_id}/status"
        data = await self._request("GET", endpoint)

        if data:
            self._last_status = self._parse_status(data)
            self._last_status_time = time.monotonic()
            return self._last_status

        return None

    async def get_device_health(self, force: bool = False) -> str | None:
        """Get device health state from SmartThings.

        Returns the raw state string ("ONLINE"/"OFFLINE"), or None when the
        health endpoint could not be queried. Callers must treat None as
        unknown, NOT as offline.

        The device status endpoints keep serving the last-known capability
        values while a device is cloud-offline, so health is the only way to
        know that status data is stale.

        Args:
            force: If True, bypass the health cache
        """
        now = time.monotonic()
        if (
            not force
            and self._last_health is not None
            and now - self._last_health_time < self._config.health_cache_ttl
        ):
            return self._last_health

        # Same backoff gate as get_device_status — but NOT when force=True:
        # command paths force a fresh health check precisely to learn whether
        # the device is cloud-OFFLINE (commands would be silently dropped),
        # and a transient unrelated failure must not blind that check.
        if not force and self._backoff.is_in_backoff:
            _LOGGER.debug(
                "SmartThings in backoff (%.1fs remaining), skipping health call",
                self._backoff.remaining_backoff,
            )
            return None

        endpoint = f"/devices/{self._config.device_id}/health"
        data = await self._request("GET", endpoint, use_retry=False)
        state = data.get("state") if data else None
        if state:
            self._last_health = state
            self._last_health_time = now
            return state

        # Age out the cache on a failed read (S#9). Keeping the previous value
        # meant a stale ONLINE was served for the rest of the TTL while the
        # cloud path was actually broken — status data would then be trusted
        # as fresh.
        self._last_health = None
        self._last_health_time = 0
        return None

    async def async_is_online(self, force: bool = False) -> bool | None:
        """Check device cloud-connectivity via the health endpoint.

        Returns True/False, or None when health is unknown (query failed).
        """
        state = await self.get_device_health(force=force)
        if state is None:
            return None
        normalized = str(state).strip().upper()
        if normalized == "ONLINE":
            self._unhealthy_logged = False
            return True
        if normalized == "OFFLINE":
            self._unhealthy_logged = False
            return False
        if normalized == "UNHEALTHY":
            # UNHEALTHY means the cloud lost the device but hasn't declared it
            # OFFLINE yet — status data is not trustworthy, so treat it as
            # offline rather than "unknown" (S#11). Log once per streak.
            if not self._unhealthy_logged:
                self._unhealthy_logged = True
                _LOGGER.warning(
                    "SmartThings reports device %s as UNHEALTHY; treating as "
                    "offline (cloud status data is stale)",
                    self._config.device_id,
                )
            return False
        self._unhealthy_logged = False
        return None

    def invalidate_health_cache(self) -> None:
        """Force the next health read to observe post-command reality."""
        self._last_health = None
        self._last_health_time = 0

    @staticmethod
    def _maybe_json(val: Any) -> Any:
        """Decode a JSON-string attribute value; pass anything else through."""
        if isinstance(val, str):
            try:
                return json.loads(val)
            except json.JSONDecodeError:
                return val
        return val

    def _parse_status(self, data: dict) -> dict:
        """Parse a `GET /v1/devices/{id}/status` document into a flat dict.

        The endpoint returns capabilities nested under a component, with a
        per-attribute observation timestamp:

        {
            "components": {
                "main": {
                    "switch": {
                        "switch": {"value": "off",
                                   "timestamp": "2026-08-04T04:03:58.685Z"}
                    },
                    "samsungvd.mediaInputSource": {
                        "inputSource": {"value": "HDMI3", "timestamp": "..."},
                        "supportedInputSourcesMap": {"value": [{...}], ...}
                    },
                    "mediaInputSource": {"inputSource": {"value": null, ...}},
                    "tvChannel": {"tvChannelName": {"value": "", ...}},
                    "powerConsumptionReport": {
                        "powerConsumption": {"value": {"power": 12.4, ...}}
                    }
                }
            }
        }

        Returns the flat shape the coordinator consumes, e.g.
        {"switch": "off", "_switch_timestamp": "...", "inputSource": "HDMI3",
         "supportedInputSourcesMap": [...], "power_consumption": 12.4}.

        The predecessor `/states` endpoint was flat but carried NO timestamps
        at all, which permanently closed the power-edge freshness gate (S#1).

        Values are never fabricated: a capability that is absent (or in
        `disabledCapabilities`, which SmartThings serves as a null value)
        produces no key.
        """
        result: dict[str, Any] = {}
        main = (data.get("components") or {}).get("main") or {}

        def _attr(capability: str, attribute: str) -> dict | None:
            cap = main.get(capability)
            if not isinstance(cap, dict):
                return None
            entry = cap.get(attribute)
            return entry if isinstance(entry, dict) else None

        def _store(key: str, entry: dict, val: Any) -> None:
            result[key] = val
            # Observation timestamps drive power-edge validation: a freshly
            # fetched document can still carry an old capability value even
            # while device health is ONLINE.
            if timestamp := entry.get("timestamp"):
                result[f"_{key}_timestamp"] = timestamp

        # --- simple single-source attributes -----------------------------
        for key, (capability, attribute) in {
            "switch": ("switch", "switch"),
            "volume": ("audioVolume", "volume"),
            "mute": ("audioMute", "mute"),
            "tvChannelName": ("tvChannel", "tvChannelName"),
        }.items():
            entry = _attr(capability, attribute)
            if entry is None:
                continue
            val = entry.get("value")
            if key == "volume" and val is not None:
                try:
                    val = int(val)
                except (ValueError, TypeError):
                    pass
            _store(key, entry, val)

        # --- input source: samsungvd first, generic as fallback (S#5) -----
        # The generic `mediaInputSource` capability is a permanently-null
        # decoy on these TVs; `samsungvd.mediaInputSource` carries the real
        # value and the id->name map.
        for key, attribute in (
            ("inputSource", "inputSource"),
            ("supportedInputSourcesMap", "supportedInputSourcesMap"),
            ("supportedInputSources", "supportedInputSources"),
        ):
            candidates = [
                entry
                for capability in ("samsungvd.mediaInputSource", "mediaInputSource")
                if (entry := _attr(capability, attribute)) is not None
            ]
            if not candidates:
                continue
            chosen = next(
                (c for c in candidates if c.get("value") is not None), candidates[0]
            )
            _store(key, chosen, self._maybe_json(chosen.get("value")))

        # --- power consumption (LR Frame Pro only; disabled on LS03B) -----
        power_entry = _attr("powerConsumptionReport", "powerConsumption")
        if power_entry is not None:
            value = self._maybe_json(power_entry.get("value"))
            if isinstance(value, dict) and value.get("power") is not None:
                try:
                    _store("power_consumption", power_entry, float(value["power"]))
                except (TypeError, ValueError):
                    _LOGGER.debug(
                        "Unparseable powerConsumptionReport power value: %r",
                        value.get("power"),
                    )

        _LOGGER.debug("Parsed SmartThings status: %s", result)
        return result

    async def execute_command(
        self,
        capability: str,
        command: str,
        args: list | None = None,
        component: str = "main",
    ) -> bool:
        """Execute a command on the device.

        Args:
            capability: SmartThings capability (e.g., "switch")
            command: Command name (e.g., "on")
            args: Optional command arguments
            component: Device component (usually "main")

        Returns:
            True on success, False on failure
        """
        cmd = {
            "component": component,
            "capability": capability,
            "command": command,
        }
        if args:
            cmd["arguments"] = args

        endpoint = f"/devices/{self._config.device_id}/commands"
        result = await self._request("POST", endpoint, {"commands": [cmd]})

        # HTTP 200 is not success: SmartThings reports per-command outcomes in
        # the body as ACCEPTED / COMPLETED / FAILED / REFUSED. Treating a
        # FAILED body as success made async_power_on() return early and skip
        # the WoL fallback (S#8).
        if self._command_accepted(result):
            _LOGGER.debug(
                "SmartThings command success: %s.%s(%s)",
                capability,
                command,
                args or "",
            )
            return True

        _LOGGER.warning(
            "SmartThings command failed: %s.%s(%s) -> %s",
            capability,
            command,
            args or "",
            result.get("results") if isinstance(result, dict) else result,
        )
        if result is not None:
            # Transport-level failures were already counted in _request().
            self._command_failures += 1
        return False

    @staticmethod
    def _command_accepted(result: Any) -> bool:
        """True only when every entry in a non-empty `results` was taken."""
        if not isinstance(result, dict):
            return False
        results = result.get("results")
        if not isinstance(results, list) or not results:
            return False
        return all(
            isinstance(item, dict)
            and str(item.get("status", "")).strip().upper()
            in ACCEPTED_COMMAND_STATUSES
            for item in results
        )

    # Convenience methods for common operations

    async def power_on(self) -> bool:
        """Turn on the TV."""
        return await self.execute_command("switch", "on")

    async def power_off(self) -> bool:
        """Turn off the TV."""
        return await self.execute_command("switch", "off")

    async def set_input_source(self, source: str) -> bool:
        """Set input source.

        Args:
            source: Source ID (e.g., "HDMI1", "digitalTv")
        """
        return await self.execute_command(
            "mediaInputSource", "setInputSource", [source]
        )

    async def set_volume(self, level: int) -> bool:
        """Set volume level.

        Args:
            level: Volume level (0-100)
        """
        return await self.execute_command("audioVolume", "setVolume", [level])

    async def mute(self) -> bool:
        """Mute audio."""
        return await self.execute_command("audioMute", "mute")

    async def unmute(self) -> bool:
        """Unmute audio."""
        return await self.execute_command("audioMute", "unmute")

    def get_cached_status(self) -> dict | None:
        """Get last cached status without making API call."""
        return self._last_status

    def get_stats(self) -> dict[str, Any]:
        """Get client statistics for diagnostics."""
        return {
            "device_id": self._config.device_id,
            "is_in_backoff": self._backoff.is_in_backoff,
            "backoff_remaining": round(self._backoff.remaining_backoff, 1),
            "consecutive_failures": self._backoff.failure_count,
            "total_failures": self._backoff.total_failures,
            "last_status_age": (
                round(time.monotonic() - self._last_status_time, 1)
                if self._last_status_time > 0
                else None
            ),
            "device_health": self._last_health,
            "device_health_age": (
                round(time.monotonic() - self._last_health_time, 1)
                if self._last_health_time > 0
                else None
            ),
            # NOT token_refresh_failing: it is cleared by any successful token
            # acquisition including the stored-token fallback, so it reads
            # "healthy" while OAuth refresh is broken. token_refresh_warned is
            # the honest signal — it stays True for the whole failure streak.
            "token_refresh_warned": self._token_refresh_warned,
            "command_failures": self._command_failures,
            "last_success_age": (
                round(time.monotonic() - self._last_success_time, 1)
                if self._last_success_time is not None
                else None
            ),
        }
