"""Art Mode API wrapper with backoff and error handling.

Provides a clean interface to the samsungtvws art mode API with:
- Exponential backoff on consecutive failures
- Timeout handling for all operations
- Partial success handling (some operations may succeed while others fail)
- Comprehensive logging for debugging
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any

from websockets.exceptions import ConnectionClosed

from ..const import compose_matte_id
from ..core.retry import ExponentialBackoff, BackoffConfig
from ..samsungtvws.async_art import SamsungTVAsyncArt

_LOGGER = logging.getLogger(__name__)

# Motion-sensor sensitivity: friendly level <-> TV API value
SENSITIVITY_TO_TV = {"off": "0", "low": "1", "medium": "2", "high": "3"}
TV_TO_SENSITIVITY = {v: k for k, v in SENSITIVITY_TO_TV.items()}


@dataclass
class ArtModeConfig:
    """Configuration for Art Mode API.

    Attributes:
        default_timeout: Default timeout for API calls in seconds
        backoff_config: Configuration for exponential backoff
    """

    default_timeout: float = 4.0
    backoff_config: BackoffConfig = field(
        default_factory=lambda: BackoffConfig(
            initial_delay=1.0,
            max_delay=60.0,
            multiplier=2.0,
            jitter_factor=0.25,
            max_retries=5,
        )
    )


@dataclass
class ArtModeData:
    """Container for art mode data from the TV.

    Attributes:
        artwork_list: List of available artwork
        current_artwork: Currently displayed artwork info
        slideshow_status: Slideshow configuration
        brightness: Art mode brightness (0-100 scale)
        art_mode_status: Current art mode status ("on", "off", "unavailable")
        from_cache: True when this object is a replay of an earlier fetch
            (the backoff path in fetch_all) rather than live TV data. Callers
            must not treat cached values as fresh evidence about the TV.
    """

    artwork_list: list[dict] = field(default_factory=list)
    current_artwork: dict | None = None
    slideshow_status: dict | None = None
    brightness: int | None = None
    motion_sensitivity: str | None = None
    art_mode_status: str = "unavailable"
    from_cache: bool = False

    @property
    def artwork_count(self) -> int:
        """Number of available artworks."""
        return len(self.artwork_list)



class ArtModeAPI:
    """Art Mode API wrapper with backoff and error handling.

    Provides a robust interface to Samsung Frame TV art mode features
    with automatic backoff on consecutive failures.

    Example:
        api = ArtModeAPI(ws_manager, config)

        # Check if in backoff
        if api.is_in_backoff:
            print(f"Waiting {api.remaining_backoff}s before retry")
            return

        # Fetch all art data
        data = await api.fetch_all()
        print(f"Found {data.artwork_count} artworks")

        # Select artwork
        await api.select_artwork("content_123", show=True)
    """

    def __init__(
        self,
        connection_manager,
        config: ArtModeConfig | None = None,
    ):
        """Initialize Art Mode API.

        Args:
            connection_manager: object exposing the live art client via an
                `art` attribute (WebSocketManager). The client instance is
                resolved per call, never cached — it is replaced on every
                reconnect, and a cached reference would keep driving the old,
                closed connection.
            config: API configuration
        """
        self._manager = connection_manager
        self._config = config or ArtModeConfig()
        self._backoff = ExponentialBackoff(self._config.backoff_config)

        # Cached data
        self._last_data: ArtModeData | None = None
        self._last_fetch_time: float = 0

    @property
    def _art(self) -> SamsungTVAsyncArt | None:
        """The live art client, or None while disconnected."""
        return self._manager.art

    @property
    def is_in_backoff(self) -> bool:
        """Check if API is in backoff period."""
        return self._backoff.is_in_backoff

    @property
    def remaining_backoff(self) -> float:
        """Seconds remaining in backoff period."""
        return self._backoff.remaining_backoff

    @property
    def failure_count(self) -> int:
        """Consecutive failure count."""
        return self._backoff.failure_count


    @property
    def is_available(self) -> bool:
        """Check the manager flag AND the art socket itself.

        The manager check is load-bearing: between _mark_dead() and the next
        reconnect the client object still exists, and calling into it would
        trigger the vendored library's auto-reopen — a brand-new TV
        connection the manager doesn't track or monitor (the session-slot
        exhaustion class fixed 2026-07-05). Every public method gates on
        this property.

        `is_connected` alone is not enough (2026-08-04): it is a lagging
        flag, so in the window between the art socket dying and the monitor
        task calling _mark_dead, async_art.start_listening() would hit
        `if not self.is_alive(): await self.open()` and hand the TV a fresh
        connection — the forbidden false-wake path. Gate on transport truth
        as well. Safe because ArtModeAPI is never used during connect().
        """
        return bool(
            self._manager.is_connected
            and self._art is not None
            and self._art.is_alive()
        )

    def _report_transport_error(self, err: BaseException, context: str) -> None:
        """Tell the manager the socket is gone.

        Without this a dead art channel is invisible to the manager: it keeps
        _is_connected=True until the staleness check fires (up to 30 min),
        and every art call in between risks the vendored auto-reopen of an
        untracked socket.
        """
        _LOGGER.warning(
            "Art transport error during %s: %s: %s",
            context,
            type(err).__name__,
            err,
        )
        mark_dead = getattr(self._manager, "mark_transport_dead", None)
        if callable(mark_dead):
            mark_dead(f"art {context} failed: {type(err).__name__}")

    async def check_status_only(self, timeout: float | None = None) -> ArtModeData:
        """Lightweight check — only fetch art mode status.

        Use this when TV is ON but not in art mode to avoid
        timeouts on art API calls that won't respond.
        Failures here do NOT trigger backoff since they're expected
        when the TV is on a regular input.

        Args:
            timeout: Override default timeout

        Returns:
            ArtModeData with only art_mode_status populated
        """
        if not self.is_available:
            return ArtModeData()

        data = ArtModeData()
        timeout = timeout or self._config.default_timeout

        try:
            status = await asyncio.wait_for(
                self._art.get_artmode(),
                timeout=timeout,
            )
            if isinstance(status, str):
                data.art_mode_status = status.lower()
            elif isinstance(status, dict):
                data.art_mode_status = status.get("value", "").lower()
            # Success: reset backoff since art API is responsive
            self._backoff.record_success()
        except asyncio.TimeoutError:
            # Expected when the TV is on a regular input: the art channel
            # simply doesn't answer. Not a failure — no backoff.
            _LOGGER.debug(
                "Art status check timed out (expected when not in art mode)"
            )
        except (ConnectionClosed, OSError) as err:
            # NOT expected: the socket itself is gone. Silence here left the
            # manager believing it was connected.
            self._report_transport_error(err, "status check")
        except Exception as err:
            _LOGGER.debug("Art status check failed: %s: %s", type(err).__name__, err)

        return data

    async def fetch_all(self, timeout: float | None = None) -> ArtModeData:
        """Fetch all art mode data.

        Only call this when TV is confirmed in art mode.
        Fetches art mode status first, then remaining data in parallel.

        Args:
            timeout: Override default timeout

        Returns:
            ArtModeData with fetched information

        Note:
            If in backoff period, returns last cached data or empty data.
        """
        if self.is_in_backoff:
            _LOGGER.debug(
                "Art API in backoff (%.1fs remaining), returning cached data",
                self.remaining_backoff,
            )
            # Flag the replay so callers can tell a stale echo from a live
            # read (a copy — the stored cache stays marked live).
            if self._last_data is None:
                return ArtModeData(from_cache=True)
            return replace(self._last_data, from_cache=True)

        if not self.is_available:
            _LOGGER.debug("Art client not available")
            return ArtModeData()

        data = ArtModeData()
        timeout = timeout or self._config.default_timeout
        had_any_success = False
        errors: list[str] = []

        # Fetch art mode status first (gate for remaining calls)
        try:
            status = await asyncio.wait_for(
                self._art.get_artmode(),
                timeout=timeout,
            )
            if isinstance(status, str):
                data.art_mode_status = status.lower()
            elif isinstance(status, dict):
                data.art_mode_status = status.get("value", "").lower()
            had_any_success = True
        except asyncio.TimeoutError:
            errors.append("get_artmode timeout")
        except (ConnectionClosed, OSError) as err:
            self._report_transport_error(err, "fetch_all status")
            errors.append(f"get_artmode: {err}")
        except Exception as err:
            errors.append(f"get_artmode: {err}")

        # If status check failed, don't bother with remaining calls
        if not had_any_success:
            delay = self._backoff.record_failure()
            _LOGGER.warning(
                "Art API status check failed, backoff for %.1fs",
                delay,
            )
            return data

        # Fetch remaining data in parallel for better performance
        async def _fetch_artwork() -> list[dict] | None:
            try:
                result = await asyncio.wait_for(
                    self._art.available(), timeout=timeout
                )
                return result
            except asyncio.TimeoutError:
                errors.append("available timeout")
            except (ConnectionClosed, OSError) as err:
                self._report_transport_error(err, "available")
                errors.append(f"available: {err}")
                return None
            except Exception as err:
                errors.append(f"available: {err}")
            return None

        async def _fetch_current() -> dict | None:
            try:
                result = await asyncio.wait_for(
                    self._art.get_current(), timeout=timeout / 2
                )
                return result
            except asyncio.TimeoutError:
                errors.append("get_current timeout")
            except (ConnectionClosed, OSError) as err:
                self._report_transport_error(err, "get_current")
                errors.append(f"get_current: {err}")
                return None
            except Exception as err:
                errors.append(f"get_current: {err}")
            return None

        async def _fetch_slideshow() -> dict | None:
            try:
                result = await asyncio.wait_for(
                    self._art.get_slideshow_status(), timeout=timeout / 2
                )
                return result
            except asyncio.TimeoutError:
                errors.append("get_slideshow_status timeout")
            except (ConnectionClosed, OSError) as err:
                self._report_transport_error(err, "get_slideshow_status")
                errors.append(f"get_slideshow_status: {err}")
                return None
            except Exception as err:
                errors.append(f"get_slideshow_status: {err}")
            return None

        async def _fetch_brightness() -> int | None:
            try:
                brightness = await asyncio.wait_for(
                    self._art.get_brightness(), timeout=timeout / 2
                )
                if brightness is not None:
                    if isinstance(brightness, dict):
                        raw_value = int(brightness.get("value", 0))
                    else:
                        raw_value = int(brightness)
                    return raw_value * 10
            except asyncio.TimeoutError:
                errors.append("get_brightness timeout")
            except (ConnectionClosed, OSError) as err:
                self._report_transport_error(err, "get_brightness")
                errors.append(f"get_brightness: {err}")
                return None
            except Exception as err:
                errors.append(f"get_brightness: {err}")
            return None

        async def _fetch_motion_sensitivity() -> str | None:
            try:
                result = await asyncio.wait_for(
                    self._art.get_artmode_settings("motion_sensitivity"),
                    timeout=timeout / 2,
                )
                if isinstance(result, dict):
                    raw = result.get("value", "2")
                else:
                    raw = str(result)
                return TV_TO_SENSITIVITY.get(str(raw), "medium")
            except asyncio.TimeoutError:
                errors.append("motion_sensitivity timeout")
            except (ConnectionClosed, OSError) as err:
                self._report_transport_error(err, "motion_sensitivity")
                errors.append(f"motion_sensitivity: {err}")
                return None
            except Exception as err:
                errors.append(f"motion_sensitivity: {err}")
            return None

        # Run all fetches concurrently
        artwork, current, slideshow, brightness, motion = await asyncio.gather(
            _fetch_artwork(),
            _fetch_current(),
            _fetch_slideshow(),
            _fetch_brightness(),
            _fetch_motion_sensitivity(),
        )

        if artwork:
            data.artwork_list = artwork
        if current:
            data.current_artwork = current
        data.slideshow_status = slideshow
        data.brightness = brightness
        data.motion_sensitivity = motion

        # Log errors if any
        if errors:
            _LOGGER.debug("Art API errors: %s", ", ".join(errors))

        # Update backoff/cache — status succeeded so record success
        self._backoff.record_success()
        self._last_data = data
        self._last_fetch_time = time.monotonic()

        return data


    async def select_artwork(
        self,
        content_id: str,
        show: bool = True,
        timeout: float | None = None,
    ) -> bool:
        """Select and display artwork.

        Args:
            content_id: Artwork content ID
            show: Whether to display immediately
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout

        try:
            result = await asyncio.wait_for(
                self._art.select_image(content_id, show=show),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            _LOGGER.warning("Select artwork timeout: %s", content_id)
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "select_artwork")
            return False
        except Exception as err:
            _LOGGER.error("Select artwork error: %s", err)
            return False

        if not result:
            # No d2d reply: the TV never confirmed the selection (C3).
            _LOGGER.warning(
                "Select artwork %s not confirmed by the TV", content_id
            )
            return False

        _LOGGER.debug("Selected artwork: %s", content_id)
        return True

    async def upload_image(
        self,
        data: bytes,
        file_type: str = "JPEG",
        matte: str | None = None,
        timeout: float = 30.0,
    ) -> str | None:
        """Upload an image to the TV.

        Args:
            data: Image data bytes
            file_type: Image type (JPEG, PNG, etc.)
            matte: Optional matte style
            timeout: Upload timeout (longer than default)

        Returns:
            Content ID of uploaded image or None on failure
        """
        if not self.is_available:
            return None

        try:
            result = await asyncio.wait_for(
                # portrait_matte must be passed too: the library defaults it
                # to "shadowbox_polar", so matte=None produced a picture with
                # no landscape matte but a shadowbox portrait matte.
                self._art.upload(
                    data,
                    file_type=file_type,
                    matte=matte,
                    portrait_matte=matte,
                ),
                timeout=timeout,
            )
            _LOGGER.debug("Uploaded image: %s", result)
            return result
        except asyncio.TimeoutError:
            _LOGGER.warning("Upload image timeout")
            return None
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "upload_image")
            return None
        except Exception as err:
            _LOGGER.error("Upload image error: %s", err)
            return None

    async def delete_artwork(
        self,
        content_id: str,
        timeout: float | None = None,
    ) -> bool:
        """Delete artwork from the TV.

        Args:
            content_id: Artwork content ID
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout

        try:
            result = await asyncio.wait_for(
                self._art.delete(content_id),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            _LOGGER.warning("Delete artwork timeout: %s", content_id)
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "delete_artwork")
            return False
        except Exception as err:
            _LOGGER.error("Delete artwork error: %s", err)
            return False

        if not result:
            # No d2d reply: the deletion was never confirmed (C3). Reporting
            # success evicts the thumbnail cache for artwork still on the TV.
            _LOGGER.warning(
                "Delete of artwork %s not confirmed by the TV", content_id
            )
            return False

        _LOGGER.debug("Deleted artwork: %s", content_id)
        return True

    async def set_brightness(
        self,
        brightness: int,
        timeout: float | None = None,
    ) -> bool:
        """Set art mode brightness.

        Args:
            brightness: Brightness level 0-100 (UI scale)
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout

        try:
            # Convert from UI scale (0-100) to TV scale ("0"-"10" string)
            tv_brightness = str(max(0, min(10, brightness // 10)))
            await asyncio.wait_for(
                self._art.set_brightness(tv_brightness),
                timeout=timeout,
            )
            _LOGGER.debug("Set brightness: %d (TV: %s)", brightness, tv_brightness)
            return True
        except asyncio.TimeoutError:
            _LOGGER.warning("Set brightness timeout")
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "set_brightness")
            return False
        except Exception as err:
            _LOGGER.error("Set brightness error: %s", err)
            return False

    async def set_matte(
        self,
        content_id: str,
        matte_type: str,
        matte_color: str = "neutral",
        timeout: float | None = None,
    ) -> bool:
        """Set artwork matte.

        Args:
            content_id: Artwork content ID
            matte_type: Matte type (none, modern, etc.)
            matte_color: Matte color
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout

        matte = compose_matte_id(matte_type, matte_color)

        try:
            result = await asyncio.wait_for(
                self._art.change_matte(content_id, matte),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            _LOGGER.warning("Set matte timeout")
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "set_matte")
            return False
        except Exception as err:
            _LOGGER.error("Set matte error: %s", err)
            return False

        if not result:
            # No d2d reply: the matte was never confirmed applied (C3). A TV
            # that silently ignores an unsupported matte lands here.
            _LOGGER.warning(
                "Matte %s on %s not confirmed by the TV", matte, content_id
            )
            return False

        _LOGGER.debug("Set matte: %s on %s", matte, content_id)
        return True

    async def set_slideshow(
        self,
        duration: int = 15,
        shuffle: bool = True,
        category: int = 2,
        timeout: float | None = None,
    ) -> bool:
        """Configure slideshow.

        Args:
            duration: Minutes between artwork changes
            shuffle: Whether to shuffle artwork
            category: Category (2 = my pictures)
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout

        try:
            await asyncio.wait_for(
                self._art.set_slideshow_status(
                    duration=duration,
                    type=shuffle,
                    category=category,
                ),
                timeout=timeout,
            )
            _LOGGER.debug(
                "Set slideshow: duration=%d, shuffle=%s, category=%d",
                duration,
                shuffle,
                category,
            )
            return True
        except asyncio.TimeoutError:
            _LOGGER.warning("Set slideshow timeout")
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "set_slideshow")
            return False
        except Exception as err:
            _LOGGER.error("Set slideshow error: %s", err)
            return False

    async def set_favorite(
        self,
        content_id: str,
        is_favorite: bool,
        timeout: float | None = None,
    ) -> bool:
        """Set artwork as favorite.

        Args:
            content_id: Artwork content ID
            is_favorite: Whether to mark as favorite
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout

        try:
            await asyncio.wait_for(
                self._art.set_favourite(content_id, "on" if is_favorite else "off"),
                timeout=timeout,
            )
            _LOGGER.debug("Set favorite: %s = %s", content_id, is_favorite)
            return True
        except asyncio.TimeoutError:
            _LOGGER.warning("Set favorite timeout")
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "set_favorite")
            return False
        except Exception as err:
            _LOGGER.error("Set favorite error: %s", err)
            return False

    async def set_photo_filter(
        self,
        content_id: str,
        filter_id: str,
        timeout: float | None = None,
    ) -> bool:
        """Apply a photo filter to an artwork.

        Args:
            content_id: Artwork content ID
            filter_id: Filter ID from get_photo_filter_list
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout

        try:
            result = await asyncio.wait_for(
                self._art.set_photo_filter(content_id, filter_id),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            self._backoff.record_failure()
            _LOGGER.warning("Set photo filter timeout: %s", content_id)
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "set_photo_filter")
            return False
        except Exception as err:
            self._backoff.record_failure(err)
            _LOGGER.error("Set photo filter error: %s", err)
            return False

        if not result:
            # No d2d reply: the filter was not confirmed applied. Reporting
            # success here would make the service lie.
            self._backoff.record_failure()
            _LOGGER.warning(
                "Set photo filter %s on %s not confirmed by the TV",
                filter_id,
                content_id,
            )
            return False

        self._backoff.record_success()
        _LOGGER.debug("Set photo filter %s on %s", filter_id, content_id)
        return True

    async def set_motion_sensitivity(
        self,
        value: str,
        timeout: float | None = None,
    ) -> bool:
        """Set the art-mode motion sensor sensitivity.

        Args:
            value: Either a friendly level ("off"/"low"/"medium"/"high") or
                the TV-scale string it maps to ("0".."3"); anything else is
                passed through unchanged.
            timeout: Operation timeout

        Returns:
            True if successful
        """
        if not self.is_available:
            return False

        timeout = timeout or self._config.default_timeout
        api_value = SENSITIVITY_TO_TV.get(str(value).lower(), str(value))

        try:
            await asyncio.wait_for(
                self._art.set_motion_sensitivity(api_value),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            self._backoff.record_failure()
            _LOGGER.warning("Set motion sensitivity timeout")
            return False
        except (ConnectionClosed, OSError) as err:
            self._backoff.record_failure(err)
            self._report_transport_error(err, "set_motion_sensitivity")
            return False
        except Exception as err:
            self._backoff.record_failure(err)
            _LOGGER.error("Set motion sensitivity error: %s", err)
            return False

        self._backoff.record_success()
        _LOGGER.debug("Set motion sensitivity: %s (TV: %s)", value, api_value)
        return True

    def reset_backoff(self) -> None:
        """Reset backoff state."""
        self._backoff.reset()

    def get_stats(self) -> dict[str, Any]:
        """Get API statistics for diagnostics."""
        return {
            "is_available": self.is_available,
            "is_in_backoff": self.is_in_backoff,
            "backoff_remaining": round(self.remaining_backoff, 1),
            "consecutive_failures": self.failure_count,
            "total_failures": self._backoff.total_failures,
            "last_fetch_age": (
                round(time.monotonic() - self._last_fetch_time, 1)
                if self._last_fetch_time > 0
                else None
            ),
            "cached_artwork_count": (
                self._last_data.artwork_count if self._last_data else 0
            ),
        }
