"""Core business logic for Samsung Frame Art V2 integration."""
from .retry import ExponentialBackoff, BackoffConfig, retry_async
from .state_machine import TVStateMachine, TVPowerState, StateEvent, StateContext
from .errors import (
    FrameTVError,
    ConnectionError,
    CommandError,
    TimeoutError,
    AuthenticationError,
)

__all__ = [
    "ExponentialBackoff",
    "BackoffConfig",
    "retry_async",
    "TVStateMachine",
    "TVPowerState",
    "StateEvent",
    "StateContext",
    "FrameTVError",
    "ConnectionError",
    "CommandError",
    "TimeoutError",
    "AuthenticationError",
]
