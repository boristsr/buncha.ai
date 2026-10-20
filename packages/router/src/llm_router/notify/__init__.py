"""Notification subsystem (#110): event catalog + bus + pluggable providers.

The public surface emitters and startup code use:

- the catalog events (``ServerStatusChanged``, ``TrafficSpike``,
  ``UserRegistrationPending``) and the structural ``NotifyEvent`` protocol;
- ``emit(event)`` — fire-and-forget publish from any router component;
- ``get_manager()`` / ``notification_loop()`` — startup wires the loop, and a provider
  registers itself on the manager (Gotify arrives in #111).

Design rules live in the submodules: enable/disable semantics and storm guards
(manager.py), provider contract and the env-only-secrets rule (providers.py), the
detector heuristic (detector.py).
"""
from __future__ import annotations

from .events import NotifyEvent, ServerStatusChanged, TrafficSpike, UserRegistrationPending
from .manager import NotificationManager, emit, get_manager, notification_loop
from .providers import LogProvider, NotificationProvider

__all__ = [
    "LogProvider",
    "NotificationManager",
    "NotificationProvider",
    "NotifyEvent",
    "ServerStatusChanged",
    "TrafficSpike",
    "UserRegistrationPending",
    "emit",
    "get_manager",
    "notification_loop",
]
