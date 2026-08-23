"""Retry and exponential backoff utilities.

Implements industry-standard exponential backoff with jitter following
Google Cloud and AWS best practices to prevent thundering herd problems.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import TypeVar, Callable, Awaitable, Any

_LOGGER = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass
class BackoffConfig:
    """Configuration for exponential backoff.

    Attributes:
        initial_delay: Starting delay in seconds (default: 1.0)
        max_delay: Maximum delay cap in seconds (default: 60.0)
        multiplier: Factor to multiply delay by on each failure (default: 2.0)
        jitter_factor: Random variance as fraction of delay (default: 0.25 = ±25%)
        max_retries: Maximum retry attempts before giving up (default: 5)
    """

    initial_delay: float = 1.0
    max_delay: float = 60.0
    multiplier: float = 2.0
    jitter_factor: float = 0.25
    max_retries: int = 5

    def __post_init__(self):
        """Validate configuration."""
        if self.initial_delay <= 0:
            raise ValueError("initial_delay must be positive")
        if self.max_delay < self.initial_delay:
            raise ValueError("max_delay must be >= initial_delay")
        if self.multiplier < 1:
            raise ValueError("multiplier must be >= 1")
        if not 0 <= self.jitter_factor <= 1:
            raise ValueError("jitter_factor must be between 0 and 1")
        if self.max_retries < 0:
            raise ValueError("max_retries must be non-negative")


class ExponentialBackoff:
    """Manages exponential backoff state with jitter.

    This class tracks consecutive failures and calculates appropriate
    backoff delays following the exponential backoff with jitter pattern.

    The jitter prevents the "thundering herd" problem where many clients
    all retry at the exact same time after a failure.

    Example:
        backoff = ExponentialBackoff()

        async def fetch_data():
            if backoff.is_in_backoff:
                return None  # Skip during backoff period

            try:
                data = await api.get_data()
                backoff.record_success()
                return data
            except Exception:
                backoff.record_failure()
                return None
    """

    def __init__(self, config: BackoffConfig | None = None):
        """Initialize backoff manager.

        Args:
            config: Backoff configuration. Uses defaults if not provided.
        """
        self.config = config or BackoffConfig()
        self._consecutive_failures = 0
        self._skip_until: float = 0
        self._total_failures = 0
        self._last_failure_time: float = 0

    @property
    def is_in_backoff(self) -> bool:
        """Check if currently in backoff period."""
        return time.monotonic() < self._skip_until

    @property
    def remaining_backoff(self) -> float:
        """Seconds remaining in current backoff period."""
        return max(0, self._skip_until - time.monotonic())

    @property
    def failure_count(self) -> int:
        """Current consecutive failure count."""
        return self._consecutive_failures

    @property
    def total_failures(self) -> int:
        """Total failures since creation."""
        return self._total_failures

    def record_success(self) -> None:
        """Record a successful operation, reset backoff state.

        Call this after any successful operation to reset the
        consecutive failure counter and clear any active backoff.
        """
        if self._consecutive_failures > 0:
            _LOGGER.debug(
                "Operation recovered after %d consecutive failures",
                self._consecutive_failures,
            )
        self._consecutive_failures = 0
        self._skip_until = 0

    def record_failure(self, error: Exception | None = None) -> float:
        """Record a failure and calculate backoff delay.

        Args:
            error: Optional exception that caused the failure (for logging)

        Returns:
            The backoff delay in seconds that was activated.
        """
        self._consecutive_failures += 1
        self._total_failures += 1
        self._last_failure_time = time.monotonic()

        # Calculate base delay: initial * (multiplier ^ (failures - 1))
        # First failure = initial_delay, second = initial * multiplier, etc.
        exponent = self._consecutive_failures - 1
        base_delay = self.config.initial_delay * (self.config.multiplier**exponent)

        # Apply maximum cap
        delay = min(base_delay, self.config.max_delay)

        # Apply jitter: add/subtract random fraction of delay
        if self.config.jitter_factor > 0:
            jitter_range = delay * self.config.jitter_factor
            jitter = random.uniform(-jitter_range, jitter_range)
            delay = max(0.1, delay + jitter)  # Minimum 100ms

        self._skip_until = time.monotonic() + delay

        error_msg = f": {error}" if error else ""
        _LOGGER.debug(
            "Backoff activated: %d consecutive failures, %.1fs delay%s",
            self._consecutive_failures,
            delay,
            error_msg,
        )

        return delay


    def reset(self) -> None:
        """Fully reset backoff state."""
        self._consecutive_failures = 0
        self._skip_until = 0
        self._total_failures = 0
        self._last_failure_time = 0

    def get_stats(self) -> dict[str, Any]:
        """Get backoff statistics for diagnostics."""
        return {
            "consecutive_failures": self._consecutive_failures,
            "total_failures": self._total_failures,
            "is_in_backoff": self.is_in_backoff,
            "remaining_backoff_seconds": round(self.remaining_backoff, 1),
            "last_failure_time": self._last_failure_time,
        }


async def retry_async(
    func: Callable[[], Awaitable[T]],
    config: BackoffConfig | None = None,
    on_retry: Callable[[int, Exception, float], None] | None = None,
    retry_exceptions: tuple[type[Exception], ...] | None = None,
    should_retry: Callable[[Exception], bool] | None = None,
    retry_delay: Callable[[Exception, float], float] | None = None,
) -> T:
    """Execute async function with retry logic and exponential backoff.

    Retries the given async function on failure with exponential backoff
    delays between attempts.

    Args:
        func: Async function to execute (takes no arguments)
        config: Backoff configuration
        on_retry: Optional callback called on each retry with
                  (attempt_number, exception, delay_seconds)
        retry_exceptions: Tuple of exception types to retry on.
                         If None, retries on all exceptions.
        should_retry: Optional predicate on the caught exception. When it
                      returns False the exception is re-raised immediately
                      (used to skip non-retryable HTTP 4xx responses).
        retry_delay: Optional hook to override the computed backoff delay for
                     a given exception (used to honor Retry-After on 429).

    Returns:
        Result of successful function call

    Raises:
        Last exception if all retries exhausted

    Example:
        async def fetch():
            return await api.get_data()

        result = await retry_async(
            fetch,
            config=BackoffConfig(max_retries=3),
            retry_exceptions=(TimeoutError, ConnectionError),
        )
    """
    cfg = config or BackoffConfig()
    last_exception: Exception | None = None
    retry_on = retry_exceptions or (Exception,)

    for attempt in range(cfg.max_retries + 1):
        try:
            return await func()
        except retry_on as err:
            last_exception = err

            if should_retry is not None and not should_retry(err):
                # Non-retryable (e.g. HTTP 4xx): fail fast, don't burn the
                # poll interval on requests that will never succeed.
                break

            if attempt >= cfg.max_retries:
                # No more retries
                break

            # Calculate delay for this attempt
            exponent = attempt
            base_delay = cfg.initial_delay * (cfg.multiplier**exponent)
            delay = min(base_delay, cfg.max_delay)

            # Apply jitter
            if cfg.jitter_factor > 0:
                jitter_range = delay * cfg.jitter_factor
                jitter = random.uniform(-jitter_range, jitter_range)
                delay = max(0.1, delay + jitter)

            if retry_delay is not None:
                delay = retry_delay(err, delay)

            if on_retry:
                on_retry(attempt + 1, err, delay)
            else:
                _LOGGER.debug(
                    "Retry %d/%d after %.1fs: %s",
                    attempt + 1,
                    cfg.max_retries,
                    delay,
                    err,
                )

            await asyncio.sleep(delay)

    # All retries exhausted
    if last_exception:
        raise last_exception
    raise RuntimeError("retry_async completed without result or exception")


class RateLimiter:
    """Simple rate limiter for API calls.

    Enforces a minimum interval between calls to prevent API abuse.

    Example:
        limiter = RateLimiter(min_interval=10.0)

        async def get_status():
            await limiter.acquire()  # Waits if called too soon
            return await api.get_status()
    """

    def __init__(self, min_interval: float = 1.0):
        """Initialize rate limiter.

        Args:
            min_interval: Minimum seconds between calls
        """
        self.min_interval = min_interval
        # None, not 0: `time.monotonic()` starts near zero on a freshly
        # booted host, so a 0 sentinel reads as "called just now" and the
        # first call sleeps out the whole window (C16) — the same bug class
        # already root-caused for `_last_mac_discovery_attempt`.
        self._last_call: float | None = None
        # Created lazily: __init__ may run without a running event loop
        self._lock: asyncio.Lock | None = None

    @property
    def time_until_allowed(self) -> float:
        """Seconds until next call is allowed."""
        if self._last_call is None:
            return 0
        elapsed = time.monotonic() - self._last_call
        return max(0, self.min_interval - elapsed)

    async def acquire(self) -> None:
        """Wait until a call is allowed, then mark as called.

        Serialized with a lock: the check-sleep-set sequence yields at the
        sleep, so unlocked concurrent callers could all pass within
        min_interval of each other.
        """
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            wait_time = self.time_until_allowed
            if wait_time > 0:
                _LOGGER.debug("Rate limiting: waiting %.1fs", wait_time)
                await asyncio.sleep(wait_time)
            self._last_call = time.monotonic()

