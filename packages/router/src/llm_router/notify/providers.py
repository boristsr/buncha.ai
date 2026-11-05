"""Notification providers (#110): the pluggable delivery end of the bus.

Provider interface: a ``name`` — the key used by the runtime setting
``notify_disabled_providers`` — and ``async def send(event)``. Providers are passive:
the bus dispatch loop calls them; they are never touched on the request hot path. The
bus wraps every call and logs ``notify_provider_error``, so a broken provider can
never stall delivery for the others.

The built-in provider mirrors every event into the router's structured log: an
always-available record of bus traffic, and the reference implementation a new
provider should start from. Gotify (#111) is the second built-in: it is always on the
bus (`maybe_register_gotify`) and decides per send whether it has a URL and a token to
use, so configuring it on the Settings page takes effect on the next event (#325).
Later providers (Discord, webhooks, …) follow the same pattern with
``manager.register(...)`` at startup.

Design rule (#110, #111 — amended for one pair by #325): a provider's *secrets* come from
environment variables only, never from ``Setting`` rows, so they are never readable
through the admin pages or REST API. ``notify_gotify_token`` is the single exception the
maintainer approved: it is a runtime setting, stored as #247's envelope under
``engine_secret``, masked in every outward read, never exported, and decrypted only inside
the send that posts it. The distinction is what a token can do — it posts an alert, it cannot
read anybody's stored engine credential or personal data. Anything else in that class (the
signing secrets, ``engine_secret``, ``pii_secret``, client keys, admin tokens, tunnel tokens)
stays out of ``Setting`` rows entirely.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..config import get_settings
from ..engine_keys import CredentialUnreadable
from ..logging_config import get_logger, redact_url
from ..settings_runtime import read_credential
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

    Configuration (#111 as amended by #325): URL and token are runtime settings whose default is the
    environment, and both are **read per send** the way `notify_gotify_priority` always was — so
    pointing Gotify at a server from the Settings page takes effect on the next event rather than at
    the next restart, which was the complaint #325 exists to answer. Each half empty skips the send
    with one named `gotify_not_configured` line (#111's reason for the old boot-time check, reproduced
    per send rather than dropped: a half-configured provider delivers nothing, it does not fail every
    delivery). The token arrives as #247's ciphertext and is decrypted only here, inside the one send
    that posts it, so nothing else that holds the settings object can print it.

    ``transport`` is the httpx seam tests use (``MockTransport``); production leaves it None.
    """

    name = "gotify"

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self._transport = transport
        self._timeout_s = timeout_s

    async def send(self, event: NotifyEvent) -> None:
        settings = get_settings()
        url = str(settings.notify_gotify_url or "").rstrip("/")
        if not url:
            _not_configured("no URL is set")
            return
        url = _strip_credential_query(url)
        try:
            token = read_credential("notify_gotify_token", settings.notify_gotify_token)
        except CredentialUnreadable:
            # `decrypt_credential` already wrote the named line with #247's remedy. Skipping is the
            # only honest answer: sending without a credential would either be refused by Gotify on
            # every event or, on a server with app-token auth off, deliver unauthenticated.
            _not_configured("the stored token cannot be decrypted with any accepted key")
            return
        if not token:
            _not_configured("no app token is set")
            return
        body = {
            "title": event.headline(),
            "message": _render_body(event),
            "priority": settings.notify_gotify_priority,
            "extras": {"llm_router_event": event.event_name, **event.payload()},
        }
        async with httpx.AsyncClient(
            timeout=self._timeout_s,
            transport=self._transport,
            headers={"X-Gotify-Key": token},
        ) as client:
            response = await client.post(f"{url}/message", json=body)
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


# How often the same "nothing to send" reason may speak up (#325). The bus is rate-limited, but a
# provider with no credential is asked on every event, and a skip is a condition to state once, not a
# line per delivery that did not happen.
CONFIG_SKIP_LOG_COOLDOWN_S = 60.0
_config_skip_at: dict[str, float] = {}


def _not_configured(reason: str) -> None:
    """One `gotify_not_configured` line per reason per cooldown window (#325 item 4)."""
    now = time.monotonic()
    last = _config_skip_at.get(reason)
    if last is not None and now - last < CONFIG_SKIP_LOG_COOLDOWN_S:
        return
    _config_skip_at[reason] = now
    get_logger("notify").info("gotify_not_configured", reason=reason)


def reset_gotify_skip_log() -> None:
    """Forget which skip reasons have already been reported (tests, and after a fix on the page)."""
    global _url_strip_warned_at
    _config_skip_at.clear()
    _url_strip_warned_at = 0.0


# #325: the credential-in-the-URL shape is refused at the write, but an environment value never
# passes through one. An operator who configured `?token=…` the pre-#274 way keeps the app token in
# the request line, and httpx logs every request line at INFO — so the send drops the query and any
# userinfo rather than dialling a URL that carries a secret through the log.
_url_strip_warned_at = 0.0


def _strip_credential_query(url: str) -> str:
    """The target URL without a query string or userinfo, which is all `/message` needs (#325)."""
    global _url_strip_warned_at
    parts = urlsplit(url)
    if not parts.query and not parts.username and not parts.password:
        return url
    now = time.monotonic()
    if now - _url_strip_warned_at >= CONFIG_SKIP_LOG_COOLDOWN_S:
        _url_strip_warned_at = now
        get_logger("notify").warning(
            "gotify_url_credential_stripped", host=parts.hostname,
            note="The Gotify URL carried a query string or userinfo, which is where #274 found the "
                 "app token reaching the request-line log. It is not sent; put the token in its own "
                 "field and the URL without a query.",
        )
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def maybe_register_gotify(manager: NotificationManager) -> bool:
    """Put the Gotify provider on the bus (#111 as amended by #325); it is always registered.

    It used to register only when both env credentials were present, which made "configure Gotify
    from the Settings page" impossible: the provider was never on the bus, so a value saved later
    did nothing until a restart. Registration is now unconditional and the *send* decides, per event,
    whether there is a URL and a token to use — so the boot-time check's purpose (a half-configured
    provider delivers nothing rather than failing every delivery) still holds, and the return value
    means "the provider is on the bus" rather than "the credentials were present".

    Whether Gotify is *used* remains runtime-toggleable: listing 'gotify' in
    notify_disabled_providers silences it like any other provider.
    """
    manager.register(GotifyProvider())
    return True
