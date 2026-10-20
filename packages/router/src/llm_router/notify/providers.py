"""Notification providers (#110): the pluggable delivery end of the bus.

Provider interface: a ``name`` — the key used by the runtime setting
``notify_disabled_providers`` — and ``async def send(event)``. Providers are passive:
the bus dispatch loop calls them; they are never touched on the request hot path. The
bus wraps every call and logs ``notify_provider_error``, so a broken provider can
never stall delivery for the others.

The built-in provider mirrors every event into the router's structured log: an
always-available record of bus traffic, and the reference implementation a new
provider should start from. Later providers (Gotify #111, Discord, webhooks, …) are
added with ``register_provider`` at startup.

Design rule (#110): a provider's *secrets* — e.g. the Gotify app token — come from
environment variables only, never from ``Setting`` rows, so they are never readable
through the admin pages or REST API.
"""
from __future__ import annotations

from typing import Protocol

from ..logging_config import get_logger
from .events import NotifyEvent


class NotificationProvider(Protocol):
    """What the bus expects from a delivery target."""

    @property
    def name(self) -> str: ...

    async def send(self, event: NotifyEvent) -> None: ...


class LogProvider:
    """Built-in provider: events land in the router's structured log (#110)."""

    name = "log"

    async def send(self, event: NotifyEvent) -> None:
        # `notify_event`, not `event`: structlog's bound-logger methods already name their
        # first positional message argument `event`, so an `event=` kwarg would collide.
        get_logger("notify").info(
            "notification", provider=self.name, notify_event=event.event_name, **event.payload()
        )
