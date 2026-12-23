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
from typing import TYPE_CHECKING, NamedTuple, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..config import get_settings
from ..engine_keys import CredentialUnreadable
from ..logging_config import get_logger, redact_url
from ..settings_runtime import read_credential
from .events import NotifyEvent
from .transport import delivery_transport

if TYPE_CHECKING:
    from ..config import Settings  # annotation only: `get_settings` is the runtime import above
    from .manager import NotificationManager  # typing-only: manager imports this module


class NotificationProvider(Protocol):
    """What the bus expects from a delivery target.

    ``probe`` is **optional** and is not part of what the bus calls: only the Settings page's
    *Send a test* button (#390) asks it, through ``getattr``. A provider that would refuse to send
    and simply log the reason — which is how ``send`` has always behaved, because a bus that raised
    per event would be worse than one that skipped — cannot be asked *afterwards* whether it sent.
    Reporting "sent" for a channel that never dialled is the exact lie #390 is about, so a provider
    with skip conditions declares them here and the button reports the skip instead of a success.

    It may answer a plain string (the reason), ``None`` (it would try), or a
    :class:`~.manager.ProbeNotApplicable` (#683) when the button's question does not apply to it at
    all — a provider with no deployment-wide channel, whose presence on the bus should not make a
    working deployment flash as broken.
    """

    @property
    def name(self) -> str: ...

    async def send(self, event: NotifyEvent) -> None: ...


class LogProvider:
    """Built-in provider: events land in the router's structured log (#110)."""

    name = "log"

    def probe(self) -> str | None:
        # Nothing to check: this provider has no configuration, so it cannot be mis-pointed.
        return None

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


class GotifySetup(NamedTuple):
    """What a Gotify send would dial, or the named reason it would not try (#390).

    `send` has always known its three reasons for skipping — no URL, no app token, a token it cannot
    decrypt — and has answered them by logging one line and returning without raising. That is the
    right shape for a bus that must not raise per event, and the wrong shape for a page that has to
    tell an operator what just happened. The Settings page's *Send a test* button (#390) asks this one
    function the same question the provider asks itself, because two places holding those three reasons
    is how a button ends up reporting a healthy channel for a URL that would never be dialled.
    """

    url: str  # the base `/message` is appended to; empty when nothing is configured
    token: str | None
    skip: str | None  # why no request would be sent; None means it would be tried


def gotify_setup(settings: Settings) -> GotifySetup:
    """Read the Gotify target exactly the way the provider reads it: per call, never cached (#325)."""
    url = str(settings.notify_gotify_url or "").rstrip("/")
    if not url:
        return GotifySetup("", None, "no URL is set")
    url = _strip_credential_query(url)
    try:
        token = read_credential("notify_gotify_token", settings.notify_gotify_token)
    except CredentialUnreadable:
        # `decrypt_credential` already wrote the named line with #247's remedy. Skipping is the only
        # honest answer: sending without a credential would either be refused on every event or, on a
        # server with app-token auth off, deliver unauthenticated.
        return GotifySetup(url, None, "the stored token cannot be decrypted with any accepted key")
    if not token:
        return GotifySetup(url, None, "no app token is set")
    return GotifySetup(url, token, None)


def gotify_url_problems(url: str) -> tuple[str, ...]:
    """Why a **saved** Gotify URL would not reach Gotify, in sentences the operator can act on (#390).

    The measurement that opened the ticket. Gotify's own application screen displays the address of the
    **web page** for the application — `https://host/#/applications` — and pasting that saves cleanly,
    because the write's validation (#325) checks the shape that would leak the app token, not the shape
    that would arrive. A fragment is not a path: appending `/message` leaves the request at the web
    root with a fragment of `/applications/message`, so every notification dies as `Gotify answered
    404 Not Found for https://host/`. And 404 is the lucky ending — a host whose root answers 2xx makes
    the send look like success while delivering nothing, since the provider only treats `>= 400` as a
    failure.

    Nothing here rewrites what was typed. A channel aimed at the wrong place is the operator's fact to
    fix, and silently editing a saved URL is how a router ends up dialling somewhere nobody wrote down.
    The problems are reported on save and again in the outcome of a test send, so the fix can be
    confirmed instead of assumed.
    """
    parts = urlsplit(str(url or "").strip())
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    base = urlunsplit((parts.scheme, host, parts.path, "", ""))
    problems: list[str] = []
    if parts.fragment:
        problems.append(
            "The saved Gotify URL ends in the fragment "
            f"`#{parts.fragment}`, which is the address of Gotify's own web page, not of its API. "
            f"Appending `/message` to it still puts the request at `{base or '/'}`, so nothing is "
            f"delivered — save `{base or '/'}` instead."
        )
    if parts.query:
        # Only an environment value can still carry this: a saved one is refused at the write (#325).
        problems.append(
            "The saved Gotify URL carries a query string, which the provider strips before sending. "
            "The app token belongs in its own field, and the target is the address without the "
            f"query: `{base or host}` (#325)."
        )
    if parts.scheme not in ("http", "https"):
        problems.append(
            "The saved Gotify URL has no http or https scheme "
            f"(it reads as `{parts.scheme or 'nothing'}`), so there is nothing to dial."
        )
    if not parts.hostname:
        problems.append("The saved Gotify URL names no host.")
    return tuple(problems)


async def send_gotify_message(
    url: str,
    token: str,
    event: NotifyEvent,
    *,
    priority: int,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 5.0,
    allow_private: bool = True,
) -> None:
    """POST one event to ``{url}/message``, authenticated with the app token in the header (#274).

    Extracted from :class:`GotifyProvider` for #683, because an account's own Gotify channel now sends
    the same request and two copies of a request shape is how one of them ends up reporting success for
    a body the other would have had refused. `GotifyProvider.send` calls this with the settings it read
    per event; `notify/channels.py` calls it with the target and token decrypted from one row.

    The failure message is built from the code and the redacted URL rather than from
    `raise_for_status()`, whose text ends with the full request URL — the bus logs that text verbatim,
    and a URL that reaches a log pipeline is a URL somebody else can read (#274).

    ``allow_private`` is the address rule for a dial this function has to build itself (#1011): the
    deployment-wide Gotify keeps #955's exemption, so it defaults to True, while an account's channel
    arrives with its own transport already carrying `allow_private_engine_urls` and never builds one
    here.
    """
    if transport is None:
        # #1011: what the socket actually connected to is the address the rule governs, so production
        # delivery dials through the guarded transport instead of httpx's default one.
        transport = delivery_transport(allow_private=allow_private, surface="gotify")
    body = {
        "title": event.headline(),
        "message": _render_body(event),
        "priority": priority,
        # The first key names the event so a recipient can filter Gotify-side. It carried the old
        # product name until #580, and #586 ruled it a straight rename with no compatibility window:
        # the maintainer is currently the only subscriber, and filters on nothing, so a second key
        # spelling both names would have been a permanent wart for no benefit. A deployment that
        # writes its own filter should know the key is now `buncha_ai_event`.
        "extras": {"buncha_ai_event": event.event_name, **event.payload()},
    }
    async with (
        httpx.AsyncClient(
            timeout=timeout_s,
            transport=transport,
            headers={"X-Gotify-Key": token},
        ) as client,
        # Streamed, and never read (#1003) — the same change as the Discord delivery in
        # `notify/channels.py`, and for the same reason: `client.post` buffers the target's entire body
        # before the status line is available, and the only things this path uses are `status_code`,
        # `reason_phrase` and the request URL. A Gotify server answering a notification with a large
        # body therefore held that body in the router's RAM for no purpose, on a path that runs for
        # every alert somebody is subscribed to.
        client.stream("POST", f"{url}/message", json=body) as response,
    ):
        if response.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"Gotify answered {response.status_code}"
                f"{f' {response.reason_phrase}' if response.reason_phrase else ''}"
                f" for {redact_url(str(response.request.url))}",
                request=response.request,
                response=response,
            )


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

    def probe(self) -> str | None:
        """Why a send right now would not leave this process, or None when it would be tried (#390).

        Reads the same settings `send` reads, so the button and the bus cannot disagree about
        whether a channel is configured — which is the whole point: two places holding those three
        skip reasons is how a panel ends up reporting a healthy channel for a URL that was never
        dialled.
        """
        return gotify_setup(get_settings()).skip

    async def send(self, event: NotifyEvent) -> None:
        settings = get_settings()
        setup = gotify_setup(settings)
        if setup.skip is not None:
            _not_configured(setup.skip)
            return
        await send_gotify_message(
            setup.url,
            setup.token or "",
            event,
            priority=settings.notify_gotify_priority,
            transport=self._transport,
            timeout_s=self._timeout_s,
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
