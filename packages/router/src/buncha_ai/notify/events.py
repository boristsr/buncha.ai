"""Router event catalog (#110): the events the notification bus carries.

Catalog — the notification-relevant facts the router core emits, independent of who
delivers them:

- ``server_status_changed``: any health-status transition of a server
  (online↔degraded↔offline). Emitted from every status-mutating site — the health
  loop's degraded rule (§11), discovery's recovery to online, and the tunnel link
  going up/down (§4) — and only when the status actually *changes*, so "a server went
  offline" and "it came back" are one event type carrying the old/new status pair.
- ``traffic_spike``: a surge in proxied request rate, detected by notify/detector.py
  against a trailing baseline.
- ``user_registration_pending``: a public signup parked for admin approval (§10.4).
- ``login_storm``: a run of failed sign-ins against one admin-panel username, past the
  guard's threshold (#244, emitted from ``admin/login_guard.py``). Cooldown per username, so
  a sustained guessing run notifies once instead of on every attempt.
- ``signup_storm``: an address refused past the sign-up throttle's cap (#290, emitted from
  ``admin/login_guard.py``). It carries the address and the refusal count — the submitted username,
  email and code are never included, because a notification is not a place to put account details.
- ``signup_global_storm``: the sign-up budget for the whole deployment ran out (#452, emitted from
  ``admin/login_guard.py``). The run that trips it is expected to be spread over many addresses — that
  is why the deployment-wide budget exists — so this is the only event such a run leaves. It carries the
  over-budget count and the per-minute budget it outran, and no submitted fields either.
- ``server_edited_by_admin``: an administrator changed a server owned by someone else (#243 D),
  naming the actor and what changed. The durable copy of the same fact is the ``serveredit`` row.
- ``credentials_invalidated_by_admin``: an administrator retired another account's admin tokens and
  inference keys by resetting its password with the opt-in box ticked (#288), naming the actor and
  counting what stopped. The durable copy of the same fact is the ``accountedit`` row.
- ``config_posture_changed``: a bulk config import moved a security-posture setting — cookie
  ``Secure`` flags, the SSRF guard's private-target permission, believing ``X-Forwarded-For`` —
  because the call acknowledged the loosening (#279). Names the actor and each key's old and new
  value. Refused keys do not fire it: nothing moved.
- ``account_disabled``: an administrator suspended another account, which stops its whole fleet from
  routing and its client keys from authenticating (#292). Names the actor and counts what stopped —
  keys, servers, and the servers that were shared with other accounts, because those are somebody
  else's routes too. One event per account, not one per grantee. The durable copy of the same fact
  is the ``accountedit`` row.
- ``account_enabled``: an administrator lifted that suspension (#292), so the fleet and the keys work
  again without anyone re-enabling anything. The fix has to be as visible as the stop, or the owner
  reads a quiet recovery as a coincidence.
- ``engine_guard_stopped``: turning ``allow_private_engine_urls`` off took one stored direct-mode
  server out of rotation because its engine URL aims at a private or loopback address (#277). One
  event per server, naming the actor and the address reason: the machine going dark is news to its
  owner as well as to whoever moved the switch, and the settings response reaches only one of them.
- ``engine_guard_released``: putting that switch back on put one of those servers back (#277). Only
  the servers the guard had stopped travel on this event, never one a person had switched off.
- ``engine_address_blocked``: the health cycle resolved a stored direct-mode server's engine host to
  an address this router has never permitted — the always-blocked metadata set, or the private tier
  while the switch is off — and took the server out of rotation (#289). Nothing about the stored URL or
  the settings row changed; the DNS answer did. There is deliberately no release event beside it: the
  guard does not re-enable (#194), and the switch going back on must not sweep a moved address into
  rotation either, so the stop is the whole announcement and the payload carries the fix.
- ``test_notification``: an operator pressing *Send a test* on the Notifications card (#390), asking
  whether the channel they just configured actually delivers. It is the only catalog entry the router
  was not prompted by an event to send, and it never travels on the bus — the button calls each
  provider directly so a full queue or the storm guard cannot swallow the answer.

None of the three engine-guard events above has a mute setting, like ``account_deleted`` and the
account events: they
announce a protection being put on or taken off a live fleet, which is not something an operator can
silence per event type.

Provider-facing contract: every event satisfies the ``NotifyEvent`` protocol
(``event_name``, ``payload()``, ``headline()``). Providers code against the protocol,
so catalog entries can grow without touching any provider — and any object that
satisfies it (a test double, a custom integration) can travel on the bus unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ..models import edit_source_label


@runtime_checkable
class NotifyEvent(Protocol):
    """Structural contract every catalog event satisfies."""

    @property
    def event_name(self) -> str: ...

    def payload(self) -> dict[str, object]: ...

    def headline(self) -> str: ...


@dataclass(frozen=True)
class ServerStatusChanged:
    server_id: int
    server_name: str
    old_status: str
    new_status: str

    @property
    def event_name(self) -> str:
        return "server_status_changed"

    def payload(self) -> dict[str, object]:
        return {
            "server_id": self.server_id,
            "server_name": self.server_name,
            "old_status": self.old_status,
            "new_status": self.new_status,
        }

    def headline(self) -> str:
        return f"Server '{self.server_name}' {self.old_status} → {self.new_status}"


@dataclass(frozen=True)
class TrafficSpike:
    window_s: int
    requests: int
    baseline_rpm: float
    factor: float

    @property
    def event_name(self) -> str:
        return "traffic_spike"

    def payload(self) -> dict[str, object]:
        return {
            "window_s": self.window_s,
            "requests": self.requests,
            "baseline_rpm": self.baseline_rpm,
            "factor": self.factor,
        }

    def headline(self) -> str:
        return (
            f"Traffic spike: {self.requests} requests in {self.window_s}s "
            f"(vs baseline {self.baseline_rpm}/min, factor {self.factor}×)"
        )


@dataclass(frozen=True)
class UserRegistrationPending:
    username: str

    @property
    def event_name(self) -> str:
        return "user_registration_pending"

    def payload(self) -> dict[str, object]:
        return {"username": self.username}

    def headline(self) -> str:
        return f"New signup awaiting approval: '{self.username}'"


@dataclass(frozen=True)
class LoginStorm:
    """Failed sign-ins past the guard's threshold for one username (#244).

    Carries the username and the count only — never the password, the source address, or
    whether the username exists. A notification is a fact for an operator, not another way to
    learn which accounts are real.
    """

    username: str
    failures: int
    window_s: int

    @property
    def event_name(self) -> str:
        return "login_storm"

    def payload(self) -> dict[str, object]:
        return {"username": self.username, "failures": self.failures, "window_s": self.window_s}

    def headline(self) -> str:
        return f"Failed sign-ins for '{self.username}': {self.failures} in {self.window_s}s"


@dataclass(frozen=True)
class ServerEditedByAdmin:
    """An administrator changed a server somebody else owns (#243, answer D).

    #194 lets an admin take a server off the cluster and #243 lets them *reduce* one, so a machine
    can change hands' settings without its owner doing anything. The owner is the audience for this
    event: it names the server, who changed it, and what changed, in the same plain wording as the
    audit row (`serveredit`) it accompanies. It carries no engine URL credential, no tunnel token,
    and no source address — a notification tells the owner what happened, not how to re-do it.
    """

    server_id: int
    server_name: str
    actor_name: str
    changes: list[str]
    # Which surface the write came in through (#285). Optional so an event constructed before this
    # field existed still renders; the headline only says it when the row says it.
    source: str | None = None

    @property
    def event_name(self) -> str:
        return "server_edited_by_admin"

    def payload(self) -> dict[str, object]:
        return {
            "server_id": self.server_id,
            "server_name": self.server_name,
            "actor_name": self.actor_name,
            "source": self.source,
            "changes": list(self.changes),
        }

    def headline(self) -> str:
        # #285: the surface is part of what the owner needs to read — "changed over the API" and
        # "changed from the admin panel" are different stories about who else can do it again.
        via = f" {edit_source_label(self.source)}" if self.source else ""
        return (
            f"'{self.server_name}' changed by admin '{self.actor_name}'{via}: "
            f"{'; '.join(self.changes)}"
        )


@dataclass(frozen=True)
class CredentialsInvalidatedByAdmin:
    """An administrator retired somebody else's bearer credentials (#288).

    Resetting another account's password with "require all clients to login again" ticked stops
    every admin API token and inference key that account had issued — scripts and inference clients
    start answering 401, and only the owner can re-mint them. The owner is the audience, so the
    event names who acted and counts what stopped, in the same plain wording as the `accountedit`
    row it accompanies. It carries no key prefix, no hash, and no invented reason: a notification
    tells the owner what happened, not which credential to recreate first.
    """

    username: str
    actor_name: str
    tokens: int
    keys: int

    @property
    def event_name(self) -> str:
        return "credentials_invalidated_by_admin"

    def payload(self) -> dict[str, object]:
        return {
            "username": self.username,
            "actor_name": self.actor_name,
            "tokens": self.tokens,
            "keys": self.keys,
        }

    def headline(self) -> str:
        return (
            f"'{self.username}': {self.tokens} admin token(s) and {self.keys} client key(s) "
            f"invalidated by admin '{self.actor_name}'"
        )


@dataclass(frozen=True)
class ConfigPostureChanged:
    """A bulk config import moved a security-posture setting (#279).

    `POST /admin/api/v1/config` applies a document an operator exported from another box, and three
    of its settings rows are posture rather than tuning — whether cookies carry `Secure`, whether a
    direct-mode engine may point at a private address, whether `X-Forwarded-For` is believed. A
    laxing move is refused by default; this event fires only on the path an operator forced with
    ``?acknowledge_posture=true``, because a fleet-wide push that moved posture is exactly the fact
    an account watching for changes should hear about, and the caller's response is the only other
    place it appears.

    It names who ran the import and each key with the value it moved from and to. No document, no
    server fields, no secrets: the event says what stopped being protected, not how to reproduce the
    import that did it.
    """

    actor_name: str
    # key → (value before, value after), in the order the document carried them.
    changes: dict[str, tuple[bool, bool]]

    @property
    def event_name(self) -> str:
        return "config_posture_changed"

    def payload(self) -> dict[str, object]:
        return {
            "actor_name": self.actor_name,
            # Every one of these moves was forced, so the acknowledgement is part of the fact rather
            # than a hint: an event that reads like an accident is worse than one that says so.
            "acknowledged": True,
            "changes": [
                {"key": key, "from": before, "to": after}
                for key, (before, after) in self.changes.items()
            ],
        }

    def headline(self) -> str:
        moved = "; ".join(
            f"{key} {before} → {after}" for key, (before, after) in self.changes.items()
        )
        return f"Security posture changed by admin '{self.actor_name}': {moved}"


@dataclass(frozen=True)
class SignupStorm:
    """One source address refused past the sign-up throttle (#290).

    Sign-up is the router's remaining unauthenticated write path: it can create account rows or
    approval requests with no credential at all, so an address that keeps being refused is either a
    spam run or somebody's legitimate office being squeezed — both worth telling an operator about.
    The event names the address and counts the refusals inside the window, and carries none of the
    submitted fields: no username, no email, no invite code. Cooldown per address, like
    ``login_storm``, so a sustained run notifies once rather than on every attempt.
    """

    address: str
    refusals: int
    window_s: int
    # True when the guard's bound on kept refusals was reached, so `refusals` is a floor rather
    # than a total: refused sign-ups pay no delay, so a flood can outpace the counter.
    saturated: bool = False

    @property
    def event_name(self) -> str:
        return "signup_storm"

    def payload(self) -> dict[str, object]:
        return {
            "address": self.address,
            "refusals": self.refusals,
            "window_s": self.window_s,
            "saturated": self.saturated,
        }

    def headline(self) -> str:
        count = f"{self.refusals}+" if self.saturated else str(self.refusals)
        return f"{count} sign-up attempts refused from '{self.address}' in {self.window_s}s"


@dataclass(frozen=True)
class SignupGlobalStorm:
    """The sign-up budget for the whole deployment ran out (#452).

    Beside ``signup_storm``, and deliberately not the same event: that one names an address being
    refused, and this one says the opposite — the address that tripped it was not the problem, the
    deployment's budget for the minute was. That distinction is the finding, because the reason a
    deployment-wide budget exists is that an address-keyed brake is worth nothing to a run that rotates
    addresses: this event is the only signal such a run leaves.

    It counts the over-budget attempts inside the window and names the per-minute budget they outran,
    and carries none of the submitted fields — no username, no email, no invite code — like the event
    beside it. One event per cooldown, so a sustained harvest notifies once.
    """

    over_budget: int
    limit_per_min: int
    window_s: int
    # True when the guard's bound on kept stamps was reached, so `over_budget` is a floor rather than a
    # total: refused sign-ups pay nothing the way a failed sign-in does, so a flood can outpace it.
    saturated: bool = False

    @property
    def event_name(self) -> str:
        return "signup_global_storm"

    def payload(self) -> dict[str, object]:
        return {
            "over_budget": self.over_budget,
            "limit_per_min": self.limit_per_min,
            "window_s": self.window_s,
            "saturated": self.saturated,
        }

    def headline(self) -> str:
        count = f"{self.over_budget}+" if self.saturated else str(self.over_budget)
        return (
            f"{count} sign-up attempts over the router's budget of "
            f"{self.limit_per_min}/min in {self.window_s}s"
        )


def _fmt_names(names: list[str], limit: int = 5) -> str:
    """A readable list for a headline: the first few names, then how many the sentence left out.

    Only the headline is trimmed — ``payload()`` carries the whole list, because a provider that
    posts this to a chat channel can show all of them and an operator investigating wants the full
    set of routes that stopped, not a sample.
    """
    if not names:
        return ""
    shown = names[:limit]
    rest = len(names) - len(shown)
    joined = ", ".join(f"'{n}'" for n in shown)
    return f"{joined} (+{rest} more)" if rest > 0 else joined


@dataclass(frozen=True)
class AccountDisabled:
    """An administrator suspended another account, stopping its fleet (#292).

    The maintainer's rule behind this: a suspension must not leave an account's machines running
    with no recourse, so a disabled account's servers leave routing and its client keys stop
    authenticating — as a gate on live account state, not a write to the server rows. The audience
    is the owner, who sees nothing else change: their rows look the same and their servers simply
    stop answering. So the event counts what stopped rather than describing a mechanism.

    It names the servers that were *shared with other accounts* because those are other people's
    routes: a grantee loses a host they did not choose to lose, and the owner is the only person who
    can bring it back. One event per account, not one per grantee (#292's ask) — a fleet shared with
    twelve accounts must not produce twelve notifications about one act.

    No secrets: no key prefix, no hash, no tunnel token. The counts and the server names are what an
    owner needs to know what to fix, and anything more is a leak on a notification channel.
    """

    username: str
    actor_name: str
    keys: int
    servers: int
    # Names of the disabled account's servers that were shared beyond its owner — the routes that
    # stopped for somebody else.
    shared_servers: list[str]

    @property
    def event_name(self) -> str:
        return "account_disabled"

    def payload(self) -> dict[str, object]:
        return {
            "username": self.username,
            "actor_name": self.actor_name,
            "keys": self.keys,
            "servers": self.servers,
            "shared_servers": list(self.shared_servers),
        }

    def headline(self) -> str:
        shared = _fmt_names(self.shared_servers)
        tail = f". Also stopped shared routes: {shared}" if shared else ""
        return (
            f"'{self.username}' deactivated by admin '{self.actor_name}': "
            f"{self.servers} server(s) and {self.keys} client key(s) stopped routing{tail}"
        )


@dataclass(frozen=True)
class AccountEnabled:
    """An administrator lifted another account's suspension (#292).

    The counterpart of ``account_disabled``, and just as important: nothing has to be re-enabled by
    hand after a reactivation, so an owner whose fleet starts answering again sees no action of
    their own in front of it. Saying "N server(s) route again" is what turns a silent recovery into
    a known fact. It counts the servers that are *actually* back — an owner who switched one off
    while suspended stays off, because the router never re-enables something a person turned off.
    """

    username: str
    actor_name: str
    keys: int
    servers: int

    @property
    def event_name(self) -> str:
        return "account_enabled"

    def payload(self) -> dict[str, object]:
        return {
            "username": self.username,
            "actor_name": self.actor_name,
            "keys": self.keys,
            "servers": self.servers,
        }

    def headline(self) -> str:
        return (
            f"'{self.username}' reactivated by admin '{self.actor_name}': "
            f"{self.servers} server(s) and {self.keys} client key(s) can route again"
        )


@dataclass(frozen=True)
class AccountDeleted:
    """An account was erased — by itself or by an administrator (#294).

    There is deliberately **no username field**, in the payload or the headline. The cascade has just
    anonymized that account, and a notification channel is exactly where a copy of the identity the
    erasure removed would reappear — on a chat bridge, in a provider's log, in a mailbox. The audience
    here is not the erased account, which is gone: it is the people who were routing against servers
    it owned, so the event names those servers instead. Server names survive the cascade on purpose
    (#168), which is what makes this sentence actionable without it being a leak.

    It says who acted, because a grantee reading "3 servers gone" needs to know whether the owner
    left or an administrator removed them — the recourse is different. For a self-delete the actor is
    spelled ``self`` rather than copied from the row, for the same reason the audit row is.

    No secrets: the revocation and tombstone counts and the server names are what a grantee can act
    on; key prefixes, hashes and tunnel tokens belong to an account that no longer exists.
    """

    actor_name: str  # the administrator's username, or "self" when the account erased itself
    self_service: bool
    servers: int
    keys: int
    profiles: int
    # Names of the erased account's servers that were shared beyond it — the routes somebody else lost.
    shared_servers: list[str]

    @property
    def event_name(self) -> str:
        return "account_deleted"

    def payload(self) -> dict[str, object]:
        return {
            "actor_name": self.actor_name,
            "self_service": self.self_service,
            "servers": self.servers,
            "keys": self.keys,
            "profiles": self.profiles,
            "shared_servers": list(self.shared_servers),
        }

    def headline(self) -> str:
        who = "the account itself" if self.self_service else f"admin '{self.actor_name}'"
        shared = _fmt_names(self.shared_servers)
        tail = f". Shared routes now gone: {shared}" if shared else ""
        return (
            f"Account deleted by {who}: {self.servers} server(s) tombstoned, {self.keys} client "
            f"key(s) revoked, {self.profiles} virtual profile(s) removed{tail}"
        )


@dataclass(frozen=True)
class EngineGuardStopped:
    """One server left routing because the private-engine URL switch went off (#277).

    ``allow_private_engine_urls`` used to be read only where an engine URL is saved, so a row
    stored earlier stayed dialable after the switch was turned off — and the operator who turned it
    off believed the sentence on the Settings page that says it closes those URLs. The switch now
    re-reads the stored rows, and this event is the announcement that a machine left the fleet.

    One event per server rather than one per settings write: a server dropping out is news to its
    owner, who is not the person editing global settings, and a batch headline of "4 servers" tells
    an owner nothing about theirs. The reason is the address verdict, not the URL — a URL is not a
    secret but it is long, and the address is the part worth reading.
    """

    server_id: int
    server_name: str
    actor_name: str
    reason: str

    @property
    def event_name(self) -> str:
        return "engine_guard_stopped"

    def payload(self) -> dict[str, object]:
        return {
            "server_id": self.server_id,
            "server_name": self.server_name,
            "actor_name": self.actor_name,
            "reason": self.reason,
            # What to do about it, in one field: the switch is global, so the fix is either to turn
            # it back on or to move the engine URL out of the private tier.
            "fix": "turn allow_private_engine_urls back on, or re-point the engine URL",
        }

    def headline(self) -> str:
        return (
            f"Server '{self.server_name}' taken out of routing by {self.actor_name}: "
            f"{self.reason} (#277)"
        )


@dataclass(frozen=True)
class EngineGuardReleased:
    """One server came back because the private-engine URL switch went back on (#277).

    The pair exists so the undo is as visible as the stop: an owner who watched their card go dark
    should not have to notice it returning on its own. It fires only for a row this guard stopped,
    never for one its owner had switched off — that row is not this switch's to restore (#194), and
    reporting it as restored would be a claim about somebody else's machine.
    """

    server_id: int
    server_name: str
    actor_name: str

    @property
    def event_name(self) -> str:
        return "engine_guard_released"

    def payload(self) -> dict[str, object]:
        return {
            "server_id": self.server_id,
            "server_name": self.server_name,
            "actor_name": self.actor_name,
        }

    def headline(self) -> str:
        return (
            f"Server '{self.server_name}' back in routing: {self.actor_name} restored the "
            "private-engine URL switch (#277)"
        )


@dataclass(frozen=True)
class EngineAddressBlocked:
    """One server left routing because its engine address **moved** somewhere forbidden (#289).

    #277's event says a policy changed and this row is now on the wrong side of it. This one says the
    opposite: nothing about the settings row or the stored URL changed, and the DNS answer did. A host
    that resolved to a permitted address when the row was saved can later answer with the link-local
    metadata range, and until this ticket the router kept dialing it — the always-blocked tier was only
    ever consulted at save time, which #277's module named as the remaining hole.

    There is deliberately no release event to pair with this one. #277's undo is visible because the
    switch that stopped a row also puts it back; nothing puts a moved-address row back — the guard does
    not re-enable (#194), and the switch going on must not sweep it into rotation either. So the stop
    is the whole announcement, and the fix is in its payload: re-point the URL at the engine's real
    address, then enable the server. The address is named rather than the URL, as above.
    """

    server_id: int
    server_name: str
    reason: str
    actor_name: str = "the router's health cycle"

    @property
    def event_name(self) -> str:
        return "engine_address_blocked"

    def payload(self) -> dict[str, object]:
        return {
            "server_id": self.server_id,
            "server_name": self.server_name,
            "actor_name": self.actor_name,
            "reason": self.reason,
            # The switch cannot help here: an always-blocked answer is forbidden whatever it says, and
            # a private answer only stops being forbidden if the switch goes back on and the owner then
            # enables the row. So the sentence names both the re-point and the enable.
            "fix": "re-point the engine URL at the engine's real address, then enable the server",
        }

    def headline(self) -> str:
        return (
            f"Server '{self.server_name}' taken out of routing by {self.actor_name}: {self.reason} "
            "and it will not come back by itself (#289)"
        )


@dataclass(frozen=True)
class ProbeNotification:
    """A probe from the Settings page's *Send a test* button (#390): does this channel deliver?

    Not named `Test…`, though that is what the button says: pytest collects any imported class whose
    name starts that way and reports it as an un-collectable test, so the catalog entry keeps the
    plainer noun and the button keeps the operator's word.

    Unlike every other catalog entry this one is **not** something the router noticed; an operator
    asked whether they would hear it. That is why it exists as a catalog event rather than a hand-made
    dict: the button has to go through the same provider path real traffic uses, or a green answer
    proves nothing about a real alert. Gotify's provider takes the headline, the body, the priority and
    the `extras` map from exactly these three methods, so a probe that satisfied them by construction
    is indistinguishable from an event on the wire.

    It has no mute flag, deliberately: `notify_status_enabled` and its siblings decide what the *bus*
    emits, and this never goes near the bus — the button calls each provider directly, so the storm
    guard and the queue cannot swallow the one answer an operator needs. The master switch still
    applies, and the button reports it as an outcome rather than honouring it silently.
    """

    actor_name: str

    @property
    def event_name(self) -> str:
        return "test_notification"

    def payload(self) -> dict[str, object]:
        return {"actor_name": self.actor_name, "probe": True}

    def headline(self) -> str:
        return f"Test notification from {self.actor_name}: your channel is live"
