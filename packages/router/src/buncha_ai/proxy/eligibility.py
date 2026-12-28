"""Authorization + candidate selection for /v1 (§6.5 filter, §6.9 warm preference).

Phase 4 selects a live, authorized server that hosts the model (preferring `ready`
models). Priority queue, scoring, and pinning arrive in Phase 6.
"""
from __future__ import annotations

import json
import time
from operator import attrgetter
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import share_windows
from ..auth.keys import KeyPrincipal
from ..capabilities import stored_capabilities
from ..models import (
    ConnectMode,
    ModelAccessMode,
    ModelStatus,
    ProfileUser,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
    UserBlacklist,
    VirtualProfile,
)
from ..names import fold_name, match_names, names_match, split_prefixed
from ..routing.last_used import last_used_registry
from ..tunnel.registry import registry
from . import admission_cache
from .admission import (
    AVAILABILITY,
    BLACKLISTED,
    CAPABILITY,
    NOT_ADVERTISED,
    NOT_SHARED,
    OFFLINE,
    OWNER_PARKED,
    PEER_UNNAMED,
    PROTOCOL,
    ROUTE,
    AdmissionTrace,
)
from .backoff import retry_after_seconds
from .errors import OpenAIAPIError
from .protocols import OPENAI, parse_protocols
from .requirements import Requirements
from .route_gaps import GAP_ROUTE_ANSWERED, route_gaps
from .route_matrix import (
    ROUTE_BY_PATH,
    SOURCE_KNOWN_BY_VERSION,
    SOURCE_ORIGIN_ANSWER,
    absent_route_refusal,
    load_matrices,
    route_absence_source,
)

# The four gates below, one code each (#934). `proxy/admission.py`'s note vocabulary deliberately collapses
# three of them into one `offline`, because a per-request note only answers "why was there no candidate",
# and to that question the three are the same answer. A server **row** answers the operator's different
# question — which half of a row that reads `status: online` to fix — and #934 is what that costs when the
# row cannot say: a machine whose switch was simply off was reported as a lost tunnel, because
# `enabled`, `online`, `status`, `model_count` and `owner_active` were each true on their own while their
# conjunction was false. `owner_parked` reuses admission's string, because that one is the same fact in
# both places; the other three are spelled here and not there, for the reason just stated.
LIVE_OWNER_PARKED = OWNER_PARKED  # "owner_parked"
LIVE_DISABLED = "disabled"
LIVE_DEGRADED = "degraded"
LIVE_LINK_DOWN = "link_down"


def liveness_reason(server: Server, *, owner_active: bool) -> str | None:
    """The first gate a row fails, in the order routing declines it — or `None` when it fails none.

    The single definition of liveness: `_is_live` below is this function read as a boolean, and the admin
    row reports the string (#934), so the gate that excludes a machine from routing and the reason written
    on its card are the same code and cannot disagree about which half moved. Order is the order the gates
    have always been checked in, and it is the order an operator should be told: the account, then the
    switch, then the health mark, then the wire.
    """
    # #292: an account that is not live cannot have a routable server — "no user, no server"
    # (#142) as a gate rather than a write, so nothing about the server is lost when its owner is
    # deactivated and a re-enabled owner's fleet comes back on its own. Ordered *before* the
    # manual switch because it is the reason a disabled owner's green-looking row serves nothing.
    # Checked against a caller-supplied set rather than read here: this runs per candidate
    # on a hot path, and the owner's row is one small query for the whole candidate list.
    if not owner_active:
        return LIVE_OWNER_PARKED
    # Manual disable (#33) overrides health: a disabled server is never eligible, whatever its
    # tunnel connection or probe status says.
    if not server.enabled:
        return LIVE_DISABLED
    # #556: the degraded mark excludes a server from routing **whatever its connect mode**. The health
    # loop probes a tunnel server while its agent is connected (#121: probes "catch an engine down
    # *inside* a live tunnel — same threshold rule"), so a tunnel machine whose engine stopped
    # answering does get marked — and until this check the mark was written and never read here, which
    # is how one tunnel host took 204 dispatches in a 24 h window and failed all 204 while its badge
    # said unreachable. A dead *link* is still the registry's own fact (the WS close flips it at once);
    # a dead *engine behind a live link* is the health loop's fact, and both now disqualify.
    if server.status == ServerStatus.degraded:
        return LIVE_DEGRADED
    # Direct mode has no persistent connection: an `offline` row is usable once created (#556's shape
    # is only about the mark the health loop wrote).
    if server.connect_mode == ConnectMode.tunnel and not registry.is_online(server.id):
        return LIVE_LINK_DOWN
    return None


def _is_live(server: Server, *, owner_active: bool) -> bool:
    """Boolean form of `liveness_reason` — see that function for the gates and their order."""
    return liveness_reason(server, owner_active=owner_active) is None


def admission_offline_reason(server: Server, *, owner_active: bool) -> str:
    """The note's `offline` code, with the switch named when the switch is what stopped the machine (#938).

    Three gates collapse into one code here on purpose (#32/#33): a per-request note answers "why was
    there no candidate", and to that question degraded, link-down and switched-off are the same answer.
    The collapse is also what misled on #934 — an operator read `1:offline` against a row whose `status`
    said `online`, whose `online` said `true` and whose `enabled` said `false`, and concluded the tunnel
    was lost. Ruling B keeps the one code and appends the gate as evidence, in the form
    `capability(tools,vision)` and `route(origin-answer)` already use: `_rank`, `reason_codes` and
    `parse_note` all read the code before the first `(`, so ordering, the Analytics group-by and every
    saved filter keep grouping exactly as they did, and no historical row changes meaning.

    Only the hand switch grows a suffix today. `degraded` and `link_down` are already legible from the
    row's own `status` and `online`; a suffix on those would split the note's `offline` bucket for a
    cause an operator can read elsewhere, and the switch was the one fact no field beside it named.
    """
    if not owner_active:
        return OWNER_PARKED
    if liveness_reason(server, owner_active=True) == LIVE_DISABLED:
        return f"{OFFLINE}({LIVE_DISABLED})"
    return OFFLINE


def is_live(server: Server, *, owner_active: bool) -> bool:
    """Public liveness check (used by sticky routing).

    `owner_active` is required rather than defaulted: every caller must have looked at the
    account behind the row (#292). A default of `True` would make a new call site silently
    routable for a disabled owner, which is the regression this gate exists to prevent.
    """
    return _is_live(server, owner_active=owner_active)


# #395: this set behind the same ≤60 s window the principal cache uses (`auth/keys.py`), which is
# what `inactive_owner_ids`'s own docstring prescribed as the answer when the read started to
# matter — and at 60 req/s on the #384 rig it did (#395's profile: this query 1.6 % of the CPU,
# and asked more than once per request by the refusal-decision path). The window is not new
# authority: a parked owner's inference keys already age out on the same ≤60 s lookup TTL on every
# other worker (§13, #168 gap 4), so the account gate was the one place that claimed per-request
# freshness it could not actually deliver across a fleet.
#
# It is cached as a set of ids rather than a per-account boolean, and flushed rather than expired
# alone, so that a suspension or reactivation by an administrator takes effect on this worker
# immediately: `clear_owner_gate_cache` is called by both of the two write paths that can change an
# account's live state (`admin/account_lifecycle.set_account_active`, `admin/cascade.anonymize_user`),
# and a hand-edited or future-state row is bounded by the TTL. Flushing on **both** directions is
# not the same discipline as the key cache: the key cache's eviction (`auth/keys.evict_user_keys`,
# #449) can skip a reactivation because a refused key is never stored, while this cache stores the
# parked ids, so leaving the entry after a
# reactivation would keep an account's whole fleet out of routing for up to a minute after an
# administrator said it may serve again.
def _scalar_id(row: Any) -> int:
    """One id out of a single-column `select(...)`, whatever shape the driver handed the row back.

    SQLModel's `exec()` scalars a one-column select, so the rows here are plain ints; the `Row` shape is
    what the same select answers through `execute()`, and both have appeared in this file's history. The
    inline form of this test used to read `row[0] if isinstance(row, tuple) else row` *inside* a comprehension
    over a sequence mypy already knew holds ints, which it correctly called impossible: a value cannot be
    both an `int` and a `tuple`, so the defensive branch was a claim the types say no expression can satisfy
    (#422). Named here, with the tolerance kept and the impossible claim gone — `Any` is the honest type for
    a value whose shape the driver chooses, and the conversion below is what actually narrows it.
    """
    if isinstance(row, tuple):
        return int(row[0])
    return int(row)


_OWNER_GATE_TTL_S = 60.0
_owner_gate: tuple[float, frozenset[int]] | None = None  # (monotonic deadline, parked ids)


def clear_owner_gate_cache() -> None:
    """Forget the cached parked-owner set (#395).

    Called by every path that can make an account live or parked, and by nothing else: a cache that
    is expired but never flushed turns an administrator's suspension into a minute of continued
    serving, which is the opposite of what #292 is for.
    """
    global _owner_gate
    _owner_gate = None


async def inactive_owner_ids(db: AsyncSession) -> set[int]:
    """Every account id whose servers cannot route (#292): deactivated or tombstoned.

    Read from the cache when it is warm, and asked of the database once per ≤60 s otherwise — see
    the note above for the window, and for why the flush has to follow both halves of an account's
    state change. The table is accounts, not requests: a handful of rows on any real deployment.

    Tombstoned accounts are included because a deleted owner is the same fact to a caller: their
    servers are gone from routing anyway (`deleted_at` excludes the row), and an account that was
    deactivated *and* deleted must read as inactive either way.
    """
    global _owner_gate
    now = time.monotonic()
    if _owner_gate is not None and _owner_gate[0] > now:
        return set(_owner_gate[1])
    rows = (
        await db.exec(
            select(User.id).where(
                or_(User.is_active.is_(False), User.deleted_at.is_not(None))
            )
        )
    ).all()
    parked = frozenset(_scalar_id(row) for row in rows)
    _owner_gate = (now + _OWNER_GATE_TTL_S, parked)
    return set(parked)


def owner_is_active(server: Server, inactive_owners: set[int]) -> bool:
    """Whether this server's owner is an account that may route (#292)."""
    return server.owner_id not in inactive_owners


# #292: the refusal a caller gets when the only host of their model is parked because its owner's
# account is disabled. Its own code, beside `capability_not_supported` (#64) and
# `server_misconfigured` (#247), because the request-log row is the answer to "why did nothing
# serve this", and "the model exists but its owner cannot run it" is a different fact from
# "temporarily offline" — retrying is honest for that one and pointless for this.
OWNER_DISABLED = "owner_disabled"


def owner_disabled_error(requested: str) -> OpenAIAPIError:
    """403 naming the account state, with no Retry-After: only an administrator can change it."""
    return OpenAIAPIError(
        403,
        f"The model '{requested}' is hosted only on a server whose owner's account is disabled "
        "(#292); an administrator must reactivate that account before it routes again",
        "permission_error", code=OWNER_DISABLED, param="model",
    )


def selected_model_ids(server: Server) -> set[str]:
    """The server's selected *bare* model ids (#99), tolerating a corrupt/absent JSON list."""
    try:
        raw = json.loads(server.model_selection_json or "[]")
    except (json.JSONDecodeError, TypeError):
        return set()
    return {str(x) for x in raw} if isinstance(raw, list) else set()


def model_is_available(server: Server, model_id: str) -> bool:
    """#99: is this model of this server advertised / routable under its availability mode?

    blocklist = all except selected (default), allowlist = only selected, disabled = none.
    The selection is read from the **server**, so re-discovery never re-enables a blocked
    model: availability is computed from mode+selection, never from what the engine last said.
    """
    mode = server.model_access_mode or ModelAccessMode.blocklist
    if mode == ModelAccessMode.disabled:
        return False
    selected = selected_model_ids(server)
    if mode == ModelAccessMode.allowlist:
        return model_id in selected
    return model_id not in selected


# --------------------------------------------------------------------------- capability dimension (#64)


def capability_view(row: ServerModel, protocol: str) -> dict[str, bool]:
    """What this row can do on ``protocol``: declared > that door's observation > engine floor.

    Computed per candidate rather than cached: two small JSON blobs per row, on a candidate list that
    is at most a handful of servers. Absent keys stay absent — that is what makes "unknown" rank last
    instead of excluding a server.
    """
    return stored_capabilities(row, protocol)


def capability_gap(row: ServerModel, protocol: str, requirements: Requirements | None) -> list[str]:
    """The required flags this row *denies* — an explicit ``False`` only (#64 comment 5206)."""
    if requirements is None or requirements.is_empty():
        return []
    return requirements.missing(capability_view(row, protocol))


def capability_penalty(row: ServerModel, protocol: str, requirements: Requirements | None) -> int:
    """Ordering weight: 0 when the row reports every required flag, 1 when nobody has said.

    This outranks the warm preference, deliberately: cold is a temporary property of a server that
    *can* serve the request, while an unreported capability is a question nobody answered — and an
    engine that reports nothing at all (oMLX) must still be reachable, just not first.
    """
    if requirements is None or requirements.is_empty():
        return 0
    caps = capability_view(row, protocol)
    return 0 if all(caps.get(flag) is True for flag in requirements.required) else 1


def capability_denied(requested: str, requirements: Requirements) -> OpenAIAPIError:
    """The router's own refusal when every authorized candidate has answered ``false`` (#64).

    Refusing here instead of forwarding an engine's 4xx is the point of the whole rule: the answer is
    attributable in the request log (`capability_not_supported`, no `server_id` — it is the router's
    decision, not any server's failure) and it names the capability the client asked for, which an
    engine's opaque "unsupported task type" never does.
    """
    gaps = ", ".join(sorted(requirements.required))
    reasons = "; ".join(requirements.describe(flag) for flag in sorted(requirements.required))
    return OpenAIAPIError(
        400,
        f"The model '{requested}' cannot serve this request: no authorized server supports "
        f"{gaps} ({reasons})",
        "invalid_request_error", code="capability_not_supported", param="model",
    )


async def _fleet_rows(db: AsyncSession) -> list[Server]:
    """The live `Server` rows: every machine that has not been tombstoned (#88, #168).

    Served from #630's in-process read-set, which a write invalidates rather than a clock. Detached
    copies come back rather than the caller's ORM rows: the list outlives the request's session in the
    cache, and a consumer must not be able to flush a cached row or mutate one. The rule logic that
    *uses* these rows stays in :func:`authorized_servers`, untouched.

    This is also where #839's cross-worker bound is read: one indexed row of `cacheepoch` before any
    cached entry is consulted, and a value this process does not remember means another worker wrote a
    fact admission answers from, so all four caches are dropped and this read fetches the truth. It
    lives here rather than at each of the four consults because every admission comes through this
    function first — `authorized_servers` starts with it, and the grant, blacklist and model reads
    follow — so one read per admission covers them all. The one consumer that reaches a cached entry
    without this one is the pre-warm loop, and it verifies once per pass.
    """
    await admission_cache.verify_shared_epoch(db)
    stamp = admission_cache.begin_read()
    cached = admission_cache.cached_fleet()
    if cached is not None:
        return cached
    rows = (await db.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
    fresh = [admission_cache.detach(row) for row in rows]
    admission_cache.store_if_current(stamp, fleet=fresh)
    return [admission_cache.detach(row) for row in fresh]


async def _granted_server_ids(db: AsyncSession, user_id: int) -> set[int]:
    """Server ids granted to this account by a `ServerUser` row (#395's batched read, cached by #630).

    #395 replaced one query per candidate with this one query per request; the cache removes the query
    for every request after the first, and the grant write paths — a share edit, a cascade, a server
    tombstone — are exactly what invalidates it.

    Cross-worker staleness (#839) is bounded by the `cacheepoch` read in `_fleet_rows`, which every
    `authorized_servers` call makes before it reaches here, and which drops this entry too on a mismatch.
    """
    cached = admission_cache.cached_grants(user_id)
    if cached is not None:
        return set(cached)
    stamp = admission_cache.begin_read()
    granted = frozenset(
        _scalar_id(row)
        for row in (
            await db.exec(select(ServerUser.server_id).where(ServerUser.user_id == user_id))
        ).all()
    )
    admission_cache.store_if_current(stamp, grants={user_id: granted})
    return set(granted)


async def authorized_servers(
    db: AsyncSession, principal: KeyPrincipal, *, require_live: bool = True,
    trace: AdmissionTrace | None = None,
) -> list[Server]:
    """Servers a key may use: share scope × the sharing hours (#693) × privacy mode (§6.5) × the caller's blacklist (#691).

    `require_live=False` also returns authorized servers that are currently unavailable (offline /
    degraded / disabled). The offline-backoff path (#32) uses that to tell a model that is merely
    unreachable apart from one that is genuinely unknown.

    #208: a keyless caller gets the narrowest view in the router. Every rule below except
    ``share_scope == all`` is a grant to a *named account* — the owner's own servers, a
    ``ServerUser`` row naming a grantee, privacy mode confining a key to its owner — and there is
    no account to ask about, so none of them is answerable and none is guessed at. ``all`` is the
    one scope that means "everyone", which is precisely what a keyless caller is.

    #292: a server whose owner's account is deactivated or tombstoned is not live, so it never
    reaches a candidate list. Nothing is written to make that happen — the owner's flag is the
    whole state, which is why reactivating the account brings back exactly the servers its owner
    had enabled and leaves the ones they switched off alone. ``require_live=False`` keeps such a
    server in the list on purpose: the refusal path has to be able to say *why* nothing routed.

    #693: a share may carry a weekly schedule, and the minute is read here and nowhere else. A machine
    whose window is shut is excluded as the scope's own ``not_shared`` (ruling 24662 ¶3 refused a new
    code), so a caller cannot tell a shut window from a machine it was never granted — which is also
    what keeps a model listing from revealing that a schedule exists. Only the machine's own owner is
    exempt, at any hour. The verdict is computed per call from the wall clock: #630's caches hold rows,
    grants and blacklists, never a sharing decision, because a cached verdict would be a clock frozen at
    whatever minute the last write happened.

    #691: the caller's blacklist filters inside this envelope, never around it. A named server and
    every server of a blacklisted owner drop out of what *this caller* may use — an opt-out, so it
    can only narrow, and an owner's own servers are no exception ("independent of who owns them").
    An anonymous caller has no account and no list; the evaluation order is the private key first,
    then the blacklist, so a server that is both unshared and blacklisted is recorded as
    ``not_shared`` — the envelope's answer comes first (docs/routing.md §4).

    ``trace`` (#341) is the request's admission note: a server this key may not use, one whose owner
    is parked, and one that is offline or switched off are recorded as excluded, which is the half of
    the refusal #133 could not say. Only the live resolution passes one — the ``require_live=False``
    re-reads on the refusal-decision path are deliberately untraced, because a server held there in
    order to classify the refusal was not excluded from this request's candidates.
    """
    servers = await _fleet_rows(db)
    inactive = await inactive_owner_ids(db)
    # #395: the `specific` grant check used to ask the database once per candidate the key does not
    # own — an N+1 whose cost grew with the fleet, and whose answer was the same fact for every row
    # of the loop. A grant row names its *grantee*, so one read keyed on the caller returns every
    # server that account may use, and it is bounded by what has been shared to that account rather
    # than by how many machines exist.
    #
    # Keyed on the caller and not on the candidate ids on purpose: no `IN (...)` list that a large
    # fleet could grow past SQLite's host-parameter ceiling, and one statement shape whatever the
    # mix of share scopes. A privacy-mode or owner-scope key never consults the result — it is
    # refused by the checks above — so for the common case this is one indexed read nobody pays for
    # twice, and since #630 not even that one, unless a share changed.
    granted: set[int] = set()
    if not principal.is_anonymous and principal.user_id is not None:
        granted = await _granted_server_ids(db, principal.user_id)
    # #691: the caller's own opt-out — one indexed read of their blacklist rows, keyed on the
    # caller for the same reason #395 keys the grant read: no `IN (...)` list a large fleet could
    # grow past, one statement shape whatever the mix. A row names one server or one owner, whose
    # whole fleet is covered — present and future servers alike, which is why the owner row names
    # the account and not a list of machines. Anonymous callers have no account and no list, the
    # same #208 "nothing is guessed at" rule as every grant above; the router's own pre-warm has
    # no caller and never consults the table.
    excluded_servers: set[int] = set()
    excluded_owners: set[int] = set()
    if not principal.is_anonymous and principal.user_id is not None:
        # #691 read through #630's admission cache, exactly as `_granted_server_ids` does: this is
        # consulted on every admission, so an uncached read here put one query back on the request
        # path that #395 and #630 removed — and the cache's write hook already watches
        # `userblacklist`, so adding or removing an exclusion invalidates it without the handlers
        # remembering to.
        cached = admission_cache.cached_blacklist(principal.user_id)
        if cached is None:
            stamp = admission_cache.begin_read()
            rows = (
                await db.exec(
                    select(UserBlacklist.server_id, UserBlacklist.owner_id).where(
                        UserBlacklist.user_id == principal.user_id
                    )
                )
            ).all()
            servers_excluded = frozenset(sid for sid, _ in rows if sid is not None)
            owners_excluded = frozenset(oid for _, oid in rows if oid is not None)
            admission_cache.store_if_current(
                stamp, blacklists={principal.user_id: (servers_excluded, owners_excluded)}
            )
        else:
            servers_excluded, owners_excluded = cached
        excluded_servers = set(servers_excluded)
        excluded_owners = set(owners_excluded)
    out: list[Server] = []
    for server in servers:
        live = owner_is_active(server, inactive)
        if require_live and not _is_live(server, owner_active=live):
            if trace is not None:
                # Two different reasons look the same here: an owner who is gone parks the whole
                # account (#292), while a green row that serves nothing is the server's own state
                # (#32/#33). Naming them apart is what makes the note actionable, and #938 names the
                # switch inside the code as `offline(disabled)` for the same reason: `offline` alone,
                # read against a row whose `status` says `online`, is how #934's machine was mistaken
                # for a lost tunnel.
                trace.exclude(server.id, admission_offline_reason(server, owner_active=live))
            continue
        # #693: *when* a share is in force. `share_scope` says who may use a machine; its schedule says
        # at which minutes that answer applies, and this is the one place the minute is read — the
        # admin card's badge, the REST field, and this door all call `share_windows.shared_now`, so a
        # listing and a refusal cannot disagree about one stored schedule.
        #
        # The machine's own owner is exempt (ruling 23305 ¶1: "my box is mine overnight" is the ask, and
        # an owner locked out of their own hardware by their sharing settings is not what was ruled). The
        # exemption is stated as *a named account owning this row* rather than as an id comparison, because
        # a keyless caller (#208) carries `user_id = None`: `Server.owner_id` is non-nullable today, so a
        # bare `!=` works on every row this schema can hold, but it would read `None == None` as "is the
        # owner" the day an ownerless row appears, and a schedule that silently exempts keyless traffic is
        # the failure this feature exists not to have.
        #
        # It sits above the anonymous branch, not below the scope checks, for two reasons: a shared-with-
        # all machine outside its window must not serve a keyless caller either, and the refusal is the
        # scope's own `not_shared` (ruling 24662 ¶3 refused a new code) — so the order cannot change what
        # a caller learns, which is also what stops a listing revealing that a window exists at all.
        owner_here = principal.user_id is not None and server.owner_id == principal.user_id
        if not owner_here and not share_windows.shared_now(server.share_windows_json):
            if trace is not None:
                trace.exclude(server.id, NOT_SHARED)
            continue
        if principal.is_anonymous:
            if server.share_scope != ShareScope.all:
                if trace is not None:
                    trace.exclude(server.id, NOT_SHARED)
                continue
            out.append(server)
            continue
        # A privacy-mode key never leaves its owner's servers.
        if principal.privacy_mode and server.owner_id != principal.user_id:
            if trace is not None:
                trace.exclude(server.id, NOT_SHARED)
            continue
        if server.share_scope == ShareScope.owner and server.owner_id != principal.user_id:
            if trace is not None:
                trace.exclude(server.id, NOT_SHARED)
            continue
        if (
            server.share_scope == ShareScope.specific
            and server.owner_id != principal.user_id
            and server.id not in granted  # #395: one batched grant read, not one per candidate
        ):
            if trace is not None:
                trace.exclude(server.id, NOT_SHARED)
            continue
        # #691: the caller's blacklist filters *inside* the envelope — share scope and privacy
        # mode have decided who may serve this request, and the blacklist decides who this caller
        # will not send traffic to, independent of who owns the machine. The ruling (ticket #691,
        # comment 23293) puts it after the private-key and share checks so the two compose rather
        # than compete: a server that is both unshared and blacklisted reads `not_shared`, because
        # the envelope's answer comes first.
        if server.id in excluded_servers or server.owner_id in excluded_owners:
            if trace is not None:
                trace.exclude(server.id, BLACKLISTED)
            continue
        # share_scope == all → any active user's key qualifies.
        out.append(server)
    return out


async def route_absent_servers(
    db: AsyncSession, server_ids: list[int], engine_path: str
) -> dict[int, str]:
    """Hosts a trusted verdict rules out for ``engine_path``, keyed by the source that ruled them out (#327, #330).

    One batched read of the verdict rows (#332), then :func:`route_absence_source` per host. Three sources
    answer, and the dict says which: an origin whose own ``404`` agrees with its control path (#310),
    with or without an engine key (#319), and the shipped support matrix settled at this engine's exact
    family and version (#329, given routing authority by **#330**). A ``native-read`` inference rules out
    nothing (#317's tier rule, which #330 keeps), and paths outside the battery's registry — the chat floor,
    ``/v1/messages``, realtime — have no rows and so prove nothing.

    #233's memory outranks any verdict, including a shipped one: a host that has answered this route on a
    live request in this process said something about the *engine*, not about a probe or a table, and #305's
    surviving rule is that a durable answer must never contradict the engine's live behaviour. So a route
    that has since answered is a candidate again even while the column still says absent — that is what stops
    a mis-probe, or a shipped claim about a build this router has not actually asked, from costing a host its
    traffic until somebody presses Refresh models.

    The source comes back rather than a bare set because the refusal has to name it (#330 scope 7): "the
    probe found no route on a" and "the shipped matrix says no route for b" need the same fix but describe
    different facts, and a caller who is told the second one is not sent looking for an engine bug.
    """
    if ROUTE_BY_PATH.get(engine_path) is None:
        return {}
    matrices = await load_matrices(db, server_ids)
    out: dict[int, str] = {}
    for server_id, raw in matrices.items():
        source = route_absence_source(raw, engine_path)
        if source is not None and (
            route_gaps.forgotten_paths(server_id).get(engine_path) != GAP_ROUTE_ANSWERED
        ):
            out[server_id] = source
    return out


async def _model_rows(db: AsyncSession, server_ids: list[int], model: str) -> list[ServerModel]:
    """`ServerModel` rows hosting `model` on any of `server_ids`, tombstones excluded (#88).

    #630's cache holds the rows fetched for one candidate set, keyed by the bare model id, and a hit is
    only taken when that stored set **covers** the set being asked about now: an admission for a
    different key can legitimately have a different envelope (share scope, privacy mode, a parked
    owner), and rows fetched for a narrower one cannot answer for a machine that was not in it. Cover is
    a subset test, so the common case — the same fleet, the same caller, the next request — hits, and a
    wider envelope simply re-reads rather than inventing a routing candidate.

    A discovery cycle that changes `status` invalidates every stored entry for this table, which is the
    ruling's discovery case: eligibility's `ready` tier does not inherit #227's one-beat staleness. A
    cycle that rewrites `meta_json` invalidates too — the invalidation is on any column a row changes, not
    on the ones read here, and the beat costs one re-read rather than one per request.

    Cross-worker staleness (#839) is bounded the same way as the grants entry above: by the `cacheepoch`
    read in `_fleet_rows`, which the request path makes before it gets here, and which drops this entry
    too on a mismatch. The pre-warm loop calls `candidates_for_model` with servers it loaded itself, so
    it verifies the epoch once per pass instead.
    """
    wanted = frozenset(server_ids)
    stamp = admission_cache.begin_read()
    hit = admission_cache.cached_models(model, wanted)
    if hit is not None:
        return hit
    rows = (
        await db.exec(
            select(ServerModel).where(
                ServerModel.server_id.in_(server_ids),
                ServerModel.model_id == model,
                ServerModel.deleted_at.is_(None),  # tombstoned models are not routable (#88)
            )
        )
    ).all()
    fresh = [admission_cache.detach(row) for row in rows]
    admission_cache.store_if_current(stamp, models=(model, fresh, wanted))
    return [admission_cache.detach(row) for row in fresh]


async def candidates_for_model(
    db: AsyncSession, servers: list[Server], model: str, protocol: str = OPENAI,
    requirements: Requirements | None = None, *, engine_path: str | None = None,
    named_server: bool = False, trace: AdmissionTrace | None = None,
) -> list[tuple[Server, ServerModel]]:
    """Candidate (server, model-row) pairs for a bare model id among ``servers``.

    #192 (Seam B): eligibility has a protocol dimension — a server is a candidate only if
    it speaks ``protocol``, read from the wire set stored on the server (empty = the OpenAI
    floor; see ``proxy.protocols``). A protocol-mismatched server is invisible here, so a
    cross-protocol request 404s exactly like a genuinely unknown model ("no route"), and
    every candidate path below funnels through this single filter.

    #64 adds the capability dimension on top of it, with a different failure shape on purpose: a
    server that declares ``false`` for a capability this request needs is **excluded**, while one
    whose key is absent stays eligible and only ranks last. So a capability refusal is not a "no
    route" 404 — it means every server that hosts this model said no, which is the caller's
    `_fail` to classify (and the router answers it with its own 400 envelope).

    #327 adds the third dimension, the route surface, and it excludes like #64 does: on a host a trusted
    verdict rules out for the path the client is asking for (:func:`route_absent_servers`), the request is
    placed on a server that mounts the route instead of being dispatched onto a host that cannot answer it
    and failed. That replaces #311's dispatch-time pass-over, which let such a host stay in the candidate
    set and only skipped it when the answer would cost a model load — so a resident model on a host with no
    such route was still dispatched and still returned the engine's own ``404``. **#330** widened what counts
    as a trusted verdict: the origin's own answer *and* the shipped support matrix at this engine's exact
    family and version, which is the point of carrying that table. A ``native-read`` inference still excludes
    nothing (#317's tier rule, kept). ``named_server`` is the caller's exception (#327, maintainer's answer):
    the branch that pins to a server named in the request sends the request there whatever the verdict says,
    because that caller asked for this machine rather than for a machine that supports the surface.

    ``trace`` (#341) records each exclusion as it happens — which host, under which of these four
    rules — so the refusal a caller gets when nothing survived can say what was ruled out. Only the
    live resolution passes one: the refusal-decision re-reads (:func:`_unavailable_error` and its two
    siblings) run untraced, because on those paths a host is being *classified*, not excluded from
    this request's candidates.

    #1186's ruling adds the federation gate, and it is the whole of what stage 1 routes: a server whose
    catalog came from a peer (`Server.peer_id`) is a candidate **only** for a request that named its
    ``<handle>/`` prefix. A bare id never reaches another organisation's machines, so ``llama-3`` keeps
    meaning "a local box that has it", and an operator who wants the peer's capacity asks for it by its
    full id. The named branch is the exception because that caller did ask. It also means a virtual pool
    cannot federate implicitly: a profile's members are resolved through here, so a peer row is invisible
    to a pool that did not name it. Widening the bare-id case is a deliberate later change (#1179's
    scheduling honesty is what would make it safe), not a default that quietly broadens.
    """
    if not named_server:
        federated = [s for s in servers if s.peer_id is not None]
        if federated:
            if trace is not None:
                for s in federated:
                    trace.exclude(s.id, PEER_UNNAMED)
            servers = [s for s in servers if s.peer_id is None]
            if not servers:
                return []
    speaking_ids = {
        s.id for s in servers if protocol in parse_protocols(s.protocols_json)
    }
    if trace is not None:
        for s in servers:
            if s.id not in speaking_ids:
                trace.exclude(s.id, PROTOCOL)  # #192: this door speaks a different dialect
    servers = [s for s in servers if s.id in speaking_ids]
    if not servers:
        return []
    server_ids = [s.id for s in servers]
    rows = await _model_rows(db, server_ids, model)
    by_server = {sm.server_id: sm for sm in rows}
    # #99: a model blocked by its server's availability mode is not a routing candidate —
    # and because _unavailable_error resolves through here too, a blocked id 404s like an
    # unknown one instead of looking "temporarily offline" (503).
    cands: list[tuple[Server, ServerModel]] = []
    for s in servers:
        sm = by_server.get(s.id)
        if sm is None:
            if trace is not None:
                # "Nothing advertises this id" is a different fact from "advertised and blocked"
                # (#99), and the note keeps them apart for the same reason the two 404 wordings do.
                trace.exclude(s.id, NOT_ADVERTISED)
            continue
        if not model_is_available(s, sm.model_id):
            if trace is not None:
                trace.exclude(s.id, AVAILABILITY)
            continue
        cands.append((s, sm))
    # #64: a server that answers `false` is not a candidate for this request at all. Unknown
    # rows are kept — dropping them would 400 every model on an engine that reports nothing.
    kept: list[tuple[Server, ServerModel]] = []
    for s, sm in cands:
        gaps = capability_gap(sm, protocol, requirements)
        if gaps:
            if trace is not None:
                # Sorted, because `Requirements.required` is a set: a note that says the same two
                # flags in two orders would split one refusal into two Analytics groups (#341).
                trace.exclude(s.id, f"{CAPABILITY}({','.join(sorted(gaps))})")
            continue
        kept.append((s, sm))
    cands = kept
    # #327: a host a trusted verdict rules out for this surface is not a candidate either — its engine's
    # own answer, or the shipped support matrix at its exact family and version (#330). Unknown is kept on
    # the same principle as #64's silent rows: `unmeasured` is not a refusal (#239), and neither is a
    # `native-read` inference (#317's tier rule, which #330 keeps).
    if engine_path is not None and not named_server:
        absent = await route_absent_servers(db, [s.id for s, _sm in cands], engine_path)
        if absent:
            if trace is not None:
                # The verdict's own source name, not a second spelling of "no such route": a host
                # ruled out by its engine and one ruled out by the shipped table need the same fix
                # and describe different facts (#330 scope 7).
                for server_id, source in absent.items():
                    trace.exclude(server_id, f"{ROUTE}({source})")
            cands = [(s, sm) for s, sm in cands if s.id not in absent]
    # Capable, then warm, then server id (§6.9, #64): an engine that reported the capability beats
    # one that stayed silent, and inside that tier a resident model beats a cold one.
    cands.sort(key=lambda t: (capability_penalty(t[1], protocol, requirements),
                              0 if t[1].status == ModelStatus.ready else 1, t[0].id))
    return cands


async def profile_is_accessible(db: AsyncSession, user_id: int | None, profile: VirtualProfile) -> bool:
    """A profile is usable by its owner, by everyone when share_scope==all, or by specific grantees.

    #168 gap 2: tombstoned profiles (``deleted_at`` set) are accessible to nobody — every
    routing and listing path funnels through this check, so one guard here excludes them
    from candidate resolution, public-id lookup, and the REST/web lists alike.

    #208: ``user_id`` is ``None`` for a keyless caller, and a profile is then accessible to nobody,
    including a profile whose scope is ``all``. A profile is not a model an engine hosts — it is a
    pool, a strategy, and per-member defaults its owner chose — so sharing it "with everyone"
    means every *account*, not every anonymous stranger with no way to be shown what it routes to.
    """
    if user_id is None:
        return False
    if profile.deleted_at is not None:
        return False
    if profile.owner_id == user_id:
        return True
    if profile.share_scope == ShareScope.all:
        return True
    if profile.share_scope == ShareScope.specific:
        link = (
            await db.exec(
                select(ProfileUser).where(
                    ProfileUser.profile_id == profile.id,
                    ProfileUser.user_id == user_id,
                )
            )
        ).first()
        return link is not None
    return False


async def accessible_profiles(db: AsyncSession, user_id: int | None) -> list[VirtualProfile]:
    """Virtual models this user may request: own + share_scope==all + specific grants.

    ``None`` is #208's keyless caller: there is no account to own or be granted a profile, so the
    answer is empty without reading the table at all.
    """
    if user_id is None:
        return []
    out: list[VirtualProfile] = []
    stmt = select(VirtualProfile).where(VirtualProfile.deleted_at.is_(None))  # tombstones drop out (#168 gap 2)
    for profile in (await db.exec(stmt)).all():
        if await profile_is_accessible(db, user_id, profile):
            out.append(profile)
    return out


async def _match_model(
    db: AsyncSession, servers: list[Server], requested: str, protocol: str = OPENAI,
    requirements: Requirements | None = None, *, engine_path: str | None = None,
    caller_named: bool = True, trace: AdmissionTrace | None = None,
) -> list[tuple[Server, ServerModel]]:
    """Resolve a possibly-prefixed concrete model id to candidates among ``servers``.

    A ``<server-name>/`` prefix pins to servers with that name; otherwise the whole string is
    matched as a bare engine id (which may itself contain slashes, e.g. ``org/model``).

    #327: the pinned branch is the caller naming a machine, so it is exempt from the route axis.
    ``caller_named=False`` is how a virtual model pool says otherwise — its entries may carry a
    ``server/`` prefix, but that is the profile *owner* pinning a member, and the client in front of
    this request asked for an alias, not for that machine, so a host with no such route is still
    dropped.

    #797 folds the prefix here for the same reason it folds it in :func:`resolve_candidates_full`,
    and because this is the helper the *refusal* paths call (:func:`_unavailable_error` and friends
    re-read the caller's own string to choose between 404, 503 and 400): a tolerance that lived in
    resolution but not in the helper would answer a folded request with a refusal that had failed to
    find the machine the caller meant. Pool members' prefixes fold with it — #677 made a server name
    one name, and a member written ``Box-D/llama`` names the same machine however its owner typed it.
    """
    if not servers:
        return []
    parts = split_prefixed(requested)
    if parts:
        prefix, rest = parts
        named = match_names(servers, prefix, attrgetter("name"))
        if named:
            return await candidates_for_model(
                db, named, rest, protocol, requirements,
                engine_path=engine_path, named_server=caller_named, trace=trace
            )
    return await candidates_for_model(db, servers, requested, protocol, requirements,
                                      engine_path=engine_path, trace=trace)


async def profile_candidates(
    db: AsyncSession, servers: list[Server], profile: VirtualProfile, protocol: str = OPENAI
) -> list[tuple[Server, ServerModel]]:
    """What a profile's pool could dispatch to on ``protocol``, without a requirement or an error.

    The listing route (#64 step 4) needs the pool's members to say what the pool can do; the
    dispatch path keeps using ``_profile_candidates`` with the request's requirements, which is the
    only place a pool with no eligible member should become a 404/503/400 rather than an empty list.
    """
    return await _profile_candidates(db, servers, profile, protocol, None)


async def _profile_candidates(
    db: AsyncSession, servers: list[Server], profile: VirtualProfile, protocol: str = OPENAI,
    requirements: Requirements | None = None, *, engine_path: str | None = None,
    trace: AdmissionTrace | None = None,
) -> list[tuple[Server, ServerModel]]:
    """Gather candidates across a profile's pool, one model per server.

    Each server contributes the first pool entry it offers (pool order is the ranking). #82 adds a
    sticky preference: if a server has a fresh "last used model" signal and that model is one the pool
    offers *on that server*, contribute it instead — it is known to be resident there, whereas another
    pool model may have since unloaded. Falls back to pool order when the signal is absent, aged out,
    or not part of this server's offering.

    #327: `engine_path` narrows the pool by route surface, with `caller_named=False` — a pool member
    pinned to a server is the owner's choice, not this client's, so a host a trusted verdict rules out for
    this surface is dropped from the pool rather than dispatched onto, whether that verdict is the engine's
    own answer or the shipped matrix's (#330).
    """
    try:
        entries = json.loads(profile.entries_json)
    except json.JSONDecodeError:
        entries = []
    server_by_id = {s.id: s for s in servers}
    # server_id -> ordered ServerModel matches (pool order, de-duplicated by model id). Insertion
    # order of the dict preserves the order servers first appear across the pool.
    matches: dict[int, list[ServerModel]] = {}
    for entry in entries:
        model = entry.get("model") if isinstance(entry, dict) else entry
        if not model:
            continue
        for s, sm in await _match_model(
            db, servers, str(model), protocol, requirements,
            engine_path=engine_path, caller_named=False, trace=trace
        ):
            bucket = matches.setdefault(s.id, [])
            if all(existing.model_id != sm.model_id for existing in bucket):
                bucket.append(sm)
    if trace is not None:
        # A pool asks its members one at a time, so a server can be ruled out for an earlier entry
        # and survive on a later one. Leaving that earlier exclusion in the note would blame a host
        # this request could have been served by — the verdict #341's fourth rule refuses.
        for sid in matches:
            trace.kept(sid)

    out: list[tuple[Server, ServerModel]] = []
    for sid, bucket in matches.items():
        chosen = bucket[0]  # pool-order default
        last = last_used_registry.peek(sid)
        if last is not None:
            for sm in bucket:
                if sm.model_id == last:
                    chosen = sm
                    break
        out.append((server_by_id[sid], chosen))
    # #64: a pool member that denies a required capability is dropped by `_match_model` above;
    # among the survivors a capable member is tried first, and the stable sort keeps the pool's
    # own ranking inside each tier (pool order is the profile's ranking, #82).
    out.sort(key=lambda t: capability_penalty(t[1], protocol, requirements))
    return out


def _caller_view_phrase(principal: KeyPrincipal) -> str:
    """How a refusal names the machines the caller can reach at all (#699).

    A privacy-mode key is confined to its owner's servers (#141), so naming them that way states the
    restriction in the same words as the fact. Anything about machines *outside* the caller's view is
    deliberately not said: #206's rule is that an inference error carries no other account's identity,
    and "another server serves this model but not for you" is the kind of fact a stranger has not been
    granted. The hint therefore speaks only about the caller's own credential and its own machines.
    """
    return "its owner's servers" if principal.privacy_mode else "the servers this key can use"


def _view_hint(principal: KeyPrincipal, live_in_view: int) -> str:
    """The clause that says where the caller's own fleet stands, appended to a capacity refusal.

    #32's sentence — "temporarily unavailable; retry later" — is honest about the host it found and
    silent about everything else, which is what made #699 read as a routing failure: the caller's
    machines that *were* online did not serve the model at all, and the ones that did serve it were
    down. Two facts answer that, and they are different fixes:

    - nothing in the caller's view is online — the outage is on the caller's side;
    - something in the view is online, and it is not this model — pick another model, or bring the
      host back.

    A keyless caller (#208) gets no clause: it has no account and therefore no view to describe, and
    inventing one would be a guess about a machine nobody named.
    """
    if principal.is_anonymous:
        return ""
    if live_in_view == 0:
        return f" None of {_caller_view_phrase(principal)} is online."
    if principal.privacy_mode:
        return (
            " Its owner's other server is online but does not serve this model."
            if live_in_view == 1
            else " Its owner's other servers are online but do not serve this model."
        )
    return (
        " Another server this key can use is online but does not serve this model."
        if live_in_view == 1
        else " Other servers this key can use are online but do not serve this model."
    )


def _not_found(requested: str, principal: KeyPrincipal, *, suggestion: str | None = None) -> OpenAIAPIError:
    """404 for a model this key cannot resolve, naming the caller's restriction when there is one.

    Reached only after :func:`_unavailable_error` found no authorized host of the model — live,
    degraded or parked — so "none of them serves it" is a fact about the caller's own view rather than
    a guess. For a privacy-mode key that is the whole answer, and the one #699's reporter needed: the
    pool pointed at models its owner's machines do not serve, and the bare 404 read like the router
    had failed to look.

    #981 C: when a leading-slash spelling matched nothing (even after the fallback), the refusal
    offers the stripped spelling as the nearest candidate so a client that glued a slash on can fix
    its config from the error.
    """
    message = f"The model '{requested}' is not available to this key"
    if principal.privacy_mode:
        message += f": this key is restricted to {_caller_view_phrase(principal)}, and none of them serves it"
    if suggestion is not None:
        message += f" — did you mean '{suggestion}'?"
    return OpenAIAPIError(
        404, message,
        "invalid_request_error", code="model_not_found", param="model",
    )


def _profile_models(profile: VirtualProfile) -> list[str]:
    """The model ids a profile's pool points at (accepts both `{"model": id}` and bare strings)."""
    try:
        entries = json.loads(profile.entries_json)
    except json.JSONDecodeError:
        return []
    out: list[str] = []
    for entry in entries:
        model = entry.get("model") if isinstance(entry, dict) else entry
        if model:
            out.append(str(model))
    return out


async def _profile_by_prefixed_name(
    db: AsyncSession, principal: KeyPrincipal, prefix: str, rest: str
) -> VirtualProfile | None:
    """The profile a `<username>/<profile>` string names, resolved the way #677 names fold (#797).

    #677 ruled a username is one name whatever case it was typed, but only for the panel. #797 ruled
    the rule reaches the **wire**, and folded `<username>/<profile>` with it: both halves are
    router-controlled names, so both fold. The pool name is the one router name that sits *after* a
    slash, which is why the read is two tiers rather than one folded query:

    * exact first, because the overwhelmingly common case is an id a client copied out of
      ``GET /v1/models``, and a folded read would widen the query for no reason;
    * then folded, so a client typing `ALICE/Fast` reaches the pool advertised as `alice/fast`.

    Both halves take the same tier, so a pair the client spelled byte-for-byte is never overtaken by a
    folded candidate (#797's ordering, the same one `match_names` gives a `<server>/` prefix).

    Uniqueness is per-owner and already folded (`name_checks.active_profile_by_name`), so `alice/fast`
    and `bob/fast` are two pools and no cross-owner disambiguation is needed here: one typed pair can
    name at most one live pool either way.

    A **bare** profile name is not folded. #797 ruled about prefixes, and a bare id is tried only after
    every concrete model has missed — folding it would make `Llama-3` a question about a pool in a way
    the ruling never weighed. The boundary is written down so the next reader does not widen it by
    analogy.
    """
    async def _reachable(rows: list[VirtualProfile], *, exact: bool) -> VirtualProfile | None:
        for profile in rows:
            owner = await db.get(User, profile.owner_id)
            if owner is None:
                continue
            named = owner.username == prefix if exact else names_match(owner.username, prefix)
            if named and await profile_is_accessible(db, principal.user_id, profile):
                return profile
        return None

    exact_rows = (await db.exec(select(VirtualProfile).where(VirtualProfile.name == rest))).all()
    found = await _reachable(list(exact_rows), exact=True)
    if found is not None:
        return found
    folded_rows = (await db.exec(
        select(VirtualProfile).where(func.lower(VirtualProfile.name) == fold_name(rest))
    )).all()
    return await _reachable(list(folded_rows), exact=False)


async def _unavailable_error(
    db: AsyncSession, principal: KeyPrincipal, model_strings: list[str], protocol: str = OPENAI,
    requirements: Requirements | None = None,
) -> OpenAIAPIError | None:
    """503 + exponential Retry-After when a requested model is cached on a server the principal may
    use but that is currently unavailable (offline / degraded / disabled) (#32).

    Returns None when no authorized server — live or not — hosts the model, i.e. it is genuinely
    unknown and the caller should 404. The Retry-After is the shortest wait across the unavailable
    hosts, so a client retries as soon as the soonest-to-recover server is ready.

    #292 splits that answer in two. A host parked because its *owner's account* is disabled is not
    a temporary outage: retrying cannot fix it, and a caller who was sharing that server deserves
    to be told whose account it was rather than being told to come back later. So a model whose
    every host is parked answers 403 `owner_disabled`, and a model with at least one genuinely
    retryable host still answers 503 — the same "retrying is honest" rule that puts 503 before the
    400 capability refusal (#64). The server id is deliberately not in the message: a grantee may
    know the server exists, which their share scope already says, but a user id is not something to
    hand to a stranger.

    #699 adds a clause about the caller's own view, because "retry later" alone is what made a healthy
    router look like a broken one: on the live fleet a pool's models were cached only on the caller's
    offline machines while their online machines advertised nothing of that pool, and the refusal said
    nothing of either. The clause states which of those is true — no live machine in the view, or live
    machines that do not serve this model — and stays inside the caller's own credential and machines
    for the same reason the server id stays out.
    """
    all_auth = await authorized_servers(db, principal, require_live=False)
    if not all_auth:
        return None
    inactive = await inactive_owner_ids(db)
    # Counted before the host loop because the hint is about the caller's whole view, not about the
    # hosts of this model: every live server here is a machine that could have answered and did not
    # offer the model, which is the fact that separates "bring your fleet back" from "ask for less".
    live_in_view = sum(
        1 for s in all_auth if _is_live(s, owner_active=owner_is_active(s, inactive))
    )
    unavail: list[Server] = []
    parked: list[Server] = []
    for ms in model_strings:
        # Requirements ride along: a host that declares `false` is not "temporarily unavailable",
        # it is not a host for *this* request, and telling the client to retry it would be a lie.
        for server, _sm in await _match_model(db, all_auth, ms, protocol, requirements):
            if _is_live(server, owner_active=owner_is_active(server, inactive)):
                continue
            if not owner_is_active(server, inactive):
                parked.append(server)
            else:
                unavail.append(server)
    if parked and not unavail:
        return owner_disabled_error(model_strings[0])
    if not unavail:
        return None
    seconds = min(retry_after_seconds(s) for s in unavail)
    return OpenAIAPIError(
        503, "The model's server is temporarily unavailable; retry later"
             + _view_hint(principal, live_in_view),
        "server_error", code="model_unavailable", param="model",
        headers={"Retry-After": str(seconds)},
    )


async def _every_host_denied(
    db: AsyncSession, principal: KeyPrincipal, model_strings: list[str], protocol: str,
    requirements: Requirements,
) -> bool:
    """True when this model is hosted here, and every host answers ``false`` (#64).

    Read with ``require_live=False`` on purpose: a model whose only host is degraded *and* refuses
    tool calling is a capability answer, not an outage, so it must not come back as a 404. A model no
    authorized server hosts at all answers False, so the caller still 404s it — "unknown" and "refused"
    stay different facts, exactly as they are on the column. ``_match_model`` is deliberately called
    without ``requirements`` here: the denying rows are precisely the ones we need to see.
    """
    all_auth = await authorized_servers(db, principal, require_live=False)
    if not all_auth:
        return False
    rows: list[ServerModel] = []
    for ms in model_strings:
        rows.extend(sm for _s, sm in await _match_model(db, all_auth, ms, protocol))
    return bool(rows) and all(capability_gap(sm, protocol, requirements) for sm in rows)


async def _every_route_absent(
    db: AsyncSession, principal: KeyPrincipal, model_strings: list[str], engine_path: str | None,
    protocol: str,
) -> tuple[list[str], list[str]] | None:
    """(Probe-ruled names, table-ruled names) when this model is hosted here and every host's verdict rules
    this surface out (#327, #330); ``None`` when the plain 404 is the honest reply.

    Mirrors :func:`_every_host_denied` and for the same reason: read with ``require_live=False``, and
    ``_match_model`` called *without* ``engine_path`` so the hosts this filter would drop are exactly the
    ones being looked at. Two answers stay ``None`` rather than becoming a route refusal — a model no
    authorized server hosts at all ("unknown" and "no host mounts this route" are different facts, as they
    are on the column), and any host whose verdict is ``unmeasured``, ruled only by a ``native-read``
    inference, or whose route has since answered on a live request, because nothing was proven about it.

    The two lists are kept apart for the message (#330 scope 7): a probe finding and a shipped assumption
    need the same fix and describe different facts.
    """
    if engine_path is None:
        return None
    all_auth = await authorized_servers(db, principal, require_live=False)
    if not all_auth:
        return None
    hosts: list[Server] = []
    for ms in model_strings:
        hosts.extend(s for s, _sm in await _match_model(db, all_auth, ms, protocol))
    if not hosts:
        return None
    absent = await route_absent_servers(db, [s.id for s in hosts], engine_path)
    if set(absent) != {s.id for s in hosts}:
        return None
    return (
        sorted({s.name for s in hosts if absent[s.id] == SOURCE_ORIGIN_ANSWER}),
        sorted({s.name for s in hosts if absent[s.id] == SOURCE_KNOWN_BY_VERSION}),
    )


async def _resolve_candidates_exact(
    db: AsyncSession, principal: KeyPrincipal, requested: str, protocol: str = OPENAI,
    requirements: Requirements | None = None, *, engine_path: str | None = None,
    client_path: str | None = None, trace: AdmissionTrace | None = None,
) -> tuple[list[tuple[Server, ServerModel]], VirtualProfile | None]:
    """Concrete candidates (with their `ServerModel`) + the virtual model, if any.

    Accepts both the namespaced form (``server/model`` or ``username/profile``) and the bare
    form. A ``server/`` prefix pins to that server; a ``username/`` prefix resolves that user's
    shared profile; a bare id matches concrete models first, then a uniquely-named profile. The
    prefix is matched #797's way — #677's one-name rule, extended to the wire — so ``Box-D/llama``
    and ``box-d/llama`` name the same machine, with exact match winning whenever anything matches
    exactly; the model half after the slash is the engine's identifier and is never re-spelled.
    The returned order is the eligibility/warm baseline; the routing engine layers scoring
    (§6.3) or the profile strategy (§6.5) on top. The capability tier is not one of the things
    that may be layered away: §6.9 puts it ahead of both, so `rank_candidates` and `order_pool`
    re-derive it and sort by it first (#519). Raises 404 when the model is unknown, or 503 +
    Retry-After when it is cached only on a currently unavailable server (#32). ``protocol``
    (#192 Seam B) narrows candidacy to servers speaking that wire protocol — servers that do
    not are not even seen by the 503 classification, so a cross-protocol request 404s.
    ``requirements`` (#64) is the request's capability demand: it excludes candidates that answer
    ``false``, ranks unknown ones last, and when every host of an otherwise-resolvable model has
    refused, raises the router's own 400 `capability_not_supported`. The order of those three
    answers is deliberate — a server that could serve this request but is offline answers 503
    (retrying is honest), a server that refuses answers 400 (retrying is not), and a model nobody
    hosts answers 404.

    ``engine_path`` (#327) adds the route axis to candidacy: a host a trusted verdict rules out for that
    surface is excluded, and a request whose every host is excluded answers the same honest 404 an engine's
    own gap answer produces, naming those hosts and *Refresh models* — and saying, for a host ruled out by
    the shipped support matrix rather than by its engine, which of the two it was (#330). A request pinned to
    a named server is exempt — that caller asked for a machine, not for a machine that supports the
    surface. ``client_path`` is only what the refusal quotes: today every wire pair is a pass-through so
    the two are the same string, and the caller-visible wording has to keep naming the path the client
    asked for if a translating wire ever lands.

    ``trace`` (#341) collects the exclusions made on the way — every host ruled out, under which rule —
    so the refusal this function raises can be written on the ledger row with a reason beside its class.
    The refusal-decision helpers below (:func:`_unavailable_error`, :func:`_every_host_denied`,
    :func:`_every_route_absent`) are deliberately not given it: they re-read hosts that were already
    excluded in order to choose *which* refusal to answer, and recording that second look would blame
    a host for a rule it was not excluded under.
    """
    servers = await authorized_servers(db, principal, trace=trace)
    named_in_refusal = client_path or engine_path

    async def _fail(model_strings: list[str]) -> OpenAIAPIError:
        """404 for a genuinely unknown model; 503 + Retry-After when it lives only on an
        unavailable server (#32); 400 `capability_not_supported` when every host refuses (#64);
        404 `endpoint_not_supported` when every host's verdict rules this surface out (#327, #330)."""
        err = await _unavailable_error(db, principal, model_strings, protocol, requirements)
        if err is not None:
            return err
        if requirements is not None and not requirements.is_empty() and await _every_host_denied(
                db, principal, model_strings, protocol, requirements):
            return capability_denied(requested, requirements)
        if named_in_refusal is not None:
            ruled_out = await _every_route_absent(db, principal, model_strings, engine_path, protocol)
            if ruled_out is not None:
                # Quoted in the shape #311 established: `No authorized server implements /v1/embeddings
                # for model 'x'`, which servers each kind of verdict ruled out, and what re-asks the engine.
                named = (
                    named_in_refusal if requested is None
                    else f"{named_in_refusal} for model '{requested}'"
                )
                probed, shipped = ruled_out
                return OpenAIAPIError(
                    404, absent_route_refusal(named, probed, shipped),
                    "invalid_request_error", code="endpoint_not_supported",
                )
        return _not_found(requested, principal)

    parts = split_prefixed(requested)
    if parts:
        prefix, rest = parts
        # 1) A prefix naming an authorized server pins to that server's copy of the model. This is
        #    the caller naming a machine, so #327's route axis does not veto it.
        #    #797: the prefix folds the way #677 made every name fold — `Box-D/llama` is the machine
        #    advertised as `Box-D` — with exact match winning whenever anything matches exactly, so
        #    nothing a caller spelled byte-for-byte correctly can be re-routed by the folded rule.
        named = match_names(servers, prefix, attrgetter("name"))
        if named:
            cands = await candidates_for_model(
                db, named, rest, protocol, requirements, engine_path=engine_path, named_server=True,
                trace=trace
            )
            if cands:
                return cands, None
            raise await _fail([requested])
        # 2) A prefix naming a user resolves their shared virtual model `<username>/<name>`.
        owner_profile = await _profile_by_prefixed_name(db, principal, prefix, rest)
        if owner_profile is not None:
            out = await _profile_candidates(
                db, servers, owner_profile, protocol, requirements, engine_path=engine_path,
                trace=trace
            )
            if not out:
                raise await _fail(_profile_models(owner_profile))
            return out, owner_profile
        # 3) Prefix is neither a server name nor a profile owner: the whole string is a bare
        #    engine id that legitimately contains a slash (e.g. an HF-style `org/model`).
        cands = await candidates_for_model(db, servers, requested, protocol, requirements,
                                           engine_path=engine_path, trace=trace)
        if cands:
            return cands, None
        raise await _fail([requested])

    # Bare id: concrete models first, then a virtual model requested by its bare name.
    cands = await candidates_for_model(db, servers, requested, protocol, requirements,
                                       engine_path=engine_path, trace=trace)
    if cands:
        return cands, None

    matches = [
        p for p in (await db.exec(select(VirtualProfile).where(VirtualProfile.name == requested))).all()
        if await profile_is_accessible(db, principal.user_id, p)
    ]
    # Prefer the caller's own profile; otherwise require an unambiguous match across owners.
    own = [p for p in matches if p.owner_id == principal.user_id]
    chosen = own[0] if own else (matches[0] if len(matches) == 1 else None)
    if chosen is None:
        raise await _fail([requested])
    out = await _profile_candidates(db, servers, chosen, protocol, requirements,
                                    engine_path=engine_path, trace=trace)
    if not out:
        raise await _fail(_profile_models(chosen))
    return out, chosen


async def normalise_requested_model(
    db: AsyncSession, principal: KeyPrincipal, requested: str, protocol: str = OPENAI,
) -> str:
    """#981 A: the last-chance leading-slash normalisation, once, before the pin lookup.

    A caller's string is tried exactly as sent first. A leading-slash string can only ever name a
    literal engine row (the prefix before its first slash is empty, so it names no server and no
    profile); if no authorized server literally advertises that exact id, the slash is removed so
    the ordinary matching (server prefix, profile prefix, bare engine id) can run. Interior doubled
    slashes are never collapsed, and a literal row named `/something` is never moved.

    Returning the caller's string when even the stripped spelling matches nothing keeps the original
    spelling for #981 C's refusal hint (`did you mean '...'?`). When the stripped spelling does name
    something — even a refusal such as 503/400 rather than a candidate — that normalised spelling is
    returned so conversation identity and the connection pin are keyed on one spelling whichever way
    the caller typed it (#439).
    """
    if not requested.startswith("/") or len(requested) < 2:
        return requested
    servers = await authorized_servers(db, principal)
    if servers:
        literal = (await db.exec(
            select(ServerModel.id).where(
                ServerModel.model_id == requested,
                ServerModel.server_id.in_([s.id for s in servers]),
                ServerModel.deleted_at.is_(None),
            )
        )).first()
        if literal is not None:
            return requested
    stripped = requested[1:]
    try:
        await _resolve_candidates_exact(db, principal, stripped, protocol)
    except OpenAIAPIError as exc:
        if exc.status == 404 and exc.code == "model_not_found":
            return requested
    return stripped


async def resolve_candidates_full(
    db: AsyncSession, principal: KeyPrincipal, requested: str, protocol: str = OPENAI,
    requirements: Requirements | None = None, *, engine_path: str | None = None,
    client_path: str | None = None, trace: AdmissionTrace | None = None,
) -> tuple[list[tuple[Server, ServerModel]], VirtualProfile | None]:
    """Resolve candidates, with #981 A's leading-slash fallback as the last chance.

    The exact string is tried first (``_resolve_candidates_exact``); only a plain 404
    ``model_not_found`` — meaning the raw spelling named nothing at all — retries once with one
    leading ``/`` removed. Any other answer (candidates, a profile, 503 unavailable, a capability or
    route refusal) belongs to the raw string and is returned unchanged. When the stripped spelling
    also matches nothing, the refusal keeps the caller's original spelling and names the stripped
    one as the nearest candidate (#981 C).
    """
    if requested.startswith("/") and len(requested) > 1:
        try:
            return await _resolve_candidates_exact(
                db, principal, requested, protocol, requirements, engine_path=engine_path,
                client_path=client_path, trace=trace,
            )
        except OpenAIAPIError as exc:
            if exc.status != 404 or exc.code != "model_not_found":
                raise
            stripped = requested[1:]
            try:
                return await _resolve_candidates_exact(
                    db, principal, stripped, protocol, requirements, engine_path=engine_path,
                    client_path=client_path, trace=trace,
                )
            except OpenAIAPIError as exc2:
                if exc2.status == 404 and exc2.code == "model_not_found":
                    raise _not_found(requested, principal, suggestion=stripped) from None
                raise
    return await _resolve_candidates_exact(
        db, principal, requested, protocol, requirements, engine_path=engine_path,
        client_path=client_path, trace=trace,
    )


async def resolve_candidates(
    db: AsyncSession, principal: KeyPrincipal, requested: str, protocol: str = OPENAI
) -> list[tuple[Server, str]]:
    """Ordered concrete (server, model-id) candidates. Kept for non-routing callers.

    No `requirements`: listing and retrieving a model asks nothing of it (#64 gates requests,
    not descriptions), so these stay the capability-blind views they were before.
    """
    cands, _ = await resolve_candidates_full(db, principal, requested, protocol)
    return [(s, sm.model_id) for (s, sm) in cands]


async def resolve_model(
    db: AsyncSession, principal: KeyPrincipal, requested: str, protocol: str = OPENAI
) -> tuple[Server, str]:
    """Resolve to the single best concrete (server, model). Kept for non-failover callers."""
    cands, _ = await resolve_candidates_full(db, principal, requested, protocol)
    s, sm = cands[0]
    return (s, sm.model_id)
