"""Custom exceptions for Samsung Frame Art V2 integration."""
from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError


class FrameTVError(HomeAssistantError):
    """Base exception for Frame TV integration.

    Rooted in `HomeAssistantError` (P#8) so that any of these escaping a
    service call is reported to the caller instead of surfacing as an
    unhandled traceback. `homeassistant.exceptions` imports nothing from this
    integration, so there is no import cycle: `core/` is imported by `api/`,
    which already imports Home Assistant helpers itself.
    """

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details = details or {}


class ConnectionError(FrameTVError):
    """Error establishing or maintaining connection to TV."""

    pass


class CommandError(FrameTVError):
    """Error executing a command on the TV."""

    def __init__(
        self,
        message: str,
        command: str | None = None,
        details: dict | None = None,
    ):
        super().__init__(message, details)
        self.command = command


class TimeoutError(FrameTVError):
    """Operation timed out."""

    def __init__(
        self,
        message: str,
        operation: str | None = None,
        timeout_seconds: float | None = None,
        details: dict | None = None,
    ):
        super().__init__(message, details)
        self.operation = operation
        self.timeout_seconds = timeout_seconds


class AuthenticationError(FrameTVError):
    """Authentication or authorization error."""

    pass


class SmartThingsError(FrameTVError):
    """Error communicating with SmartThings API."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        details: dict | None = None,
    ):
        super().__init__(message, details)
        self.status_code = status_code


class WebSocketError(FrameTVError):
    """WebSocket communication error."""

    pass


class ArtModeError(FrameTVError):
    """Error with art mode operations."""

    pass


class StateTransitionError(FrameTVError):
    """Invalid state transition attempted."""

    def __init__(
        self,
        message: str,
        from_state: str | None = None,
        to_state: str | None = None,
        event: str | None = None,
        details: dict | None = None,
    ):
        super().__init__(message, details)
        self.from_state = from_state
        self.to_state = to_state
        self.event = event
