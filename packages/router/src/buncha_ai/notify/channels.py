"""Per-account notification channels (#683, ruled 2026-12-20 in comment 27451).

The router-wide channel (#110/#111/#144) answers to the operator who owns the deployment. This module
adds the other half: **a channel an account adds for itself** — a Discord webhook, a Gotify server —
so a person's own servers going offline reach their own phone rather than only somebody else's alert
feed.

The ruling settled the three questions that made this a design rather than a table, and all three are
implemented here rather than left to the reader:

1. **Q1 — a user's channel carries only events about that user's own things.** Their servers, their
   keys, their account. It does not fire on fleet-wide traffic: a webhook a person pasted in a moment
   of enthusiasm is not the place for another account's problems, and reaching one would cross a
   visibility boundary the rest of the router draws deliberately. Which events may reach an account is
   written down once, in :data:`_OWNERS_BY_EVENT`, and a test enumerates it so a later addition is a
   deliberate act rather than an accident of a payload carrying a ``server_id``.
2. **Q2 — the router-wide channel is unchanged.** It still receives what it received before, including
   every event that also reaches an account. Accounts gain a recipient; nobody loses one.
3. **Q3 — an administrator may neither widen nor narrow another account's channels.** This is the
   recorded **override of #141**: the owner-or-admin rule that governs every other object in the router
   does **not** apply to notification preferences, because the maintainer's reason was *"I see no
   reason an admin should change a user's notification preferences."* In code that means the ownership
   check here answers **404 and never 403 for an administrator too** — an admin who guesses a channel
   id reads the same answer as a stranger, and no admin surface lists another account's channels.

**The two secret columns, and why either one might be the credential.** A Discord webhook URL *is* the
credential: anyone who can read the URL can post to it. A Gotify target is an ordinary base URL and the
app token is the credential. So `NotifyChannel.target_enc` and `.token_enc` are both ciphertext, and
which one holds the secret depends on the row's provider. Both use #247's envelope
(`encrypt_credential`), the same home #325 approved for `notify_gotify_token`, and neither is ever
returned by a read: every outward surface shows a masked target and a boolean for the token.

**The URL policy, said plainly because authorship changed it.** #1011 (ruled 2026-12-23) governs
account channel targets by `allow_private_engine_urls`, the same switch as engines: with it on (the
default) a LAN or loopback Gotify keeps working; with it off neither engines nor webhooks may resolve
to a private or loopback address. The always-blocked tier (#260/#262: link-local, cloud metadata,
reserved bands) is refused whatever the switch says. Every account target is checked at save time
(resolution included, so a typo'd host is refused while the person is on the form), and the delivery
path resolves it again and checks the answer before opening the connection (#1011's DNS-rebinding
half): a moved or failing lookup is recorded and refused rather than silently delivered or dropped.
The operator's own `notify_gotify_url` remains #955's separate matter.

**The sentinel rows (#1230, ruled 2026-12-29 in comment 39436).** A `NotifyChannel` row with
`user_id IS NULL` is the deployment's own channel: administrator-managed from the Settings page,
reached by **every** event the way the router-wide settings channel is, and an extra recipient
beside it rather than a replacement (#683 Q2 — the settings' Gotify keeps firing exactly as today).
#683's owner-only rule holds structurally on these rows rather than by convention: every
account-facing query filters `WHERE user_id = ?`, and SQL never matches NULL against `= ?`, so a
sentinel cannot appear in anyone's list and the owner-only API's `row.user_id != user_id` check
answers 404 for a sentinel exactly as it does for another account's row.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
from sqlmodel import select

from ..config import get_settings
from ..db import get_session_factory
from ..engine_keys import CredentialUnreadable, decrypt_credential, encrypt_credential
from ..logging_config import get_logger
from ..models import NotifyChannel, Server, User
from ..proxy.ssrf import notification_delivery_verdict, notification_target_verdict
from ..settings_runtime import validate_notify_url
from .events import NotifyEvent
from .manager import ProbeNotApplicable
from .providers import send_gotify_message
from .transport import delivery_transport

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from .manager import NotificationManager

# The providers an account may choose. Two, because those are the two the router can already speak;
# `providers.py`'s docstring has always said Discord follows the same pattern, and here it does.
PROVIDERS = ("gotify", "discord")

# The label's ceiling: long enough for "work phone Gotify", short enough that the profile card never
# needs an ellipsis algorithm of its own.
LABEL_MAX_CHARS = 80

# The ceiling on how many channels one account may add. Not a ruling — nothing in 27451 speaks of a
# limit — but the bus counts *events* against `notify_rate_limit_per_min`, not rows, so without a
# ceiling one account could make each event about itself cost an unbounded number of outbound posts on
# the bus loop. Ten is far past the two or three a person actually uses (phone, watch, a team channel)
# and short enough that the duplicate check below is never a table scan.
MAX_CHANNELS_PER_USER = 10

# #1230: the same ceiling for the deployment's own sentinel rows (`user_id IS NULL`), for the same
# reason pointed at a different kind of row — every event reaches every deployment channel, so an
# unbounded list would make one fleet-wide event cost an unbounded number of outbound posts.
MAX_DEPLOYMENT_CHANNELS = 10

# #683 Q1: the events that may reach an account's own channels, and how the account is found in the
# payload. Anything absent here reaches **only** the router-wide channel.
#
# Kept as an explicit table rather than inferred, because inference would be wrong in both directions:
# `login_storm` and `user_registration_pending` carry a username but are security and admin events, and
# `account_deleted` deliberately carries no username at all (#294) and is addressed to the people who
# lost a grant, not to the erased account.
_OWNERS_BY_EVENT: dict[str, str] = {
    "server_status_changed": "server",
    "server_edited_by_admin": "server",
    "engine_guard_stopped": "server",
    "engine_guard_released": "server",
    "engine_address_blocked": "server",
    "credentials_invalidated_by_admin": "username",
    "account_disabled": "username",
    "account_enabled": "username",
}

# Discord's content limit. A payload over it is refused by the API with a 400 that names nothing the
# reader can act on, so the truncation is ours and is marked.
_DISCORD_CONTENT_MAX = 2000


# --------------------------------------------------------------------------- who may hear this event
async def owner_ids(event: NotifyEvent) -> tuple[int, ...]:
    """The accounts this event is *about*, empty when it is about nobody in particular.

    One lookup per event, on the bus loop and never on the request path. An empty answer is the common
    case and is not a failure: it means the event is fleet-wide or admin-side and the router-wide
    channel is its only recipient.

    A ``server`` event resolves to that server's owner only. Sharing is deliberately not followed —
    #683 Q1 says "their own", and a viewer who can see a machine on a page has not thereby asked to be
    paged about it.
    """
    kind = _OWNERS_BY_EVENT.get(event.event_name)
    if kind is None:
        return ()
    payload = event.payload()
    factory = get_session_factory()
    async with factory() as session:
        if kind == "server":
            server_id = payload.get("server_id")
            if not isinstance(server_id, int):
                return ()
            server = await session.get(Server, server_id)
            return () if server is None else (server.owner_id,)
        username = payload.get("username")
        if not isinstance(username, str) or not username:
            return ()
        found = await session.exec(select(User.id).where(User.username == username))
        return tuple(found.all())


# --------------------------------------------------------------------------- the target itself
def validate_channel_target(raw: str, *, allow_private: bool | None = None) -> str:
    """A target URL an account just typed, validated as much as it can be without dialling it.

    Two halves, both borrowed rather than invented: `validate_notify_url` for the leak shape #274
    removed (scheme, host, no query, no userinfo, length), and the always-blocked address tier that no
    policy permits — see the module docstring for why an account-authored URL gets that half and keeps
    the private one. Blank is refused here rather than treated as "not configured": a channel row
    always needs a target, unlike the router-wide setting that must be writable back to empty.
    """
    url = validate_notify_url(raw)
    if not url:
        raise ValueError("a notification target URL is required")
    if allow_private is None:
        allow_private = get_settings().allow_private_engine_urls
    problem = notification_target_verdict(url, allow_private=allow_private)
    if problem is not None:
        raise ValueError(problem)
    return url


def decrypt_channel_target(row: NotifyChannel) -> str:
    """The stored target in plaintext, for the one send or comparison that needs it.

    Raised as `CredentialUnreadable` rather than swallowed, so each caller decides what an unreadable
    row means to *it*: delivery skips with a named log line, the duplicate check ignores the row, and
    the outward shape reports `readable: false`. That is the #247 shape — the remedy ("re-enter the
    value") belongs to whoever can offer it, not to the reader.
    """
    return decrypt_credential(row.target_enc, subject=f"notification channel {row.id}")


def masked_target(url: str) -> str:
    """What a read may show: scheme, host and port — never the path, never a query (#274).

    A Discord webhook's secret is its path, so the path is masked for every provider rather than only
    for the one that needs it; a Gotify base URL rarely has a path worth seeing, and a reader who needs
    to know which host they configured is served by what is left here.
    """
    parts = httpx.URL(url)
    host = parts.host or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    tail = "/…" if (parts.path or "").strip("/") else "…"
    return f"{parts.scheme}://{host}{tail}" if parts.scheme else f"{host}{tail}"


class NotificationDeliveryRefused(ValueError):
    """A stored channel target failed the delivery-time address check (#1011)."""

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


class ChannelRefusal(ValueError):
    """A channel an account asked for that cannot be stored, with the HTTP status that says why.

    One exception for both doors (#683): the REST route turns it into `422`/`409` and the profile form
    into a flash line, and neither has to re-implement the rules. `status` is carried rather than
    guessed by the caller, because "what you typed is not a URL" and "you already have this channel" are
    different answers to a machine caller, even though they flash identically to a person.
    """

    def __init__(self, message: str, *, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


async def prepare_channel(
    db: AsyncSession,
    *,
    user_id: int | None,
    provider: str,
    label: str,
    target: str,
    token: str = "",
) -> NotifyChannel:
    """A validated, encrypted `NotifyChannel` row, not yet added to the session.

    Both doors call this so the rules cannot drift between them: a page that accepted a target the API
    would refuse is a page that lets an account configure a channel that reaches nobody, and #390's
    lesson is that a silent acceptance is worse than a loud refusal.

    `user_id=None` builds a deployment-wide channel (#1230, the sentinel row): the same rules, the
    same encryption, the deployment's own ceiling and duplicate list instead of the account's. The
    refusal wording says which list was checked, so an operator told "already one of the deployment's
    channels" is not sent looking at their profile page.

    Refusals, all as :class:`ChannelRefusal`:

    * the target is not a usable URL, does not resolve, or resolves into the always-blocked set;
    * the provider is not one this router can speak;
    * the account (or, for `user_id=None`, the deployment) already holds its ceiling of rows;
    * the same provider and target are already stored.

    The duplicate check compares decrypted targets, so it reads this account's own rows only (or the
    deployment's sentinel rows), and is bounded by the cap above — never a table scan.
    """
    if provider not in PROVIDERS:
        raise ChannelRefusal(
            f"{provider!r} is not a provider this router can deliver to ({' or '.join(PROVIDERS)})",
        )
    clean_label = (label or "").strip()
    if not clean_label:
        raise ChannelRefusal("the channel needs a name (\"My phone\")")
    if len(clean_label) > LABEL_MAX_CHARS:
        raise ChannelRefusal(f"the name must be at most {LABEL_MAX_CHARS} characters")
    secret = (token or "").strip()
    if provider == "gotify" and not secret:
        raise ChannelRefusal("a Gotify channel needs its app token; Gotify answers 401 without one")
    if provider == "discord" and secret:
        raise ChannelRefusal("a Discord webhook needs no token — the webhook URL is itself the credential")
    try:
        url = validate_channel_target(target)
    except ValueError as exc:
        raise ChannelRefusal(str(exc)) from exc

    deployment = user_id is None
    rows = await rows_for(db, user_id)
    cap = MAX_DEPLOYMENT_CHANNELS if deployment else MAX_CHANNELS_PER_USER
    if len(rows) >= cap:
        who = "the deployment" if deployment else "an account"
        raise ChannelRefusal(
            f"{who} may have at most {cap} channels — remove one you no longer use",
            status=409,
        )
    for row in rows:
        if row.provider != provider:
            continue
        try:
            stored = decrypt_channel_target(row)
        except Exception:  # an unreadable row duplicates nothing, and must not block a save
            continue
        if stored.rstrip("/") == url.rstrip("/"):
            where = "the deployment's channels" if deployment else "your channels"
            raise ChannelRefusal(f"that {provider} target is already one of {where}", status=409)

    return NotifyChannel(
        user_id=user_id,
        provider=provider,
        label=clean_label,
        target_enc=encrypt_credential(url),
        token_enc=encrypt_credential(secret) if secret else None,
    )


async def rows_for(db: AsyncSession, user_id: int | None) -> list[NotifyChannel]:
    """These rows' channels, oldest first — the order they were added is the order to read them.

    `user_id=None` is the deployment's own sentinel (#1230): `WHERE user_id IS NULL`, which is also
    why no account-facing caller can ever see a sentinel row — SQL never matches NULL against `= ?`.
    """
    stmt = select(NotifyChannel).order_by(NotifyChannel.created_at, NotifyChannel.id)
    stmt = stmt.where(
        NotifyChannel.user_id.is_(None) if user_id is None else NotifyChannel.user_id == user_id
    )
    found = await db.exec(stmt)
    return list(found.all())


def channel_out(row: NotifyChannel) -> dict[str, object]:
    """The outward shape of one channel. No ciphertext, no plaintext target, no token (#325's rule)."""
    target = ""
    try:
        target = decrypt_channel_target(row)
    except CredentialUnreadable:
        # The remedy line was already written by `decrypt_credential` (#247). What the reader still
        # needs is that the row exists and cannot currently reach anybody.
        return {
            "id": row.id,
            "provider": row.provider,
            "label": row.label,
            "target_masked": "",
            "has_token": row.token_enc is not None,
            "readable": False,
            "created_at": row.created_at,
        }
    return {
        "id": row.id,
        "provider": row.provider,
        "label": row.label,
        "target_masked": masked_target(target),
        "has_token": row.token_enc is not None,
        "readable": True,
        "created_at": row.created_at,
    }


# --------------------------------------------------------------------------- delivery
def discord_body(event: NotifyEvent) -> dict[str, object]:
    """One POST body for Discord: `content` is the whole message, and mentions are off.

    A webhook has no title and no extras, so the headline carries the summary and the payload follows
    as the ``key=value`` line the Gotify provider already renders. `allowed_mentions.parse: []` is not
    decoration: a model id, a server name or an address inside the payload could otherwise read as
    ``@everyone`` or ``@here`` and ping every member of the recipient's server, which is a side effect
    of *someone else's* traffic on a channel the owner only wants for themselves.
    """
    text = f"{event.headline()}\n{payload_line(event)}"
    if len(text) > _DISCORD_CONTENT_MAX:
        text = text[: _DISCORD_CONTENT_MAX - 1] + "…"
    return {"content": text, "allowed_mentions": {"parse": []}}


def payload_line(event: NotifyEvent) -> str:
    payload = event.payload()
    return " | ".join(f"{key}={value}" for key, value in payload.items())


async def deliver(
    row: NotifyChannel,
    event: NotifyEvent,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 5.0,
) -> bool:
    """Send one event to one channel. True when the provider was dialled, False when it was not.

    The two answers are not the same and the caller has to be able to tell them apart, which is the
    #390 rule at the one place in this module that could otherwise lie: a row whose secret this router
    can no longer read is a row that reaches nobody, so it returns False and logs the remedy, and a test
    button that read a return of "no exception" as "sent" would report a delivery that never happened.

    Raises on transport and HTTP failures, the way the bus expects — the exception text is what the
    caller records, so the message is built from the parts safe to log (code and redacted URL).

    The target is decrypted here, inside the one send that uses it, exactly the way
    `GotifyProvider.send` handles the router-wide token (#325).

    `transport` is the same test seam `GotifyProvider` carries (#111): outbound delivery is the one
    thing here that cannot be exercised against a real Discord or Gotify, and a provider without the
    seam ends up tested by reading its source, which is how a provider ships that reports success for a
    body the real endpoint refuses.
    """
    log = get_logger("notify")
    try:
        target = decrypt_channel_target(row)
    except CredentialUnreadable:
        log.warning(
            "notify_channel_unreadable", channel_id=row.id, provider=row.provider,
            note="The stored target cannot be decrypted with any accepted key; remove the channel "
                 "and add it again (#247's remedy).",
        )
        return False
    settings = get_settings()
    refusal = notification_delivery_verdict(
        target, allow_private=settings.allow_private_engine_urls
    )
    if refusal is not None:
        kind, message = refusal
        log.warning(
            "notify_channel_refused", channel_id=row.id, provider=row.provider,
            reason=kind, error=message,
        )
        raise NotificationDeliveryRefused(kind, message)
    if transport is None:
        # Production delivery dials through the guarded transport (#1011): the address rule is enforced
        # on the socket that opens, not on a lookup httpx will make again after this line. A test passes
        # its own transport and is unaffected.
        transport = delivery_transport(
            allow_private=settings.allow_private_engine_urls, surface=row.provider,
        )
    if row.provider == "gotify":
        token = ""
        if row.token_enc:
            try:
                token = decrypt_credential(
                    row.token_enc, subject=f"notification channel {row.id}'s app token"
                )
            except CredentialUnreadable:
                log.warning(
                    "notify_channel_unreadable", channel_id=row.id, provider="gotify",
                    note="The stored app token cannot be decrypted; re-add the channel.",
                )
                return False
        await send_gotify_message(
            target.rstrip("/"),
            token,
            event,
            priority=settings.notify_gotify_priority,
            transport=transport,
            timeout_s=timeout_s,
        )
        return True
    if row.provider == "discord":
        async with (
            httpx.AsyncClient(timeout=timeout_s, transport=transport) as client,
            # Streamed, and never read (#1003). `client.post` is httpx's buffered call: it puts the
            # target's whole body in RAM before the caller sees a status line. Nothing here looks at
            # that body — only `status_code`, `reason_phrase` and the request URL — so a webhook that
            # answers a notification with 32 MB cost this process 32 MB it never touched, and one that
            # answers forever cost it a delivery that never reported. Asking for the head and hanging up
            # is the whole requirement. #949's `read_bounded` is the right ceiling where a body *is*
            # read; here the honest bound is zero.
            client.stream("POST", target, json=discord_body(event)) as response,
        ):
            if response.status_code >= 400:
                # The request URL here *is* the credential — its path is the webhook token — so the
                # message names the code and `masked_target`'s answer (scheme, host, path replaced),
                # not `redact_url`'s, which keeps the path. That is #274's rule with its one blind
                # spot closed: redaction built for a query string and userinfo does not cover a
                # secret in the path.
                raise httpx.HTTPStatusError(
                    f"Discord answered {response.status_code}"
                    f"{f' {response.reason_phrase}' if response.reason_phrase else ''}"
                    f" for {masked_target(str(response.request.url))}",
                    request=response.request,
                    response=response,
                )
        return True
    raise ValueError(f"no delivery path for provider '{row.provider}'")


async def channels_for(user_ids: tuple[int, ...]) -> list[NotifyChannel]:
    factory = get_session_factory()
    async with factory() as session:
        rows = await session.exec(
            select(NotifyChannel).where(NotifyChannel.user_id.in_(user_ids))
        )
        return list(rows.all())


async def deployment_channels() -> list[NotifyChannel]:
    """The deployment's own channels — the sentinel rows (#1230), oldest first.

    `WHERE user_id IS NULL`, the same clause every account-facing query deliberately cannot match:
    a sentinel row is not anybody's channel, so it appears in nobody's list and here only.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = await session.exec(
            select(NotifyChannel)
            .where(NotifyChannel.user_id.is_(None))
            .order_by(NotifyChannel.created_at, NotifyChannel.id)
        )
        return list(rows.all())


async def _fan_out(
    rows: list[NotifyChannel],
    event: NotifyEvent,
    *,
    transport: httpx.AsyncBaseTransport | None,
    source: str,
) -> None:
    """Deliver one event to every row, each failure caught on its own.

    The two bus providers share this so their counting and logging cannot drift: a dead channel must
    not silence the same event's other recipients, which is the reason the router-wide and account
    channels coexist at all. `source` says which provider the counts came from, because one deployment
    can have both kinds of row and the log line is where an operator tells them apart.
    """
    if not rows:
        return
    log = get_logger("notify")
    sent = skipped = failed = 0
    for row in rows:
        try:
            delivered = await deliver(row, event, transport=transport)
        except Exception as exc:  # one dead channel must not silence the others
            failed += 1
            log.warning(
                "notify_channel_error", channel_id=row.id, provider=row.provider,
                notify_event=event.event_name, error=str(exc),
            )
        else:
            if delivered:
                sent += 1
            else:
                skipped += 1
    if sent or skipped or failed:
        log.info(
            "notify_channel_delivery", notify_event=event.event_name, source=source,
            channels=len(rows), sent=sent, skipped=skipped, failed=failed,
        )


class AccountChannelsProvider:
    """The bus's one account-facing provider (#683): fan one event out to the accounts it is about.

    Registered unconditionally at startup, like the Gotify provider, and it decides per event whether
    there is anybody to reach. One provider rather than one per channel, so the bus's per-minute guard
    counts *events* and not rows — a person with three channels does not spend three times the budget,
    and a flapping server cannot spend more than one event's worth of it however many accounts watch it.

    Each channel's failure is caught on its own. `manager.dispatch` already isolates providers from each
    other, and this extends that one level down: a dead webhook must not silence the same event's other
    recipients, which is the same reason the router-wide and account channels coexist at all.
    """

    name = "account_channels"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def probe(self) -> str | ProbeNotApplicable | None:
        """Why this provider does not answer the router-wide *Send a test* button (#390).

        That button probes the deployment's own channel, and there is no account addressed by a probe, so
        a provider that reported "sent" here would be reporting a delivery that never happened — the exact
        lie #390 exists to prevent. Each account gets its own button instead, on its own page, which
        reaches `test_channel` below and dials the row it names.

        `n/a` rather than a skip reason, because a skip reason reads as *something here is misconfigured*.
        This provider is on the bus on every deployment with no deployment-wide target of its own, so a
        reason would flash red on every button press of a perfectly wired install, and the operator would
        look for a broken channel that does not exist.
        """
        return ProbeNotApplicable(
            "no account is addressed by a router-wide test; every account tests its own channels from "
            "its profile page"
        )

    async def send(self, event: NotifyEvent) -> None:
        ids = await owner_ids(event)
        if not ids:
            return
        await _fan_out(
            await channels_for(ids), event, transport=self._transport, source=self.name,
        )


class DeploymentChannelsProvider:
    """The bus's deployment-facing provider (#1230): every event reaches every deployment channel.

    Registered unconditionally beside :class:`AccountChannelsProvider`, and it addresses no account:
    the deployment's own channel contract is "receives everything", and #1230 adds recipients to that
    contract rather than narrowing it — the router-wide settings channel keeps firing exactly as it
    did (#683 Q2), and these sentinel rows are extra destinations beside it. An installation with no
    sentinel rows pays one empty query per event and sends nothing, so a first deployment channel
    needs no restart, which is #325's argument applied one door later.

    One provider rather than one per channel, for the same reason as the account provider: the bus's
    per-minute guard counts *events* and not rows.
    """

    name = "deployment_channels"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def probe(self) -> ProbeNotApplicable:
        """Why this provider does not answer the router-wide *Send a test* button (#390).

        Each deployment channel carries its own button on the Settings page instead, which reaches
        `test_channel` and dials the row it names — the same per-channel affordance accounts have.
        `n/a` rather than a skip reason, for the #390 reason pointed this way: a skip would read as
        *something here is misconfigured* on every deployment that has not added a channel yet, and
        send an operator hunting for a broken channel that does not exist.
        """
        return ProbeNotApplicable(
            "deployment channels carry their own per-channel test buttons on the Settings page"
        )

    async def send(self, event: NotifyEvent) -> None:
        await _fan_out(
            await deployment_channels(), event, transport=self._transport, source=self.name,
        )


async def test_channel(
    row: NotifyChannel,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[str, str]:
    """Probe one channel of one account, for that account's own *Send a test* (#390's rules).

    Returns ``(outcome, detail)`` with outcome ``sent`` / ``skipped`` / ``failed``, read straight out of
    the send rather than inferred from a row existing: the button goes through the same `deliver` a real
    event uses, including the decryption, so a green answer means the recipient's endpoint answered 2xx
    and nothing else.
    """
    if row.provider not in PROVIDERS:
        return "skipped", f"no delivery path for provider '{row.provider}'"
    try:
        delivered = await deliver(row, _TestEvent(), transport=transport)
    except Exception as exc:
        return "failed", str(exc)
    if not delivered:
        return (
            "skipped",
            "the stored target or token cannot be decrypted with any key this router accepts; remove "
            "the channel and add it again",
        )
    return "sent", "the channel answered"


class _TestEvent:
    """The event a channel test sends: shaped like the rest of the catalog, with nothing sensitive."""

    @property
    def event_name(self) -> str:
        return "test_notification"

    def payload(self) -> dict[str, object]:
        return {"note": "This is a test of a notification channel you added yourself."}

    def headline(self) -> str:
        return "Test notification from buncha.ai"


def maybe_register_account_channels(manager: NotificationManager) -> None:
    """Put the account-facing provider on the bus (#683). Always registered, like Gotify (#325)."""
    manager.register(AccountChannelsProvider())


def maybe_register_deployment_channels(manager: NotificationManager) -> None:
    """Put the deployment-facing provider on the bus (#1230). Always registered, like both above."""
    manager.register(DeploymentChannelsProvider())


__all__ = [
    "LABEL_MAX_CHARS",
    "MAX_CHANNELS_PER_USER",
    "MAX_DEPLOYMENT_CHANNELS",
    "PROVIDERS",
    "AccountChannelsProvider",
    "ChannelRefusal",
    "DeploymentChannelsProvider",
    "NotificationDeliveryRefused",
    "channel_out",
    "channels_for",
    "decrypt_channel_target",
    "deliver",
    "deployment_channels",
    "discord_body",
    "masked_target",
    "maybe_register_account_channels",
    "maybe_register_deployment_channels",
    "owner_ids",
    "prepare_channel",
    "rows_for",
    "test_channel",
    "validate_channel_target",
]
