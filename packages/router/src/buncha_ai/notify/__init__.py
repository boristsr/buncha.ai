"""Notification subsystem (#110): event catalog + bus + pluggable providers.

The public surface emitters and startup code use:

- the catalog events (``ServerStatusChanged``, ``TrafficSpike``,
  ``UserRegistrationPending``, ``LoginStorm``, ``ProbeNotification``) and the structural
  ``NotifyEvent`` protocol;
- ``emit(event)`` — fire-and-forget publish from any router component;
- ``get_manager()`` / ``notification_loop()`` — startup wires the loop, and providers
  register themselves on the manager (Gotify via ``maybe_register_gotify``, #111).

Design rules live in the submodules: enable/disable semantics and storm guards
(manager.py), provider contract and the credential rule — env-only secrets, with the one
exception #325 approved for the Gotify app token (providers.py), the
detector heuristic (detector.py).
"""
from __future__ import annotations

from .events import (
    AccountDeleted,
    AccountDisabled,
    AccountEnabled,
    ConfigPostureChanged,
    CredentialsInvalidatedByAdmin,
    EngineAddressBlocked,
    EngineGuardReleased,
    EngineGuardStopped,
    LoginStorm,
    NotifyEvent,
    ProbeNotification,
    ServerEditedByAdmin,
    ServerStatusChanged,
    SignupStorm,
    TrafficSpike,
    UserRegistrationPending,
)
from .manager import NotificationManager, emit, get_manager, notification_loop
from .providers import GotifyProvider, LogProvider, NotificationProvider, maybe_register_gotify

__all__ = [
    "AccountDeleted",
    "AccountDisabled",
    "AccountEnabled",
    "ConfigPostureChanged",
    "CredentialsInvalidatedByAdmin",
    "EngineAddressBlocked",
    "EngineGuardReleased",
    "EngineGuardStopped",
    "GotifyProvider",
    "LogProvider",
    "LoginStorm",
    "NotificationManager",
    "NotificationProvider",
    "NotifyEvent",
    "ProbeNotification",
    "ServerEditedByAdmin",
    "ServerStatusChanged",
    "SignupStorm",
    "TrafficSpike",
    "UserRegistrationPending",
    "emit",
    "get_manager",
    "maybe_register_gotify",
    "notification_loop",
]
