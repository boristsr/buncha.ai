"""Notification providers (#110): the pluggable delivery end of the bus.

Provider interface: a ``name`` — the key used by the runtime setting
``notify_disabled_providers`` — and ``async def send(event)``. Providers are passive:
the bus dispatch loop calls them; they are never touched on the request hot path. The
bus wraps every call and logs ``notify_provider_error``, so a broken provider can
never stall delivery for the others.

The built-in provider mirrors every event into the router's structured log: an
always-available record of bus traffic, and the reference implementation a new
provider should start from. Gotify (#111) is the second built-in: it registers at
startup via ``maybe_register_gotify`` only when its env-only creds are present.
Later providers (Discord, webhooks, …) follow the same pattern with
``manager.register(...)`` at startup.

Design rule (#110): a provider's *secrets* — e.g. the Gotify app token — come from
environment variables only, never from ``Setting`` rows, so they are never readable
through the admin pages or REST API.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import httpx

from ..config import get_settings
from ..logging_config import get_logger, redact_url
from .events import NotifyEvent

if TYPE_CHECKING:
    from .manager import NotificationManager  # typing-only: manager imports this module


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


def _render_body(event: NotifyEvent) -> str:
    """Message body for text-shaped providers: the payload as key=value pairs."""
    payload = event.payload()
    if not payload:
        return event.headline()
    return " | ".join(f"{key}={value}" for key, value in payload.items())


class GotifyProvider:
    """Gotify delivery (#111): one POST ``{url}/message`` per event, authenticated with the
    app token in the ``X-Gotify-Key`` header (#274).

    Gotify accepts the token two ways, ``?token=`` and the header, and the header is the only one
    the router can keep out of its log. httpx prints every request line at INFO with the full URL,
    query string included, so the documented query form wrote the app token to stdout on every
    notification — including successful ones — and `raise_for_status()` repeated it in the
    exception text the bus logs. A credential that reaches the log is one an operator ships to a
    log pipeline, a support bundle or a chat window, and this one posts to the admins' own alerts.

    Configuration (#111): URL + token are env-only settings (design rule above) — the token
    is never stored in the DB or rendered anywhere. Priority is re-read per send from the
    runtime-editable ``notify_gotify_priority``, so Settings-page tweaks apply to the next
    event without a restart. Each message carries ``extras`` (event name + full payload):
    Gotify clients filter on that metadata, which is the per-recipient targeting hook —
    Gotify itself scopes visibility per user/app.

    ``transport`` is the httpx seam tests use (``MockTransport``); production leaves it None.
    """

    name = "gotify"

    def __init__(
        self,
        url: str,
        token: str,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._transport = transport
        self._timeout_s = timeout_s

    async def send(self, event: NotifyEvent) -> None:
        body = {
            "title": event.headline(),
            "message": _render_body(event),
            "priority": get_settings().notify_gotify_priority,
            "extras": {"llm_router_event": event.event_name, **event.payload()},
        }
        async with httpx.AsyncClient(
            timeout=self._timeout_s,
            transport=self._transport,
            headers={"X-Gotify-Key": self._token},
        ) as client:
            response = await client.post(f"{self._url}/message", json=body)
        if response.status_code >= 400:
            # `raise_for_status()`'s message ends with the full request URL. That is harmless here
            # now that the token is a header, but the bus logs this text verbatim, so the message
            # is built from the parts that are safe to read: the code and the URL without its query
            # string or userinfo (#274). The exception class is the one `raise_for_status()` raised,
            # so anything catching it (including tests written against the old form) still matches.
            raise httpx.HTTPStatusError(
                f"Gotify answered {response.status_code}"
                f"{f' {response.reason_phrase}' if response.reason_phrase else ''}"
                f" for {redact_url(str(response.request.url))}",
                request=response.request,
                response=response,
            )


def maybe_register_gotify(manager: NotificationManager) -> bool:
    """Register the Gotify provider when the env-only creds are present (#111); no-op
    otherwise. Idempotent — the manager dedupes providers by name — so startup code may
    call it unconditionally. Returns whether the provider is active on the bus.

    Whether Gotify is *used* remains runtime-toggleable without creds changes: listing
    'gotify' in notify_disabled_providers silences it like any other provider.
    """
    settings = get_settings()
    if not settings.notify_gotify_url or not settings.notify_gotify_token:
        return False
    manager.register(
        GotifyProvider(url=settings.notify_gotify_url, token=settings.notify_gotify_token)
    )
    return True
