"""Analytics queries backing the dashboard and analytics pages (§11).

Read-only aggregates over `RequestLog` plus live in-memory scheduler/metrics state.
Scoping: admins see everything; a non-admin sees their own requests plus every request that
landed on a server they own (so a server owner gets the full picture of their servers).
Time bucketing is done in Python over a bounded window so it does not depend on the
SQLite datetime storage format.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any, cast

# #764: `select` is sqlmodel's, imported below — naming it here as well shadowed it, which ruff
# and mypy both flagged on the filter surface's first landing.
from sqlalchemy import ColumnElement, Integer, and_, case, false, func, literal, or_
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import aliased
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..admin.display import status_display, status_note
from ..admin.engine_policy import disable_label, disable_note
from ..models import (
    AUTH_SOURCE_ANONYMOUS,
    CALLER_GONE_CLASSES,
    ENGINE_PATIENCE_CLASSES,
    NO_MACHINE_SERVER_ID,
    QUEUE_BOUND_FLEET,
    QUEUE_BOUND_PER_KEY,
    QUEUE_BOUNDS,
    QUEUE_FULL_CLASS,
    ROUTER_ANSWER_CLASSES,
    ROUTER_OWNED_CLASSES,
    ClientKey,
    RequestDayStats,
    RequestLog,
    Server,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
    utcnow,
)
from ..proxy.engines import prefill_clock_for
from ..proxy.realtime_sessions import live_sessions_per_key
from ..proxy.route_gaps import GAP_ERROR_CLASSES
from ..routing.displacement import (
    VERDICT_COOLDOWN,
    VERDICT_DISPLACED,
    VERDICT_NO_ALT,
    VERDICTS,
)
from ..routing.lease import (
    HELD_VERDICTS,
    LEASE_VERDICTS,
    VERDICT_GRANTED,
    VERDICT_ROTATION,
)
from ..routing.metrics import metrics_registry
from ..routing.residency import _EVICT_ENFORCE_RATIO, EVICT_VERDICTS, VERDICT_COSTLY, VERDICT_EVICT
from ..routing.scheduler import scheduler_registry
from ..routing.shared_backlog import (
    VERDICT_CROSS_SERVER,
    VERDICT_IDLE_FILL,
)

# #408's digest counts both shadow vocabularies in one dict, and both modules call theirs `VERDICTS`.
# Aliasing here is what keeps that from being a silent bug: displacement's five names and the shared
# backlog's six are different questions, and a digest that read one list against the other's column
# would report real rows under the wrong heading.
from ..routing.shared_backlog import (
    VERDICTS as BACKLOG_VERDICTS,
)
from ..routing.warm_wait import VERDICTS as WARM_WAIT_VERDICTS
from ..routing.warmth import swap_counters as _swap_counters
from .ledger_reader import LedgerReader, ledger_reader

# A second `Server` binding for the #352 shadow reads. A displacement row names two machines — the
# one that served the request and the one the pin pointed at, which is the machine left under-used
# — and one join can carry only one of their names.
PinnedServer = aliased(Server)
# #986: a route-level refusal (#752) leaves `server_id` NULL and names the machine it could not
# reach in `relay_server_id`; this alias joins that machine so the log can show it instead of an
# em dash. Kept separate from `PinnedServer` so the two shadows cannot swap names.
RelayServer = aliased(Server)


def _owned_server_ids(user_id: int):
    """Subquery of the server ids this user owns (any status).

    Widens a non-admin's analytics to every request that landed on a server they own, not just
    the requests they made themselves. Server ids are primary keys and never reused, so a
    since-deleted server stays attributed to its original owner.
    """
    return select(Server.id).where(Server.owner_id == user_id)


# The per-server fields that describe how a server is *configured* and how *busy* it is. They
# are the owner's operating picture, so #206 withholds them from a viewer who merely has the
# server shared with them — the read-side of #141, which refuses letting a non-owner *change*
# any of it. `None`, never a zero: a withheld number must not read as an idle server.
OWNER_ONLY_SERVER_FIELDS: tuple[str, ...] = (
    # #194: `connect_mode` joined this list. Whether a server is reached directly by the router or
    # through a tunnel agent says how someone's machine is wired up; a grantee needs the ids and
    # the health status to route to it, not the topology behind it.
    "connect_mode", "node_type", "max_concurrent", "single_model_mode", "serving_model",
    # #489 reversed #206's clause about the owner's *name*: a grantee reads who shares a machine
    # with them, because "whose system am I spending capacity on?" is the fact they act on, and the
    # maintainer's ruling was that an account unwilling to be identified to the people it shares
    # with need not share. `owner_id` stays: the numeric key is the admin's handle on the fleet,
    # and no grantee surface has anything to do with it.
    "owner_id", "active", "queued",
    # #333: the swap counters answer "is the router making this machine churn models?", which is a
    # statement about that machine's load just like `active` and `queued` beside them.
    "swaps_in_window", "swap_refusals", "swap_holds",
    # #470: so does the startability projection — which models are resident here and what a load would
    # cost is the same question answered one step earlier. A grantee routing to the machine needs to
    # know it is reachable, not what its engine has loaded.
    "startability",
    "ewma_ttfb_ms", "ewma_latency_ms", "ewma_tps", "error_rate_1h",
)


def sees_server_detail(owner_id: int | None, user_id: int | None, is_admin: bool) -> bool:
    """Owner-or-admin — the one rule every per-server detail surface must apply (#206).

    A shared server stays *routable* for its grantees: they still see that it exists, its name,
    and whether the health monitor reaches it. Everything else in
    `OWNER_ONLY_SERVER_FIELDS` answers "how is someone else's machine set up and how loaded is
    it?", which `GET /admin/api/v1/servers` already refuses to hand over for a foreign server.
    """
    return is_admin or (user_id is not None and owner_id == user_id)


# Who a request row belongs to, from the point of view of a viewer who is not an admin (#206).
# A server owner's analytics window deliberately includes other tenants' traffic that landed on
# their servers — the counts, tokens and timings are their load picture and stay — but the
# *identity* of the account or key behind those rows is not theirs to know. A masked row says so
# with one of these labels instead of naming a stranger. `client_ip` is kept: the address a
# request came from is what the owner diagnoses an outage or an allow-list against (#25), and it
# identifies a network source, not an account in this router.
OTHER_USER = "another user"
OTHER_KEY = "another user's key"


def _substring_of(label: str, typed: str) -> bool:
    """Would a case-insensitive `LIKE '%typed%'` match the constant `label`?

    #764 lets a non-admin search the masked labels, because they are constants and name nobody. The
    question the filter has to answer is whether the *typed text* is one of those labels' substrings —
    decided here rather than in SQL, so a label that is not matched at all adds no condition and
    cannot widen the result.
    """
    return typed.strip().lower() in label.lower()


def _foreign_row_cond(viewer_id: int) -> ColumnElement:
    """The predicate for "a row whose identity #206 withholds from this viewer".

    The request log renders another account's row as `another user` / `another user's key`
    (`_request_row`), and the filter has to be able to find those rows when the typed text is the
    label they print. The condition is written against `RequestLog.user_id` rather than against the
    joined `User`, so it never touches the stranger's username — the match is on the fact that the
    row is not the viewer's, which is exactly what the mask says.

    Router's own rows are excluded because `_request_row` does not mask them (`router_work`), and a
    filter that counted them as "another user" would be describing rows the page prints with a real
    name on them. Keyless rows are excluded for #208's reason: they belong to no account, so calling
    them another user's would invent one.
    """
    return and_(
        RequestLog.user_id.isnot(None),
        RequestLog.user_id != viewer_id,
        _NOT_ROUTER_OWNED,
    )


# Request/user/key ids are primary keys starting at 1, so 0 is a safe SQL sentinel for "the bucket
# of everyone who is not me" — it can never collide with a real id.
_OTHER_BUCKET = 0

# Traffic with no identity behind it at all (#208): a keyless request admitted under
# `allow_anonymous_access` carries no key and no account, so it belongs to no one. A server owner
# must still see it — it is load on their engine — but folding it into the masked bucket above
# claims "another user · 0 account(s)", i.e. that an account exists when none does. It gets its own
# row instead, labelled this. -1 is as safe a sentinel as 0 for the same reason.
ANONYMOUS_LABEL = "anonymous"
_ANON_BUCKET = -1


def is_anonymous_row(log: RequestLog) -> bool:
    """True when a ledger row is known keyless traffic (#208).

    Read off the marker, not off a NULL identity: a row an older router wrote with no attribution
    means "not recorded", which is neither an account nor a keyless stranger. The marker is the only
    answer that lets a server owner tell the two apart.
    """
    return log.auth_source == AUTH_SOURCE_ANONYMOUS


def is_foreign_row(row_user_id: int | None, viewer_id: int | None) -> bool:
    """True when a request row belongs to somebody other than the viewer (admins pass None)."""
    return viewer_id is not None and row_user_id != viewer_id


MAX_PERIOD_HOURS = 24 * 30
"""How far back one period may run: the same 30 days the `window` parameter is clamped to (§11).

The ledger is read over a window, so an absolute period gets the same ceiling. Past it the web
surface falls back to its window and says so, and the REST surface answers 422 (#351)."""

WINDOW_HOURS = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}
"""The named rolling look-backs every windowed read accepts, in hours.

Spelled once because three surfaces read the same parameter — the analytics API, the model catalog,
and `python -m scripts.thrash_report` — and a reader moving between them should not have to learn
that one of them accepts a value the others reject (#463)."""


def parse_window_hours(value: str) -> int:
    """How many hours a rolling `window` names, or a `ValueError` for a value that names none (#463).

    Accepts the four named look-backs in `WINDOW_HOURS` and a bare number of hours between 1 and
    `MAX_PERIOD_HOURS`; the bare number is what the API has always documented ("a number of hours").
    Everything else — `2h`, `6h`, `25h`, `abc`, `0`, `1000` — raises, because the alternative is an
    answer to a different question than the one asked. A silent fallback to 24 h is what cost the
    #446 measurement a wrong conclusion: a block labelled 3 h carried the 24 h counts, 95 holds and
    21 declines where the last 3 h held none, and only `window_start` betrayed it (#463 measured).

    Same shape as `parse_period_bound` directly below: this module raises `ValueError` and each caller
    decides whether that is a 422 (the REST surface), a CLI message, or a note on a page. Out-of-range
    numbers raise rather than clamp, for the same reason — `window=1000` answering 720 h is the same
    failure with the ceiling printed on the page.
    """
    text = (value or "").strip()
    hours = WINDOW_HOURS.get(text.lower())
    if hours is None:
        try:
            hours = int(text)
        except (TypeError, ValueError):
            raise ValueError(
                f"unsupported window {value!r}: expected one of {'/'.join(WINDOW_HOURS)} "
                f"or a number of hours from 1 to {MAX_PERIOD_HOURS}"
            ) from None
    if not 1 <= hours <= MAX_PERIOD_HOURS:
        raise ValueError(
            f"window {value!r} is out of range: from 1 hour to {MAX_PERIOD_HOURS} hours"
        )
    return hours


def parse_period_bound(value: str) -> datetime:
    """One end of an absolute period (#351), as a UTC-aware instant.

    Accepts what this project itself prints — `2026-11-05T13:00:00+00:00` from an ISO JSON field —
    and the shorter forms a human types at a period box: `2026-11-05T13:00`, `2026-11-05 13:00`, or
    a bare `2026-11-05` for the whole day. A value with no offset is read as UTC, because that is
    the clock the ledger is written on; anything else is honoured as given and converted.

    Raises `ValueError` on text that is not an instant — the caller decides whether that is a note
    on a page (the web surface falls back to its window) or a 422 (the REST surface refuses).
    """
    stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def _window(
    conds: list, since: datetime, user_id: int | None, until: datetime | None = None,
    *, include_router_work: bool = False,
) -> list:
    """The one time-and-scope filter every analytics read shares (#351).

    `until` closes the range: without it a read runs to "now" and the figure means a rolling
    window, with it the rows are a fixed period the caller named — which is what makes a chart
    bar clickable and an answer repeatable.

    The end is **exclusive**, so a period is the half-open interval `[since, until)`. Two periods
    that meet at one instant therefore tile: the hour a bar covers is exactly the rows it charted,
    and clicking the bar next to it does not count the row on that boundary twice.

    `include_router_work` is #334's exception, and the default is the safer direction. A pre-warm row
    is the router loading a model for a request nobody made, so counting it among "requests" would
    report traffic no client caused — on an idling fleet that is not a rounding error but the majority
    of the rows in the window. Only the row listing asks for them, because telling a pre-warm apart
    from a served cold load is the reason the row exists.
    """
    conds.append(RequestLog.ts >= since)
    if until is not None:
        conds.append(RequestLog.ts < until)
    if not include_router_work:
        conds.append(_NOT_ROUTER_OWNED)
    if user_id is not None:
        # A viewer sees their own requests *plus* every request that landed on a server they
        # own, so a server owner gets the full picture of their servers. Admins (user_id=None)
        # skip this and see everything. A privacy-mode key never surfaces under another owner,
        # because its traffic is confined to its own servers (see proxy/eligibility).
        conds.append(or_(
            RequestLog.user_id == user_id,
            RequestLog.server_id.in_(_owned_server_ids(user_id)),
        ))
    return conds


def _failed(conds: list, *, include_router_work: bool = False) -> list:
    """Add the failed-attempt predicate (#125): any logged row that did not answer with success.

    Engine-attempt failures set `error_class` on a server-attributed row, which is how a
    status-0 transport failure (the engine never answered) is captured alongside upstream
    4xx/5xx. Out-of-queue refusals (`queue_full` / `queue_timeout` / `server_offline` /
    `model_unavailable` / `model_warming` / `model_load_failed` / `model_swap_cooldown` #333) are
    logged as null-server rows carrying their refusal class (#133), so this predicate counts them
    too — outage windows and refusal
    load enter every window aggregate here. Per-server views deliberately exclude the
    null-server rows: a refusal was the router's admission decision, not the server's fault.

    This is the *did it fail* predicate, and it stays that way: the error-class listing and the
    refusal counts are built on it, and a route gap really is a failed attempt. The columns an
    operator judges a machine by use `_faults` instead (#234 below).

    The one class it does not carry is the router's own work (#334): a pre-warm row records an
    attempt nobody requested, so calling it a failed request — success or not — would put the
    router's housekeeping in a fleet's failure count. It is excluded here rather than in each
    aggregate, so no view can reintroduce it.

    `include_router_work` is the exception `_window`'s matching flag needs: the row listing is the
    one place a pre-warm belongs, and a pre-warm whose load *failed* is a fault on a real engine.
    Omitting it there would hide a 502 that an operator has to be able to see, so the flag lets the
    listing keep those rows while every aggregate — which never passes it — still cannot.
    """
    conds.append(or_(RequestLog.status >= 400, RequestLog.error_class.is_not(None)))
    if not include_router_work:
        conds.append(_NOT_ROUTER_OWNED)
    return conds


# #614: the one spelling of **served** — an engine answered this request.
#
# It was spelled three ways, and two of them were `status < 400` alone. A failed engine attempt is
# recorded with `status = 0` (`proxy/router.py`'s `_record_failure`, and #432's `upstream_timeout` row),
# because 0 is this ledger's sentinel for "nothing came back" rather than an HTTP code; `0 < 400` is
# true, so a per-server row could read `requests 4 · served 3 · errors 2` on a window where two of the
# four attempts never got an answer. `avg_latency_ms` is taken over *served* rows and a status-0 row
# carries the whole attempt's wall time, which is how #432's 300-second wait landed in a machine's mean
# latency as though it were a served request.
#
# `error_class IS NULL` is the condition that does the work, and it is the spelling this module already
# ruled on: the two #334 pre-warm readers documented themselves as counting "only *served* attempts
# (`error_class IS NULL`)" before anything else did. Adopting it everywhere is the #234 rule — a row's
# class is decided once and every aggregate reads the same decision — applied to the word *served*.
#
# What it therefore excludes, and why each one belongs out:
#
# * status 0: no answer, so nothing was served, whatever the row's latency says;
# * `499 client_cancelled` (#322): the caller left, the engine may have finished, and the row is
#   server-attributed — it is neither served nor a fault, which is the same place `_faults` puts it;
# * a `prewarm_load` row (#334): the router asked itself, and these rows carry `status = 200` on a
#   successful load, so the loose spelling counted the router's housekeeping as traffic it served;
# * #231's `unsupported_error_body`, the one gap row written with a real `200`. This is the change a
#   reader will notice: that attempt *was* an engine answering, but it answered with an error body the
#   router read as "no such route", the walk failed over, and the caller never got that reply. Under the
#   loose spelling the same row was counted as served *and* as `unsupported`; now a per-server row's
#   three counts partition its attempts — answered + its own faults + route gaps.
#
# The population *near* this one is not this one. "An attempt that got a slot" is
# `server_id IS NOT NULL` — every server-attributed row, answered or not — and the digest reports it
# directly: its wait histograms carry `count` (every row) beside `refused` (the null-server rows), so
# `count - refused` is the slotted population without a second name for it. #393 sizes its depth bounds
# against that number, and this predicate is not it.
_SERVED_ROWS = and_(RequestLog.status < 400, RequestLog.error_class.is_(None))


# #234: an engine's "no such route" answer is capability vocabulary, not a fault. Routing has
# always excluded it from the server's health verdict (`_record_failure(..., count_error=False)`),
# and the promise in that comment and `docs/api.md` §5 was "not counted in the server's error
# rate" — which the ledger broke, because every error aggregate counted the gap row. Every
# aggregate here now splits the two: `errors` are faults, `unsupported` are route gaps, so an
# operator's error column answers "is this server failing?" and a chat-only host asked for speech
# does not move it. `upstream_4xx` stays a fault on purpose (proxy/router.py §7): a server that
# rejects half its traffic must not read healthier than one that serves it.
_GAP_ROWS = RequestLog.error_class.in_(GAP_ERROR_CLASSES)
_NOT_GAP = or_(RequestLog.error_class.is_(None), RequestLog.error_class.not_in(GAP_ERROR_CLASSES))
# #322: a caller that hung up is a third thing neither machine caused. The row is server-attributed
# — the engine really was asked and really spent the time (#321) — so without this exclusion an
# abandoned attempt sits in a server's error column beside its own 5xx, which is the lie #321 was
# filed about. `upstream_4xx` stays a fault: an engine refusing a request is an answer about the
# engine. A client closing its socket is not.
_NOT_CALLER_GONE = or_(
    RequestLog.error_class.is_(None), RequestLog.error_class.not_in(CALLER_GONE_CLASSES)
)
# #334: the router's own attempts are a fourth thing — not a served request, not a gap, not a
# departure. A pre-warm row is the ledger saying "this machine spent N ms loading a model for a
# request that has not arrived yet", and every predicate that answers *how much traffic* or *is this
# engine failing* must not see it. `_window` excludes these rows from the aggregate reads and `_failed`
# excludes them from the failure views, so the one place they surface is the row listing itself.
_NOT_ROUTER_OWNED = or_(
    RequestLog.error_class.is_(None), RequestLog.error_class.not_in(ROUTER_OWNED_CLASSES)
)
# #432: a fifth thing — the router's own wait running out. An engine that answers a non-streaming
# request in one piece sends nothing until the whole completion exists, so a `tunnel_head_timeout_s`
# expiry there is a machine working, not a machine failing. The row stays in `_failed` (#125) so the
# errors-by-class view and the Requests page still show the wait, but it is out of every view that
# answers "is this machine failing?", which is the same promise `_record_failure` keeps for it with
# `count_error=False` — #234's lesson is that a ruling of "not the machine's fault" that reaches
# routing but not the ledger's aggregates is a broken promise, so both halves move together.
_NOT_ENGINE_PATIENCE = or_(
    RequestLog.error_class.is_(None), RequestLog.error_class.not_in(ENGINE_PATIENCE_CLASSES)
)
# #617: a sixth thing — the router answering in an engine's place. §9's token-count estimate is a
# completed 200 with no server behind it, so it is neither a served request (it is out of `_SERVED_ROWS`
# by carrying a class) nor a fault: no machine did anything. It stays in `_failed`, because a client was
# answered on this path and the errors-by-class listing and the Requests page must be able to see and
# name it, and it is out of the fault columns for #234's reason. It is *not* in `ROUTER_OWNED_CLASSES`:
# a pre-warm has no client and no key and must not read as traffic, whereas this row really is a request
# someone made, so the traffic aggregates keep counting it.
_NOT_ROUTER_ANSWER = or_(
    RequestLog.error_class.is_(None), RequestLog.error_class.not_in(ROUTER_ANSWER_CLASSES)
)

# Two questions are read out of the one column "did this row name a machine?", and #831 (ruled
# 2026-12-14, option A) splits them into two predicates, because the row #617 added pulls them opposite
# ways. §9's token-count estimate is written with `server_id NULL` *and* `error_class router_estimate`:
# the caller got a 200 the router wrote for itself, and no machine was ever asked.
#
# * **Was a caller turned away?** — the capacity word, and the one every heading says *Refusals*
#   answers: `summary`'s headline with its `refusals_streamed` split, `refusals_by_model`, and
#   `routing_digest`'s `totals.refusals`, its `refusals` / `engine_errors` listing, its `queue_bounds`
#   and its refused-wait distribution. These are read as "the fleet has no room", and an estimate is not
#   an admission decision: nobody was refused, so a fleet that answers a lot of character counts would
#   read as a capacity problem it does not have. The capacity predicate drops `ROUTER_ANSWER_CLASSES`.
# * **Was a machine involved?** — the arithmetic, and `docs/routing.md` §10 defines the wait histogram's
#   `refused` column this way so `count - refused` is the **slotted population** #393 sizes its depth
#   bounds against. The estimate never had a slot and never could have, so it belongs here; dropping it
#   from this one would make the slotted count too high.
#
# The two populations differ by the router-answered rows and nothing else — today that is §9's estimate
# alone, and every refusal class is kept — so no refusal a caller really got is anywhere near the seam.
# The histogram's column keeps the name `refused`, because both §10's wording and #393's arithmetic are
# written against that name; what moved is which rows answer the *heading*.
_NULL_SERVER_ROWS = RequestLog.server_id.is_(None)
_ADMISSION_ROWS = and_(_NULL_SERVER_ROWS, _NOT_ROUTER_ANSWER)


def _is_router_owned(error_class: str | None) -> bool:
    """Python-side twin of `_NOT_ROUTER_OWNED` (#334)."""
    return error_class in ROUTER_OWNED_CLASSES


def _is_router_answer(error_class: str | None) -> bool:
    """Python-side twin of `_NOT_ROUTER_ANSWER` (#617): the router answered, no engine did."""
    return error_class in ROUTER_ANSWER_CLASSES


def is_router_work_row(log: RequestLog) -> bool:
    """True when a ledger row is an attempt the router asked of itself (#334's idle-time pre-warm).

    Read off the class, the same way `is_anonymous_row` reads its marker: a row with no key and no
    account is either the router's own work or an old row nobody attributed, and only the class tells
    those apart. The listing needs the difference — a pre-warm has no identity to withhold, so
    rendering it as "another account ran this on my server" (#206) would name a stranger who does not
    exist.
    """
    return log.error_class in ROUTER_OWNED_CLASSES


def _is_gap(error_class: str | None) -> bool:
    """Python-side twin of `_GAP_ROWS`, for the aggregates that bucket rows in memory."""
    return error_class in GAP_ERROR_CLASSES


def _is_caller_gone(error_class: str | None) -> bool:
    """Python-side twin of `_NOT_CALLER_GONE` (#322)."""
    return error_class in CALLER_GONE_CLASSES


def _is_engine_patience(error_class: str | None) -> bool:
    """Python-side twin of `_NOT_ENGINE_PATIENCE` (#432)."""
    return error_class in ENGINE_PATIENCE_CLASSES


def _is_fault(status: int, error_class: str | None) -> bool:
    """Python-side twin of `_faults`: #125's failed row, minus #234's gap rows, #322's, #334's,
    #432's wait-that-ran-out rows and #617's router-answered rows."""
    return (status >= 400 or error_class is not None) and not (
        _is_gap(error_class) or _is_caller_gone(error_class) or _is_router_owned(error_class)
        or _is_engine_patience(error_class) or _is_router_answer(error_class)
    )


def _is_served(status: int, error_class: str | None) -> bool:
    """Python-side twin of `_SERVED_ROWS` (#614): an engine answered this request.

    The in-memory readers (`_routing_metrics`, `_speed_metrics`) bucket rows by hand, so without this
    twin they kept their own `status < 400` test and disagreed with the SQL readers about the same rows —
    which is what #614 was filed about. A row with `status = 0` has no answer in it, and a row with an
    `error_class` says what went wrong, so neither was served however the status compares.
    """
    return status < 400 and error_class is None


def _faults(conds: list) -> list:
    """Add the *fault* predicate (#234, #322, #334, #432, #617): `_failed` minus the rows that say "no
    such route", the rows that say "the caller hung up", the rows that say "the router asked itself",
    the rows that say "the router waited and the engine had not answered yet", and the rows that say
    "the router answered in an engine's place".
    """
    conds.append(and_(
        or_(RequestLog.status >= 400, RequestLog.error_class.is_not(None)),
        _NOT_GAP,
        _NOT_CALLER_GONE,
        _NOT_ROUTER_OWNED,
        _NOT_ENGINE_PATIENCE,
        _NOT_ROUTER_ANSWER,
    ))
    return conds


def _unsupported(conds: list) -> list:
    """Add the route-gap predicate (#234): attempts an engine answered "no such route" to."""
    conds.append(_GAP_ROWS)
    return conds


# The same two predicates as 1/0 `case` expressions, for the grouped views that sum per row in one
# query (`usage_by_*`, and the per-server table on the Servers page). Both live here so a grouped
# aggregate cannot quietly use the old `status >= 400 or error_class IS NOT NULL` shape and put the
# gap rows back into a server's fault count (#234), nor the abandoned attempts back after #322, nor
# a wait that ran out back after #432, nor a router-answered estimate back after #617.
#
# `_NOT_ROUTER_OWNED` is the one exclusion these two expressions do not carry, and that is not an
# oversight: a pre-warm row is out of the traffic reads altogether (`_window` drops it), so there is
# no row left here for the test to apply. #617's class is the opposite case — the row *is* traffic and
# is deliberately kept by `_window` — so its exclusion has to be stated here, per predicate.
_FAULT_FLAG = case(
    (and_(
        or_(RequestLog.status >= 400, RequestLog.error_class.is_not(None)),
        _NOT_GAP,
        _NOT_CALLER_GONE,
        _NOT_ENGINE_PATIENCE,
        _NOT_ROUTER_ANSWER,
    ), 1),
    else_=0,
)
_GAP_FLAG = case((_GAP_ROWS, 1), else_=0)


def _cost_terms() -> tuple[ColumnElement[Any], ColumnElement[Any], ColumnElement[Any]]:
    """#681's three per-token cost terms, stated once for every surface that prices a window.

    The tile in `summary` and the per-group columns in the by-model / by-user / by-key breakdowns
    (#819) price traffic by the same rule, so the rule lives here once: three copies of a three-term
    expression is three places for a price change to land in one and not the others, and the tile and
    the tables then disagree about the same window — which is the one agreement a report has to keep.

    Cost = (cached x price_cached + max(0, prompt - cached) x price_in + completion x price_out) / 1M,
    with the prompt billed at the cached price when the engine reported no separate cached price.
    `max(a, b)` is the two-argument scalar form, which is the clamp #66's cache-blind rows need:
    a row claiming 999 cached tokens against a 100-token prompt bills 0 uncached, not -899.
    The prices arrive by outer join on (server_id, model_resolved) — a refusal has no server, an
    unpriced model has no row to price against, and `coalesce` turns either into 0 for every one of
    the three prices. Each term is per-token and carries the per-million divisor: dividing once over
    the sum would also work, but stating it per term is what keeps a future reader from adding a
    term in raw tokens and forgetting the divisor, which is exactly the error the first version of
    this made (it measured 11400.0 dollars where the answer was 0.0114).
    """
    cost_cached_term = (
        func.coalesce(RequestLog.cached_tokens, literal(0))
        * func.coalesce(ServerModel.cost_cached_in_per_mtok, ServerModel.cost_in_per_mtok, literal(0))
        / literal(1_000_000)
    )
    cost_uncached_term = (
        func.max(literal(0), func.coalesce(RequestLog.prompt_tokens, literal(0))
                 - func.coalesce(RequestLog.cached_tokens, literal(0)))
        * func.coalesce(ServerModel.cost_in_per_mtok, literal(0))
        / literal(1_000_000)
    )
    cost_out_term = (
        func.coalesce(RequestLog.completion_tokens, literal(0))
        * func.coalesce(ServerModel.cost_out_per_mtok, literal(0))
        / literal(1_000_000)
    )
    return cost_cached_term, cost_uncached_term, cost_out_term


async def summary(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
) -> dict:
    """Totals, fault rate, average latency/TTFT and token totals over the window.

    `errors` are faults (#125's failed rows minus #234's route gaps and #322's abandoned
    attempts), `unsupported` are the route gaps, and `error_rate` is faults over all rows — a
    chat-only server asked for a route it does not have moves `unsupported`, never the rate, and so
    does a caller that hung up mid-answer.

    `refusals` counts **callers the router turned away** (`_ADMISSION_ROWS`), which since #831 is not the
    same population as the digest wait buckets' `refused` column (`_NULL_SERVER_ROWS`): §9's token-count
    estimate is a 200 with no machine behind it, so it is out of this figure and in that column.
    """
    conds = _window([], since, user_id, until)
    # #1082: one aggregate query for the headline numbers. This was twelve separate SELECTs over the
    # same window, so a 30-day page scanned the ledger twelve times before the other tables even
    # started. The expressions are the same predicates the grouped views use, kept as SQL `case`
    # sums/avgs/counts over one pass.
    refusal_flag = case((
        and_(
            or_(RequestLog.status >= 400, RequestLog.error_class.is_not(None)),
            _NOT_ROUTER_OWNED, _NULL_SERVER_ROWS, _NOT_ROUTER_ANSWER,
        ), 1,
    ), else_=0)
    refusal_streamed_flag = case((
        and_(
            or_(RequestLog.status >= 400, RequestLog.error_class.is_not(None)),
            _NOT_ROUTER_OWNED, _NULL_SERVER_ROWS, _NOT_ROUTER_ANSWER,
            RequestLog.streamed.is_(True),
        ), 1,
    ), else_=0)
    row = (await db.exec(
        select(
            func.count(),
            func.coalesce(func.sum(_FAULT_FLAG), 0),
            func.coalesce(func.sum(_GAP_FLAG), 0),
            func.coalesce(func.sum(refusal_flag), 0),
            func.coalesce(func.sum(refusal_streamed_flag), 0),
            func.avg(RequestLog.latency_ms),
            func.avg(RequestLog.ttft_ms),
            func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
            func.coalesce(func.sum(RequestLog.completion_tokens), 0),
            func.coalesce(func.sum(RequestLog.cached_tokens), 0),
            func.coalesce(func.sum(case(
                (RequestLog.cached_tokens.is_not(None), RequestLog.prompt_tokens), else_=0,
            )), 0),
        ).select_from(RequestLog).where(*conds)
    )).one()
    (total, errors, unsupported, refusals, refusals_streamed, avg_lat, avg_ttft,
     in_tok, out_tok, cached_tok, cached_prompt_tok) = row
    total = int(total or 0)
    errors = int(errors or 0)
    unsupported = int(unsupported or 0)
    refusals = int(refusals or 0)
    refusals_streamed = int(refusals_streamed or 0)
    in_tok = int(in_tok or 0)
    out_tok = int(out_tok or 0)
    cached_tok = int(cached_tok or 0)
    cached_prompt_tok = int(cached_prompt_tok or 0)
    # #681: costs from stored prices and token counts, summed **in SQL** rather than row by row.
    #
    # A window is not small. This instance's 2026-11-04 ledger carried 140,742 rows in one hour (#338),
    # and the first version of this fetched all of them as tuples and looped in Python: two seconds of
    # CPU and 140k tuples held to answer four numbers that are one aggregate. The three terms come from
    # `_cost_terms()`, the one statement of the rule the breakdown tables price by (#819), so the tile
    # and the tables cannot drift apart on the same window.
    cost_cached_term, cost_uncached_term, cost_out_term = _cost_terms()
    cost_row = (await db.exec(
        select(
            func.coalesce(func.sum(cost_cached_term + cost_uncached_term + cost_out_term), literal(0)),
            func.coalesce(func.sum(cost_cached_term), literal(0)),
            func.coalesce(func.sum(cost_out_term), literal(0)),
        ).select_from(RequestLog)
        .outerjoin(ServerModel, (RequestLog.server_id == ServerModel.server_id)
                   & (RequestLog.model_resolved == ServerModel.model_id))
        .where(*conds)
    )).one()
    cost_total, cost_cached_input, cost_output = (float(v or 0.0) for v in cost_row)
    # Input is the whole prompt, cached or not, so it is the total minus the output half. Deriving it
    # rather than summing a third expression keeps the three figures mutually consistent by
    # construction: cost_total = cost_input + cost_output can no longer drift apart.
    cost_input = cost_total - cost_output
    return {
        "total": int(total),
        # #234: `errors` are faults, `unsupported` are the engine's "no such route" answers.
        # They are disjoint, and `errors + unsupported` is #125's failed count.
        "errors": int(errors),
        "unsupported": int(unsupported),
        "refusals": int(refusals),
        # #215: of those refusals, how many arrived on a streaming request (SSE or realtime).
        # `refusals - refusals_streamed` is the plain-HTTP half.
        "refusals_streamed": int(refusals_streamed),
        "error_rate": (errors / total) if total else 0.0,
        "avg_latency_ms": round(avg_lat, 1) if avg_lat is not None else None,
        "avg_ttft_ms": round(avg_ttft, 1) if avg_ttft is not None else None,
        "prompt_tokens": int(in_tok),
        "completion_tokens": int(out_tok),
        # #201: the whole billable volume in one number. `summary()` already summed both sides;
        # the dashboard needs the pair (and their sum) to price a window by eye.
        "total_tokens": int(in_tok) + int(out_tok),
        "cached_tokens": int(cached_tok),
        "uncached_tokens": int(in_tok) - int(cached_tok),
        # #786: the prompt tokens behind that cached slice. `cached_tokens / cache_reporting_prompt_tokens`
        # is the share the reporting engines achieved; `cached_tokens / prompt_tokens` is the fleet blend.
        "cache_reporting_prompt_tokens": int(cached_prompt_tok),
        # #681: costs from stored prices and token counts. USD, not scaled — a window of a few
        # thousand tokens reads as a few cents, which is what the maintainer asked to see.
        "cost_total": round(cost_total, 6),
        "cost_input": round(cost_input, 6),
        "cost_cached_input": round(cost_cached_input, 6),
        "cost_output": round(cost_output, 6),
    }


async def usage_over_time(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    bucket_hours: int = 1,
) -> list[dict]:
    """Request, fault and route-gap counts bucketed by hour over the window (for a bar chart).

    #234: `errors` are faults (`_is_fault` — #125's failed rows minus the gap rows), so a window in
    which the fleet was asked for a route it lacks does not read as an outage; `unsupported` carries
    that separately.
    """
    conds = _window([], since, user_id, until)
    # #1082: bucket in SQLite rather than pulling every row of a 30-day window into Python. One row
    # per bucket comes back instead; the epoch floor keeps the bucket boundaries UTC and matches the
    # old hour-floor/day-floor arithmetic.
    width_s = max(1, int(bucket_hours)) * 3600
    epoch = sql_cast(func.strftime("%s", RequestLog.ts), Integer)
    bucket_epoch = (epoch // width_s) * width_s
    rows = (await db.exec(
        select(
            bucket_epoch.label("bucket"),
            func.count(),
            func.coalesce(func.sum(_FAULT_FLAG), 0),
            func.coalesce(func.sum(_GAP_FLAG), 0),
        ).where(*conds).group_by(bucket_epoch).order_by(bucket_epoch)
    )).all()
    return [
        {
            "bucket": datetime.fromtimestamp(int(epoch_s), UTC),
            "count": int(count or 0),
            "errors": int(errors or 0),
            "unsupported": int(unsupported or 0),
        }
        for epoch_s, count, errors, unsupported in rows
    ]


async def minute_series(
    db: AsyncSession, *, minutes: int, user_id: int | None = None
) -> list[dict]:
    """Per-minute throughput/faults/route-gaps/latency buckets for the last `minutes` minutes (#120).

    Errors use `_is_fault` — #125's predicate (status >= 400 **or** a recorded error_class, which also
    captures status-0 transport failures) minus #234's route gaps, which are reported as
    ``unsupported`` beside them. Unlike ``usage_over_time`` this back-fills empty minutes with zero
    buckets: a graph needs a continuous timeline, and the final bucket is the (partial) current
    minute, which is what makes the dashboard graph live. Timestamps are tz-aware on both sides
    (UTCDateTime returns aware values on read, see models.utcnow).
    """
    last = utcnow().replace(second=0, microsecond=0)
    first = last - timedelta(minutes=minutes - 1)
    conds = _window([], first, user_id)
    rows = (
        await db.exec(select(
            RequestLog.ts, RequestLog.status, RequestLog.error_class, RequestLog.latency_ms
        ).where(*conds))
    ).all()
    buckets = {
        last - timedelta(minutes=offset): [0, 0, 0, 0.0, 0]  # count, errors, gaps, lat_sum, lat_n
        for offset in range(minutes)
    }
    for ts, status, cls, lat in rows:
        bucket = buckets.get(ts.replace(second=0, microsecond=0))
        if bucket is None:
            continue  # row outside the aligned bucket timeline (e.g. future-skewed ts)
        bucket[0] += 1
        if _is_gap(cls):
            bucket[2] += 1
        elif status >= 400 or cls is not None:
            bucket[1] += 1
        if lat is not None:
            bucket[3] += lat
            bucket[4] += 1
    return [
        {
            "minute": k,
            "count": v[0],
            "errors": v[1],
            # #234: reported beside `errors` so the dashboard line can show a capability gap as the
            # fact it is, instead of drawing it as engine trouble.
            "unsupported": v[2],
            "avg_latency_ms": round(v[3] / v[4], 1) if v[4] else None,
        }
        for k, v in sorted(buckets.items())
    ]


async def usage_by_server(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> list[dict]:
    conds = _window([], since, user_id, until)
    # #133: null-server rows are out-of-queue refusals, not a server's load. They enter
    # the fleet views (summary, timeline, errors_by_class) and never a per-server table.
    conds.append(RequestLog.server_id.is_not(None))
    # #234: `errors` are faults (`_FAULT_FLAG`), route gaps are the `unsupported` count beside them.
    err = _FAULT_FLAG
    rows = (
        await db.exec(
            select(
                RequestLog.server_id,
                Server.name,
                func.count(),
                func.sum(err),
                func.sum(_GAP_FLAG),
                func.avg(RequestLog.latency_ms),
            )
            .outerjoin(Server, RequestLog.server_id == Server.id)
            .where(*conds)
            .group_by(RequestLog.server_id, Server.name)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "server_id": sid,
            "server_name": name,
            "count": int(cnt),
            "errors": int(errs or 0),
            # #234: attempts this engine answered "no such route" to — a capability fact about the
            # host, deliberately not folded into `errors` above.
            "unsupported": int(uns or 0),
            "avg_latency_ms": round(avg, 1) if avg is not None else None,
        }
        for sid, name, cnt, errs, uns, avg in rows
    ]


async def usage_by_model(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> list[dict]:
    """Requests per model, and the money those requests cost (#819).

    The cost column prices each row by the stored per-model prices through `_cost_terms()`, the
    same join and the same rule the window tile uses, so adding the column down this table gives
    the tile's figure for the window. A model with no stored price reads 0, like the tile reads it:
    the join has nothing to price against, and 0 is that, not a claim the traffic was free.
    """
    conds = _window([], since, user_id, until)
    cost_cached_term, cost_uncached_term, cost_out_term = _cost_terms()
    rows = (
        await db.exec(
            select(
                RequestLog.model_requested,
                func.count(),
                func.coalesce(func.sum(cost_cached_term + cost_uncached_term + cost_out_term),
                              literal(0)),
            ).select_from(RequestLog)
            .outerjoin(ServerModel, (RequestLog.server_id == ServerModel.server_id)
                       & (RequestLog.model_resolved == ServerModel.model_id))
            .where(*conds)
            .group_by(RequestLog.model_requested)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    return [
        {"model": model, "count": int(cnt), "cost": round(float(cost or 0.0), 6)}
        for model, cnt, cost in rows
    ]


async def usage_by_user(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> list[dict]:
    """Requests + tokens grouped by the account that made them.

    Admins (``user_id=None``) see every account. A non-admin sees their own requests plus every
    request that landed on a server they own — the load on their servers — but #206 folds every
    account that is not the viewer into ONE masked row (`username` = `OTHER_USER`, `user_id` =
    None, `masked` = True): the owner keeps the figures they need (requests, errors, tokens, mean
    latency, and `account_count` = how many distinct accounts the bucket covers) without learning who
    those accounts are. A NULL ``user_id`` (a request made under a cached principal) surfaces as
    an anonymous row, and only for admins.

    #208: keyless traffic — a request admitted with no credential — has no account to group by, so
    it is reported as its own anonymous row (`anonymous` = True) for every viewer. Folding it into
    the masked bucket would report "another user" with `account_count` 0, which invents an account
    that does not exist; the owner still needs the count, because that traffic ran on their engine.
    Rows written before #208 existed carry no marker and keep their old grouping: an unattributed row
    is not assumed to have been keyless.
    """
    conds = _window([], since, user_id, until)
    err = _FAULT_FLAG  # #234: faults only; route gaps are the `unsupported` sum below
    cost_cached_term, cost_uncached_term, cost_out_term = _cost_terms()  # #819
    # Both branches are SQL *expressions*; SQLModel types a mapped attribute as its value type,
    # so the plain-column arm needs narrowing to the column-element type the `case` arm has.
    uid_expr: ColumnElement[Any]
    name_expr: ColumnElement[Any]
    if user_id is None:
        uid_expr, name_expr = (cast("ColumnElement[Any]", RequestLog.user_id),
                               cast("ColumnElement[Any]", User.username))
    else:
        # The keyless arm comes first: such a row has no account for the mask to name, and it is
        # the viewer's load either way — the marker, not a NULL, is what says so (#208).
        uid_expr = case(
            (RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS, _ANON_BUCKET),
            (RequestLog.user_id == user_id, RequestLog.user_id),
            else_=_OTHER_BUCKET,
        )
        name_expr = case(
            (RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS, ANONYMOUS_LABEL),
            (RequestLog.user_id == user_id, User.username),
            else_=OTHER_USER,
        )
    rows = (
        await db.exec(
            select(
                uid_expr,
                name_expr,
                func.count(),
                func.sum(err),
                func.sum(_GAP_FLAG),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
                func.coalesce(func.sum(RequestLog.cached_tokens), 0),
                # #819: the money this account's rows cost, by the stored prices and the same
                # three-way rule the window tile sums. Masked and anonymous rows price like any
                # other: the figure is the group's spend, and #206 withholds the identity, not
                # the load that identity caused.
                func.coalesce(func.sum(cost_cached_term + cost_uncached_term + cost_out_term),
                              literal(0)),
                func.avg(RequestLog.latency_ms),
                func.count(func.distinct(RequestLog.user_id)),
            )
            .outerjoin(User, RequestLog.user_id == User.id)
            .outerjoin(ServerModel, (RequestLog.server_id == ServerModel.server_id)
                       & (RequestLog.model_resolved == ServerModel.model_id))
            .where(*conds)
            .group_by(uid_expr, name_expr)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            # Both sentinels are reported as None: a masked row must not be linkable to an account,
            # and an anonymous row has no account to link to either (#208).
            "user_id": None if uid in (_OTHER_BUCKET, _ANON_BUCKET) else uid,
            "username": username,
            "masked": uid == _OTHER_BUCKET,
            # True for keyless traffic (#208) and, for an admin, for any row with no account behind
            # it — the template has always rendered that as "anonymous", so the flag makes the
            # rendering decision explicit rather than inferred from a missing name.
            "anonymous": uid == _ANON_BUCKET or uid is None,
            "account_count": int(accounts or 0),
            "count": int(cnt),
            "errors": int(errs or 0),
            # #234: an account's route-gap attempts, kept out of `errors` so the error figure says
            # "this account's requests failed", not "this account asked for a route nobody has".
            "unsupported": int(uns or 0),
            "prompt_tokens": int(ptok or 0),
            "completion_tokens": int(ctok or 0),
            "total_tokens": int((ptok or 0) + (ctok or 0)),
            "cached_tokens": int(cached or 0),
            "uncached_tokens": int(ptok or 0) - int(cached or 0),
            # #819: USD, rounded the way `summary` rounds the tile it agrees with.
            "cost": round(float(cost or 0.0), 6),
            "avg_latency_ms": round(avg, 1) if avg is not None else None,
        }
        for uid, username, cnt, errs, uns, ptok, ctok, cached, cost, avg, accounts in rows
    ]


async def usage_by_key(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> list[dict]:
    """Requests + tokens grouped by the API key that made them.

    Scoped the same way as ``usage_by_user``: admins see every key; a non-admin sees their own
    keys plus the traffic of other accounts that used a server they own — which #206 folds into
    one masked row (`key_name` = `OTHER_KEY`, `key_id` = None, `masked` = True, `key_count` =
    how many distinct keys it covers). A server owner keeps the load numbers; another tenant's key *label*
    is not theirs to read. A NULL ``key_id`` (a request with no key attribution) surfaces as an
    anonymous row, and only for admins.

    #208: a keyless request is *known* to have carried no key, so it gets its own anonymous row
    (`anonymous` = True) for every viewer instead of the masked one — the owner needs to see that
    strangers used their engine, and a masked row would promise a key that was never presented.

    #679: every row also carries the account that owns its key (`username` + `user_id`), so a
    surface can print "who, then which key" the way the request log does. The owner is reached
    through the key row (`ClientKey.user_id`), never through the ledger's own `user_id`: the key's
    owner is what makes the account nameable on the row the key belongs to, and it stays the key's
    answer even for a legacy row whose ledger attribution is NULL. The same #206 mask shapes the
    value — an admin sees every name, a non-admin sees `OTHER_USER` on the masked bucket and the
    anonymous label on keyless traffic — so the by-key table cannot become the surface that names
    a stranger the key label already withholds.
    """
    conds = _window([], since, user_id, until)
    err = _FAULT_FLAG  # #234: faults only; route gaps are the `unsupported` sum below
    cost_cached_term, cost_uncached_term, cost_out_term = _cost_terms()  # #819
    kid_expr: ColumnElement[Any]
    name_expr: ColumnElement[Any]
    owner_expr: ColumnElement[Any]
    if user_id is None:
        kid_expr, name_expr = (cast("ColumnElement[Any]", RequestLog.key_id),
                               cast("ColumnElement[Any]", ClientKey.name))
        owner_expr = cast("ColumnElement[Any]", ClientKey.user_id)
    else:
        kid_expr = case(
            (RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS, _ANON_BUCKET),
            (RequestLog.user_id == user_id, RequestLog.key_id),
            else_=_OTHER_BUCKET,
        )
        name_expr = case(
            (RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS, ANONYMOUS_LABEL),
            (RequestLog.user_id == user_id, ClientKey.name),
            else_=OTHER_KEY,
        )
        # The key's owner, masked on the same three-way split as the key's name: an anonymous row
        # has no account, a foreign row is `OTHER_USER`, and the viewer's own rows keep the name.
        owner_expr = case(
            (RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS, _ANON_BUCKET),
            (RequestLog.user_id == user_id, ClientKey.user_id),
            else_=_OTHER_BUCKET,
        )
    rows = (
        await db.exec(
            select(
                kid_expr,
                name_expr,
                owner_expr,
                func.count(),
                func.sum(err),
                func.sum(_GAP_FLAG),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
                func.coalesce(func.sum(RequestLog.cached_tokens), 0),
                # #819: the money this key's rows cost, by the stored prices and the same three-way
                # rule the window tile sums. A masked key prices like any other: #206 withholds the
                # label, not the load the label's owner caused.
                func.coalesce(func.sum(cost_cached_term + cost_uncached_term + cost_out_term),
                              literal(0)),
                func.avg(RequestLog.latency_ms),
                func.count(func.distinct(RequestLog.key_id)),
                User.username,
            )
            .outerjoin(ClientKey, RequestLog.key_id == ClientKey.id)
            .outerjoin(User, ClientKey.user_id == User.id)
            .outerjoin(ServerModel, (RequestLog.server_id == ServerModel.server_id)
                       & (RequestLog.model_resolved == ServerModel.model_id))
            .where(*conds)
            .group_by(kid_expr, name_expr, owner_expr, User.username)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "key_id": None if kid in (_OTHER_BUCKET, _ANON_BUCKET) else kid,
            "key_name": name,
            "masked": kid == _OTHER_BUCKET,
            # No key on this row: keyless traffic (#208), or a legacy row the router never
            # attributed to one. Either way the label says "anonymous", never a key someone else owns.
            "anonymous": kid == _ANON_BUCKET or kid is None,
            # #679: the account behind the key. A masked row says "another user" — the same rule
            # `_request_row` applies per row — and a keyless or legacy row has no account at all,
            # so both read as an empty owner rather than a stranger's name.
            "username": (
                OTHER_USER if kid == _OTHER_BUCKET
                else (None if kid == _ANON_BUCKET else username)
            ),
            "user_id": None if owner in (_OTHER_BUCKET, _ANON_BUCKET) else owner,
            "key_count": int(keys or 0),
            "count": int(cnt),
            "errors": int(errs or 0),
            # #234: this key's route-gap attempts, out of `errors`. A key whose client keeps asking
            # a chat-only host for speech shows up here, not as a failing key.
            "unsupported": int(uns or 0),
            "prompt_tokens": int(ptok or 0),
            "completion_tokens": int(ctok or 0),
            "total_tokens": int((ptok or 0) + (ctok or 0)),
            "cached_tokens": int(cached or 0),
            "uncached_tokens": int(ptok or 0) - int(cached or 0),
            # #819: USD, rounded the way `summary` rounds the tile it agrees with.
            "cost": round(float(cost or 0.0), 6),
            "avg_latency_ms": round(avg, 1) if avg is not None else None,
        }
        for kid, name, owner, cnt, errs, uns, ptok, ctok, cached, cost, avg, keys, username in rows
    ]


async def recent_activity(
    db: AsyncSession, *, user_id: int | None = None, limit: int = 25
) -> list[dict[str, Any]]:
    """The dashboard's newest-first attempt table, in the row shape every per-request surface uses.

    #679: this table named the model and the machine and nothing else, so the same twelve attempts
    read as a different question on the dashboard than on the request log — the log could say *who*,
    via which key, and the dashboard could not. It now joins the account and the key label through
    the row's own `user_id`/`key_id`, the same two outer joins `recent_requests` and `request_detail`
    make, which is why a key deleted last week still reads under the name its owner gave it.

    Rows come out of `_request_row`, the one function that decides what a viewer may see about a
    request. That is not decoration: a dashboard that built its own identity cells would be a second
    answer to #206, and #717 is the record of what those cost. Today the answer is that nothing here
    is masked, because the scope below is the viewer's own account — a non-admin sees their own rows,
    and an admin passes `user_id=None` and reads names (#194). Passing the scope through anyway is
    what keeps that true by construction: if this page's scope ever widens to servers the viewer
    owns, the shape the request log already has, the mask arrives with it instead of having to be
    remembered here.
    """
    stmt = (
        select(RequestLog, ClientKey.name, User.username, Server.name, Server.owner_id,
               Server.engine_type, Server.display_name, RelayServer.name,
               RelayServer.display_name)
        .outerjoin(ClientKey, RequestLog.key_id == ClientKey.id)
        .outerjoin(User, RequestLog.user_id == User.id)
        .outerjoin(Server, RequestLog.server_id == Server.id)
        .outerjoin(RelayServer, RequestLog.relay_server_id == RelayServer.id)
        .order_by(RequestLog.id.desc())
        .limit(limit)
    )
    if user_id is not None:
        stmt = stmt.where(RequestLog.user_id == user_id)
    return [
        _request_row(
            log, key_name=key_name, username=username, server_name=server_name,
            pinned_name=None, server_owner_id=server_owner_id, user_id=user_id,
            engine_type=engine_type, server_display_name=server_display_name,
            relay_server_name=relay_server_name,
            relay_server_display_name=relay_server_display_name,
        )
        for (log, key_name, username, server_name, server_owner_id, engine_type,
             server_display_name, relay_server_name, relay_server_display_name)
        in (await db.exec(stmt)).all()
    ]


async def errors_by_class(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 12, server_ids: list[int] | None = None,
) -> list[dict]:
    """Failed attempts grouped by `error_class` (#125): count, the status codes it produced,
    and when it last happened — the "what is actually failing, and how often" view the
    aggregate error-rate percentage cannot give.

    Engine-attempt classes are `upstream_5xx` / `upstream_4xx` / `transport_error` /
    `upstream_timeout` (#432: the head wait ran out on a machine that was working) /
    `warm_probe_failed`; a failed row without a class (pre-dispatch aborts) groups under
    "other". Out-of-queue refusals (#133) surface with their refusal class
    (`model_unavailable` / `model_warming` / `model_load_failed` / `model_swap_cooldown` #333 /
    `server_offline` / `queue_full` / `queue_timeout`) on null-server rows; with `server_ids` set
    they drop out — a refusal is the fleet's admission decision, not one server's failure (see
    `_failed`).
    """
    conds = _failed(_window([], since, user_id, until))
    if server_ids is not None:
        conds.append(RequestLog.server_id.in_(server_ids))
    stmt = (
        select(
            RequestLog.error_class, func.count(), func.min(RequestLog.status),
            func.max(RequestLog.status), func.max(RequestLog.ts),
        )
        .where(*conds)
        .group_by(RequestLog.error_class)
        .order_by(func.count().desc())
        .limit(limit)
    )
    out: list[dict] = []
    for cls, n, lo, hi, last in (await db.exec(stmt)).all():
        out.append({
            "error_class": cls or "other",
            "count": int(n),
            "statuses": f"{lo}" if lo == hi else f"{lo}–{hi}",
            "last_ts": last,
        })
    return out


async def refusals_by_model(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 12,
) -> list[dict]:
    """Out-of-queue refusals (#133) grouped by the model/profile name the client asked for:
    refusal count per class and the last occurrence — the per-model refusal rate the hourly
    error timeline motivates but cannot attribute by itself. A refused virtual model pick
    is keyed by the profile name (the refusal happened before the profile's members were
    consulted), which is exactly what "which profile is capacity-starved?" needs.

    #341 adds the admission note to the group key, so a group is one *answer* rather than one name:
    the same model refused because one host was at its cap is not the same problem as the same model
    refused because no server advertises it. `proxy/admission` renders an identical admission as an
    identical string, which is what collapses a storm of thousands of rows into one aggregate row
    instead of thousands of near-identical ones. Rows are ranked by count and cut at `limit` groups —
    a name refused three different ways now takes three rows, which is the point of the column.
    """
    conds = _failed(_window([], since, user_id, until))
    # #133 rows carry no server (see `_failed`), and #831 (option A) keeps the capacity word: this table
    # answers "which profile is capacity-starved?", so §9's estimate row — a 200 the caller won — is out,
    # exactly as it is out of `summary`'s `refusals` above. The slotted-population reading of the same
    # column (`_NULL_SERVER_ROWS`) is only ever the digest's wait buckets, which have no per-name half.
    conds.append(_ADMISSION_ROWS)
    # #215: the transport half of each group, so a stream-only refusal family cannot hide inside a
    # blended count — `streamed` is how many of the group arrived on a streaming request.
    streamed = case((RequestLog.streamed.is_(True), 1), else_=0)
    stmt = (
        select(
            RequestLog.model_requested, RequestLog.error_class, RequestLog.admission_note,
            func.count(), func.max(RequestLog.ts), func.sum(streamed),
        )
        .where(*conds)
        .group_by(RequestLog.model_requested, RequestLog.error_class, RequestLog.admission_note)
        .order_by(func.count().desc())
        .limit(limit)
    )
    out: list[dict] = []
    for model, cls, note, n, last, n_streamed in (await db.exec(stmt)).all():
        out.append({
            "model": model or "—", "error_class": cls or "other", "count": int(n),
            # #341: null means the router recorded nothing — a row from before the column, or an
            # admission that excluded no host. Shown as such, never as an empty string (#66).
            "admission_note": note,
            "streamed": int(n_streamed or 0),
            "last_ts": last,
        })
    return out


async def recent_errors(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit_per_server: int = 3, scan_limit: int = 400, server_ids: list[int] | None = None,
) -> dict[int, list[dict]]:
    """Most recent failed attempts per server (#125): `server_id` -> at most
    `limit_per_server` rows `[{ts, model, status, error_class}]`, newest first.

    One bounded scan of the window's failures grouped in Python — sized for the server-card
    mini-tables, which answer "this server is degraded: what did it fail on, and when?".
    """
    conds = _failed(_window([], since, user_id, until))
    if server_ids is not None:
        conds.append(RequestLog.server_id.in_(server_ids))
    stmt = (
        select(
            RequestLog.server_id, RequestLog.ts, RequestLog.model_requested,
            RequestLog.status, RequestLog.error_class,
        )
        .where(*conds)
        .order_by(RequestLog.id.desc())
        .limit(scan_limit)
    )
    out: dict[int, list[dict]] = {}
    for server_id, ts, model, status, cls in (await db.exec(stmt)).all():
        if server_id is None:
            continue  # no server to attribute a pre-dispatch failure to
        bucket = out.setdefault(server_id, [])
        if len(bucket) < limit_per_server:
            bucket.append({"ts": ts, "model": model, "status": status, "error_class": cls})
    return out


async def _visible_servers(db: AsyncSession, *, user_id: int | None, is_admin: bool) -> list[Server]:
    """The servers this viewer may see: the ones they own, plus any shared with everybody or with
    them specifically (#206). One query for the fleet views that need it, because the server table,
    the live tiles and the queue reader must answer the visibility question the same way — a figure
    that a viewer may not see must not reach them through a different door.
    """
    stmt = select(Server).where(Server.deleted_at.is_(None)).order_by(Server.id)
    if not is_admin:
        # A user sees servers they own plus any shared to them (scope=all or a specific grant).
        granted = (
            select(ServerUser.server_id)
            .where(ServerUser.server_id == Server.id, ServerUser.user_id == user_id)
            .exists()
        )
        stmt = stmt.where(or_(
            Server.owner_id == user_id,
            Server.share_scope == ShareScope.all,
            granted,
        ))
    return list((await db.exec(stmt)).all())


async def server_is_visible(db: AsyncSession, server_id: int, *, user_id: int | None, is_admin: bool) -> bool:
    """Whether this viewer may see this one server's identity at all (#206, #962).

    The single-row form of :func:`_visible_servers`, for surfaces that resolve one target rather than
    a fleet — the routing blacklist names the machine its caller excluded, and an entry can be created
    by `server_id` over REST, so a stranger can put an id in a row and read the name back off it
    (#962). The three ways to qualify are deliberately the fleet rule's three: the viewer owns it, it
    is shared with everybody, or a specific grant names this account. A second, looser copy of the
    rule is how a name gets through a door that the Servers and Analytics pages close.

    A tombstoned row is judged by the same predicate: it is no longer in `_visible_servers`, and its
    grants were removed with it, so a stranger cannot read a deleted machine's name either. The
    caller's own tombstoned server still qualifies by ownership, which is what keeps the Profile
    page's own entries readable and removable.
    """
    if is_admin:
        return True
    granted = (
        select(ServerUser.server_id)
        .where(ServerUser.server_id == Server.id, ServerUser.user_id == user_id)
        .exists()
    )
    found = await db.exec(
        select(Server.id).where(
            Server.id == server_id,
            or_(Server.owner_id == user_id, Server.share_scope == ShareScope.all, granted),
        )
    )
    return found.first() is not None


async def server_status(db: AsyncSession, *, user_id: int | None, is_admin: bool) -> list[dict]:
    """Live per-server view: DB status + in-memory active/queued + EWMA metrics.

    Each row says whether the viewer *owns* it (`owned`), and for a server merely shared with
    them the owner's own fields (#206) come back as ``None`` rather than a value or a zero —
    `GET /admin/api/v1/servers` already refuses a foreign server outright, so the analytics
    surfaces must not answer "how is someone else's engine configured and how loaded is it".
    Rows carry both `name` (the addressing slug) and `display_name` (#207, may be None); renderers
    show the label when present and the slug alongside, never the label in place of the slug.
    """
    servers = await _visible_servers(db, user_id=user_id, is_admin=is_admin)

    owner_ids = {s.owner_id for s in servers}
    owner_names = (
        {u.id: u.username for u in (await db.exec(select(User).where(User.id.in_(owner_ids)))).all()}
        if owner_ids else {}
    )

    out: list[dict] = []
    for s in servers:
        sched = scheduler_registry.peek(s.id)
        m = metrics_registry.peek(s.id)
        row = {
            "id": s.id,
            "name": s.name,
            # #207: the operator's label beside the slug — the stats tables render it so a
            # dashboard reads "Studio Mac" instead of a generated slug. Not withheld (#206):
            # `name` is already visible to a grantee, and a label is no more revealing than it.
            "display_name": s.display_name,
            # #194: nulled below with the rest of the owner-only set — how the router reaches this
            # engine (direct vs tunnel agent) is part of how it is set up.
            "connect_mode": s.connect_mode.value,
            "status": s.status.value,
            # #537: the badge's own word and its tooltip, from the same two functions the templates
            # call. `dashboard.js` used to carry its own copy of the degraded → "unreachable" mapping
            # and of the tooltip sentence, so a translated page said the translated sentence on first
            # paint and English five seconds later. The enum value stays in `status` for the CSS class
            # and for any consumer that wants the internal state (#115).
            "status_label": status_display(s.status),
            "status_note": status_note(s.status),
            # #348: the enable flag travels beside the health status, and it is deliberately **not**
            # in `OWNER_ONLY_SERVER_FIELDS`. #245 settled that disabling leaves `status` alone, and #937
            # ruled what else the switch stops: a disabled machine is not probed and not discovered, so
            # the status here is the last probe's answer rather than a current one, and a row that
            # carries only `status` reads `online` for a machine the owner took out of rotation.
            # The Servers page had to be the only place that said otherwise. A grantee already
            # sees this badge on the Servers page, so withholding it here would be the leak's mirror:
            # the one fact a grantee needs to know about a server they route to.
            "enabled": s.enabled,
            # #277/#289: which stopped it. An owner's switch, the private-URL guard and the
            # engine-address guard need different sentences and different fixes, so the cause is
            # carried rather than folded into one badge, exactly as the Servers page renders it.
            "disabled_by_guard": s.disabled_by_guard,
            # The guard's own reason, when it recorded one (#277's private-address note, #289's
            # resolved address). Already visible to a grantee on the Servers page, so the tooltip
            # there and the tooltip here can say the same thing.
            "guard_reason": s.guard_reason,
            # The badge's own two words, worked out from the fields above by the same two functions
            # the templates call. Carrying them rather than letting `dashboard.js` keep a third copy
            # of a sentence about the switch's or #277's behaviour is #204's rule applied to the poll: the
            # Servers card, the stats table and the 5-second refresh cannot disagree about what a
            # stopped engine says. Both stay None while the server is enabled — there is nothing to
            # say, and a JS falsiness check is the whole of the poll's logic.
            "disable_label": None if s.enabled else disable_label(s.disabled_by_guard),
            # Not the owner-only null-out list (#206): who stopped a server, and what that does to a
            # request sent there now, is the one fact a grantee needs before sending one.
            "disable_note": None if s.enabled else disable_note(
                s.disabled_by_guard, s.guard_reason, s.owner_id == user_id
            ),
            # #206: what the viewer may inspect. `owned` is False exactly for a server they only
            # have shared with them, and every field below it then reads None instead of a value.
            "owned": sees_server_detail(s.owner_id, user_id, is_admin),
            "node_type": s.node_type.value,
            "max_concurrent": s.max_concurrent,
            # #98: single-model mode + the model currently being batched, so a dashboard can
            # see why an enabled server shows queued requests while slots are free.
            "single_model_mode": s.single_model_mode,
            "serving_model": sched.current_model if sched else None,
            "owner_id": s.owner_id,
            "owner": owner_names.get(s.owner_id),
            "active": sched.active if sched else 0,
            "queued": sched.queued if sched else 0,
            # #333: what the router has recently made this machine do — swaps it caused, candidates
            # the swap cooldown passed over, and how many models are held out of a reload right now.
            # Live like the two above, and the operator's answer to "why am I getting 503s".
            **_swap_counters(s.id),
            # #470: what this machine could *begin*, per model — #397's projection, in the same shape
            # the dispatcher reads it. The ledger has carried `backlog_alt_startable` since #397 and on
            # the live fleet answered `unknown` for every idle-fill case (#470: 73 rows, then 76), with
            # no way from outside to tell "no fact for this pair" from "the shadow asked another
            # machine". An empty map is the readable version of that finding — it means the projection
            # holds no claim for this machine at all, which on an opaque engine is the honest answer and
            # on one that publishes load state after serving turns is a gap to chase. Never a fabricated
            # `loadable`: #375's rule that absence is not a state holds on the read too.
            "startability": scheduler_registry.startability_snapshot(s.id),
            "ewma_ttfb_ms": round(m.ewma_ttfb_ms, 1) if m and m.ewma_ttfb_ms is not None else None,
            "ewma_latency_ms": round(m.ewma_latency_ms, 1) if m and m.ewma_latency_ms is not None else None,
            "ewma_tps": round(m.ewma_tps, 1) if m and m.ewma_tps is not None else None,
            "error_rate_1h": round(m.error_rate_1h(), 3) if m else 0.0,
        }
        if not row["owned"]:
            # A withheld figure stays None rather than degrading to 0 — an unknown load must not
            # read as an idle server, and a shared server's owner username is not the grantee's
            # to know (#206). `GET /live` and `/dashboard` return the same trimmed rows.
            for key in OWNER_ONLY_SERVER_FIELDS:
                row[key] = None
        out.append(row)
    return out


async def queue_backlog(db: AsyncSession, *, user_id: int | None, is_admin: bool) -> dict:
    """Who is waiting, for which model, and how long the longest of them has waited (#314).

    The scheduling model the maintainer set (#315) asks for the backlog **per model** — "we are
    getting a backlog of requests for this model" — rather than a queue depth per machine, and
    #312's replication rule and #315's dispatch trigger are both meant to read this. It is a live
    snapshot of the scheduler's heaps, not history: what happened is already in the ledger as
    refusal rows (#133), and a load decision needs the present, not the past. Each machine's row
    also carries #333's swap counters, because the other reason a machine holds a backlog it is not
    draining is that its cooldown says stay on the current model.

    #206's withholding applies per server, and here it bites: a machine the viewer does not own
    reports no load figure anywhere else in the fleet views, so its waiters are *left out* of the
    count rather than masked into it — a number built from invisible machines would still be a
    number about them. A model whose whole backlog sits on such machines is therefore absent from
    the list, not reported as zero: for a viewer who cannot see that machine's load, silence is the
    honest answer.
    """
    servers = {s.id: s for s in await _visible_servers(db, user_id=user_id, is_admin=is_admin)}
    models: list[dict] = []
    for row in scheduler_registry.backlog_by_model():
        visible = [
            s for s in row.servers
            if s.server_id in servers
            and sees_server_detail(servers[s.server_id].owner_id, user_id, is_admin)
        ]
        if not visible:
            continue
        models.append({
            "model": row.model,
            "waiting": sum(s.waiting for s in visible),
            "oldest_wait_s": max(s.oldest_wait_s for s in visible),
            "servers": [
                {
                    "id": s.server_id,
                    "name": servers[s.server_id].name,
                    # #207: the operator's label beside the slug, as every fleet table renders it.
                    "display_name": servers[s.server_id].display_name,
                    "waiting": s.waiting,
                    "oldest_wait_s": s.oldest_wait_s,
                    # #333: why a machine with free slots can be refusing this model — the swaps it
                    # has caused and the candidates its swap cooldown has passed over. Only owners
                    # reach this row at all (the filter above), so this is load state they own.
                    **_swap_counters(s.server_id),
                }
                for s in visible
            ],
        })
    # The registry's urgency order survives the visibility filter: longest-waiting model first.
    return {"total_waiting": sum(m["waiting"] for m in models), "models": models}


async def realtime_session_rows(db: AsyncSession, *, user_id: int | None, is_admin: bool) -> list[dict]:
    """Live realtime sockets per client key (#270), newest-load first.

    These are load the scheduler's counters cannot show: an idle session holds no slot and queues
    nothing, so the in-flight and queued tiles can read empty while a key is holding several sockets
    open on the fleet. Showing them per key is what makes the cap's effect visible to an operator and
    tells them which key to revoke.

    Scoped by key **ownership**, not by server: a realtime session belongs to a key, and a key that is
    somebody else's is not this viewer's to name (#206's rule — the identity behind a figure is
    withheld, so a foreign key's rows are dropped rather than masked). A non-admin's total therefore
    counts only their own keys' sessions.
    """
    counts = live_sessions_per_key()
    if not counts:
        return []
    keys = list((await db.exec(select(ClientKey).where(ClientKey.id.in_(list(counts))))).all())
    owner_ids = {k.user_id for k in keys}
    owners = (
        {u.id: u.username for u in (await db.exec(select(User).where(User.id.in_(owner_ids)))).all()}
        if owner_ids else {}
    )
    rows = [
        {
            "key_id": k.id,
            "key_name": k.name,
            "owner_id": k.user_id,
            "owner": owners.get(k.user_id),
            "sessions": counts.get(k.id, 0),
        }
        for k in keys
        if counts.get(k.id, 0) > 0 and (is_admin or k.user_id == user_id)
    ]
    rows.sort(key=lambda r: (-r["sessions"], str(r["key_name"])))
    return rows


def your_in_flight(user_id: int) -> int:
    """How many of the viewer's **own** requests are in flight right now, on any machine (#763).

    The Dashboard's other live tiles answer a different question: they sum each visible server's
    `active`, which is traffic on the servers the viewer *owns* — and a server shared with them reports
    no live figures at all (#206), so for a non-admin those tiles say nothing about requests the viewer
    is making on someone else's engine. This is the complementary figure: the requests attributed to
    this account, wherever they are being served.

    Nothing here is withheld, because the subject is the viewer's own traffic rather than another
    owner's machine — the same reasoning `realtime_session_rows` uses when it scopes by key ownership
    instead of by server. A request made with no credential (#208) has no account and belongs to no
    one's tile.
    """
    return scheduler_registry.active_for_user(user_id)


# --------------------------------------------------------------------------- routing analytics (§11)
# Columns a routing report aggregates over, in a fixed tuple order.
# `error_class` (#204) lets a per-server row count failures the way every fleet view does:
# `status >= 400` misses a transport failure where the engine never answered (status 0).
_ROUTING_COLS = (
    RequestLog.status, RequestLog.latency_ms, RequestLog.ttft_ms, RequestLog.queue_wait_ms,
    RequestLog.prompt_tokens, RequestLog.completion_tokens, RequestLog.pin_state,
    RequestLog.model_status, RequestLog.error_class,
    # #486: the engine's reported cached count, so a prefill rate built from these rows counts
    # only the tokens it had to compute. Appended, so every existing index constant still points
    # at the same column.
    RequestLog.cached_tokens,
    # #436: and the same again for what the prefill denominator actually is. A streamed attempt has a
    # first token the router timed; a non-streamed one has no such boundary at all (its `ttft_ms` is its
    # `latency_ms`), so the two kinds of sample are only comparable if a surface can tell them apart.
    RequestLog.streamed,
    # #620 (ruling 23071): the hosting family, because on a family that stamps the first token before
    # prefill completes there is no prefill clock to build a rate from at all. Appended, as ever, so the
    # indices above still name the columns they always did.
    Server.engine_type,
)
_ST, _LAT, _TTFT, _QUEUE, _PROMPT, _COMPL, _PIN, _MSTAT, _ERRCLS, _CACHED, _STREAMED, _ENGINE = range(12)


def _mean(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


# --------------------------------------------------------------------------- #334's pre-warm readers
# Two reads over the ledger for a decision the router makes about itself, off the request path and
# once per pre-warm cadence. Both take the module's one spelling of *served* (`_SERVED_ROWS`, #614) plus
# server attribution:
#
# * Demand must be what clients actually ran. A refusal or a route gap is not evidence a model is
#   popular, and #334's whole rule is that the target is measured rather than guessed.
# * The two readers must not see the router's own pre-warm rows. Otherwise a load the router paid for
#   reports itself as demand and as load history, and a model nobody asks for keeps earning its next
#   pre-warm — a feedback loop wearing a measurement. These two calls are the only ledger reads here
#   that skip `_window`, which is where that exclusion normally lives, so it has to be inside the
#   predicate: the `error_class IS NULL` half of `_SERVED_ROWS` is what keeps a `prewarm_load` row out,
#   and it does so whether or not that load succeeded.

_SERVED = and_(RequestLog.server_id.is_not(None), _SERVED_ROWS)


async def most_used_models(
    db: AsyncSession, *, since: datetime, limit: int
) -> list[tuple[str, int]]:
    """The engine models the fleet actually served most inside `since` → `now`, newest first by count.

    #334's demand input: a router-wide count and nothing else — no session history, no per-user
    signal, no prediction. Counted on `model_resolved` rather than `model_requested` because the
    answer must name the engine model a machine would load, and a virtual model or alias is not
    one. Ties break on the model id so a cadence ranks the same list twice rather than alternating.
    """
    rows = (
        await db.exec(
            select(RequestLog.model_resolved, func.count())
            .where(_SERVED, RequestLog.ts >= since, RequestLog.model_resolved.is_not(None))
            .group_by(RequestLog.model_resolved)
            .order_by(func.count().desc(), RequestLog.model_resolved)
            .limit(limit)
        )
    ).all()
    return [(str(model), int(count)) for model, count in rows if model is not None]


async def median_warm_gate_ms(
    db: AsyncSession, *, server_id: int, model: str, since: datetime
) -> int | None:
    """What this (server, model) pair's own loads have cost it, as a median of `warm_gate_ms`.

    The price #334 caps a pre-warm against. Read from served rows on this pair whose gate window was
    non-zero — a zero means the model was already resident and says nothing about what a load costs —
    so a pair this router has never loaded on request is `None`, meaning *unpriced* rather than free
    (#66). A median, not a mean: one outlier load on a 26 B model must not make the pair look cheap
    on average while its typical load is over the cap, and `monitor/thrash.py` prices the same column
    the same way.
    """
    values = (
        await db.exec(
            select(RequestLog.warm_gate_ms).where(
                _SERVED,
                RequestLog.server_id == server_id,
                RequestLog.model_resolved == model,
                RequestLog.warm_gate_ms.is_not(None),
                RequestLog.warm_gate_ms > 0,
                RequestLog.ts >= since,
            )
        )
    ).all()
    gates = [int(v) for v in values if v is not None]
    if not gates:
        return None
    return int(median(gates))


# #216: a generation rate only means something when the sample actually produced text.
# A one-token reply measures scheduling, not generation — 1 token in a 40 ms decode window reads
# as 25 tok/s — and a load-test or probe run answers with exactly such replies, so a freshly probed
# server could be ranked on noise. Samples under this completion-token floor are excluded from the
# decode and output rates *and* from their sample counts, which is what lets a page say which of the
# two reasons a rate is missing: not enough served requests, or nothing that generated.
#
# It applies to every averaged generation rate (`speed_report` and `_routing_metrics` alike) so two
# surfaces cannot call the same name two different measurements — the drift #204 exists to prevent.
# Per-request rates are the exception: a ledger row's own decode rate is a fact about that request,
# however short its reply was, so `_derived` stays ungated.
SPEED_MIN_TEXT_TOKENS = 8


def _uncached_prompt(prompt_tokens: int | None, cached_tokens: int | None) -> int | None:
    """#486: the prompt tokens an engine actually had to compute, for any prefill rate.

    ``prompt_tokens`` is the engine's own count of the prompt, which **includes everything it
    served from its prefix cache**. Those tokens cost no computation, so the whole prompt over
    time to first token prints a rate the hardware never achieved — and the error grows with how
    much a fleet repeats a long system prompt, which is exactly the traffic pattern that fills a
    cache. Every prefill figure the router shows goes through here so the name cannot mean two
    things on two pages.

    Three cases the callers share:

      * ``cached_tokens`` is None — the engine reports no cached count at all (LM Studio reports
        none, #437) — so the whole prompt is used. That is the best estimate available, not a
        measured uncached count, and any surface quoting the rate says which it is.
      * a cached count above the prompt (a broken engine report) clamps to 0 rather than
        producing a negative rate.
      * a prompt served entirely from cache gives 0, which callers skip: a request with nothing to
        prefill measures a cache lookup, not prefill, so it has no prefill rate to average.
    """
    if not prompt_tokens:
        return None
    if cached_tokens is None or cached_tokens <= 0:
        return prompt_tokens
    return max(prompt_tokens - cached_tokens, 0)


def _derived(
    *, latency_ms, ttft_ms, queue_wait_ms, prompt_tokens, completion_tokens, cached_tokens=None,
    streamed: bool | None = None, engine_type: str | None = None,
) -> dict:
    """Derived per-request timings and rates from the primitives we reliably capture.

    ``prefill_ms`` is the engine-side time to first token (queue wait is measured
    separately, so TTFT already excludes it). ``decode_ms`` is the generation window
    (first token → last token). Rates are only produced when their inputs exist, so a
    stream that omits usage simply leaves the token-based rates as ``None``.

    A prefill figure needs a window that really is the prompt's computation, and #620's ruling 23071
    says two things break that. A non-streamed attempt has no first token for the router to time, and
    the ledger writes its ``ttft_ms`` as its ``latency_ms``, so the window contains the reply and the
    reply's length sits in the denominator (#436). And on a family that answers with its first token
    before prefill has completed — Strata, on #620's measurement — the window closes before the work
    does. Either way the rate is fiction rather than a small number, so **neither figure is reported**:
    ``prefill_ms`` goes with ``prefill_tps`` because a duration is the same claim in milliseconds, and
    what remains honest is ``ttft_ms``, the row's own first-token time. Decode has refused one-piece
    rows all along; this is that rule applied to the denominator, whose numerator #486 had already
    fixed twice.

    The prefill rate is measured on ``_uncached_prompt`` (#486), not on the reported prompt, so
    a request whose prompt was mostly cache reads as the short computation it was.

    ``streamed=None`` means the caller does not know which shape the request was, and keeps the figures
    rather than refusing them: an unknown shape is not a measured failure. Every surface that reads a
    ledger row passes the column, so on the admin surfaces this branch is only what a hand-built call
    gets.
    """
    prefill_clock = streamed is not False and prefill_clock_for(engine_type)
    prefill_ms = ttft_ms if prefill_clock else None
    decode_ms = None
    if latency_ms is not None and ttft_ms is not None and latency_ms > ttft_ms:
        decode_ms = latency_ms - ttft_ms
    prefill_tps = None
    computed_prompt = _uncached_prompt(prompt_tokens, cached_tokens)
    if computed_prompt and prefill_ms and prefill_ms > 0:
        prefill_tps = round(computed_prompt / (prefill_ms / 1000.0), 1)
    decode_tps = None
    if completion_tokens and decode_ms and decode_ms > 0:
        decode_tps = round(completion_tokens / (decode_ms / 1000.0), 1)
    output_tps = None
    if completion_tokens and latency_ms and latency_ms > 0:
        output_tps = round(completion_tokens / (latency_ms / 1000.0), 1)
    return {
        "prefill_ms": prefill_ms, "decode_ms": decode_ms,
        "prefill_tps": prefill_tps, "decode_tps": decode_tps, "output_tps": output_tps,
    }


def _routing_metrics(rows: list[tuple]) -> dict:
    """Pin/warmth effectiveness and latency/throughput breakdown over request rows.

    Effectiveness is measured over *served* dispatches — `_is_served`, the Python twin of `_SERVED_ROWS`
    (#614), so an attempt whose engine never answered is in no denominator here — because a failed pinned
    attempt must not masquerade as a warm hit, and because `avg_latency_ms` is taken over this same list
    while a status-0 row carries the whole attempt's wall time. `errors` are faults and `unsupported` are
    route gaps (#234), so every view built here — fleet, per-server, per-model, per-(server,model) —
    quotes the same two numbers the fleet aggregates do.
    """
    served = [r for r in rows if _is_served(r[_ST], r[_ERRCLS])]
    # #204: the failed-attempt count and token totals join the same report. Errors follow
    # `_faults`'s predicate, so a status-0 transport failure (error_class set, engine never
    # answered) counts here exactly as it does in the fleet aggregates. #234: the gap-shaped
    # classes are the `unsupported` count beside it, so a per-server row's error figure answers
    # "is this engine failing?" — a chat-only host asked for speech moves `unsupported` only.
    errors = sum(1 for r in rows if _is_fault(r[_ST], r[_ERRCLS]))
    unsupported = sum(1 for r in rows if _is_gap(r[_ERRCLS]))
    pin = {"hit": 0, "created": 0, "renewed": 0, "sticky": 0}
    warm = {"ready": 0, "loading": 0, "unloaded": 0}
    for r in served:
        if r[_PIN] in pin:
            pin[r[_PIN]] += 1
        if r[_MSTAT] in warm:
            warm[r[_MSTAT]] += 1
    prior_pin = pin["hit"] + pin["renewed"]  # requests that had a pin at dispatch
    warm_total = sum(warm.values())
    # #486: the numerator is the prompt minus what the engine served from its own prefix cache, so this
    # answers "how fast did it compute the tokens it had to", not "how many tokens were named". A request
    # whose whole prompt was cached contributes nothing: there was no prefill to measure, and its first
    # token is a cache lookup.
    #
    # #620 (ruling 23071) is the denominator's turn, and it refuses two kinds of row. A request answered
    # in one piece has no first token the router timed — its `ttft_ms` is its `latency_ms`, so its rate is
    # the prompt over a window that contains the reply (question 1; #436 measured those rows at a fleet
    # mean of 302.3 tok/s against 17,726.3 for streamed rows of the same prompts). And on a family that
    # stamps the first token before prefill completes the window closes before the work does, so no row
    # from that machine is a prefill sample at all (question 2). Both refusals are counted rather than
    # dropped, because a rate that silently loses coverage reads as a sound measurement of less traffic
    # — and this report carried no basis count of any kind before it.
    prefill_vals: list[float] = []
    refused_non_streamed = 0
    refused_no_clock = 0
    for r in served:
        computed = _uncached_prompt(r[_PROMPT], r[_CACHED])
        if not (computed and r[_TTFT] and r[_TTFT] > 0):
            continue
        if not r[_STREAMED]:
            refused_non_streamed += 1
            continue
        if not prefill_clock_for(r[_ENGINE]):
            refused_no_clock += 1
            continue
        prefill_vals.append(computed / (r[_TTFT] / 1000.0))
    return {
        "requests": len(rows),
        "served": len(served),
        # #204: the count/rate and token totals every page now quotes, so a per-server row no
        # longer needs `usage_by_server` alongside the routing report to answer "how many
        # requests, how many failed, how many tokens?". Rates are over all attributed rows.
        "errors": errors,
        # #234: capability vocabulary, never folded into `errors` above or into `error_rate`.
        "unsupported": unsupported,
        "error_rate": round(errors / len(rows), 3) if rows else None,
        "prompt_tokens": sum(r[_PROMPT] or 0 for r in rows),
        "completion_tokens": sum(r[_COMPL] or 0 for r in rows),
        # Pinning effectiveness.
        "pin_hit": pin["hit"],
        "pin_renewed": pin["renewed"],
        "pin_created": pin["created"],
        "pin_sticky": pin["sticky"],
        "pin_hit_rate": round(pin["hit"] / prior_pin, 3) if prior_pin else None,
        # Warm-model effectiveness (keeping models warm).
        "warm_ready": warm["ready"],
        "warm_loading": warm["loading"],
        "warm_unloaded": warm["unloaded"],
        "warm_ready_rate": round(warm["ready"] / warm_total, 3) if warm_total else None,
        # Latency / throughput breakdown.
        "avg_queue_wait_ms": _mean([r[_QUEUE] for r in served]),
        "avg_ttft_ms": _mean([r[_TTFT] for r in served]),
        "avg_decode_ms": _mean([
            (r[_LAT] - r[_TTFT]) if (r[_LAT] is not None and r[_TTFT] is not None and r[_LAT] > r[_TTFT]) else None
            for r in served
        ]),
        "avg_latency_ms": _mean([r[_LAT] for r in served]),
        # #486 fixed the numerator (the uncached prompt); #620 rules the denominator, and the loop above
        # this dict is where the two refusals happen. `prefill_samples` is what entered the mean, and the
        # two refusal counts say what did not and why, so a dash here is never mistaken for a slow machine.
        "avg_prefill_tps": _mean(prefill_vals),
        "prefill_samples": len(prefill_vals),
        "prefill_refused_non_streamed": refused_non_streamed,
        "prefill_refused_no_clock": refused_no_clock,
        # Generation rates honour the text floor (#216): a served request that answered with one
        # token contributes nothing here, so a fleet of probe-shaped replies reports no rate rather
        # than a scheduling number dressed up as throughput.
        "avg_decode_tps": _mean([
            (r[_COMPL] / ((r[_LAT] - r[_TTFT]) / 1000.0))
            if (r[_COMPL] and r[_COMPL] >= SPEED_MIN_TEXT_TOKENS
                and r[_LAT] is not None and r[_TTFT] is not None and r[_LAT] > r[_TTFT]) else None
            for r in served
        ]),
        "avg_output_tps": _mean([
            (r[_COMPL] / (r[_LAT] / 1000.0))
            if (r[_COMPL] and r[_COMPL] >= SPEED_MIN_TEXT_TOKENS and r[_LAT] and r[_LAT] > 0) else None
            for r in served
        ]),
    }


async def _routing_rows(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None,
) -> list[tuple]:
    conds = _window([], since, user_id, until)
    # #620: the join is here because `Server.engine_type` is now one of the columns — the fleet total
    # has to know which machines stamped their first token early, not only the per-server rows.
    return list((await db.exec(
        select(*_ROUTING_COLS).outerjoin(Server, RequestLog.server_id == Server.id).where(*conds)
    )).all())


async def routing_report(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
) -> dict:
    """Overall pinning + warm-model effectiveness and latency/throughput breakdown."""
    return _routing_metrics(await _routing_rows(db, since=since, until=until, user_id=user_id))


async def routing_by_server(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int | None = 20,
) -> list[dict]:
    """Per-server routing report: counts, tokens, pin hit rate, warm-model rate, throughput.

    Null-server rows (out-of-queue refusals) are excluded (#133). `limit=None` returns every
    server with traffic in the window, which the unified per-server stat set needs (#204) — a
    page must not silently drop a low-traffic server from its fleet table.
    """
    conds = _window([], since, user_id, until)
    conds.append(RequestLog.server_id.is_not(None))  # #133: refusals are not a server's routing story
    rows = (
        await db.exec(
            select(RequestLog.server_id, Server.name, *_ROUTING_COLS)
            .outerjoin(Server, RequestLog.server_id == Server.id)
            .where(*conds)
        )
    ).all()
    groups: dict[int | None, list[tuple]] = defaultdict(list)
    names: dict[int | None, str | None] = {}
    for row in rows:
        sid, name = row[0], row[1]
        groups[sid].append(row[2:])
        names[sid] = name
    out = [
        {"server_id": sid, "server_name": names.get(sid), **_routing_metrics(members)}
        for sid, members in groups.items()
    ]
    out.sort(key=lambda d: d["requests"], reverse=True)
    return out[:limit]


async def relay_failures_by_server(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
) -> dict[int, int]:
    """Route-level refusals each machine was the subject of (#752), keyed by server id.

    These are the Responses-API state door's refusals (§6.8): the chain named this machine, the route
    exists only for that machine, and it did not answer. They are not attempts, so `routing_by_server`
    cannot see them — that reader filters on `server_id IS NOT NULL`, and #133's rule is that a
    machine's rate counts what it answered. This reads `relay_server_id`, the column #752 added for
    exactly this population, so a machine can report the fact while its rate keeps meaning one thing.

    It matters because the two instruments can disagree: probes pass, the warm gate is happy, and a
    reachable wrong port or an engine whose response store is gone still fails every chain read. In
    that hour the fleet's census grows and every per-server view stays clean, so option 1's "the log
    line names it" left an operator reading "nothing is wrong with your machines" about the same hour
    as "a fifth of your chain reads failed".

    Scope is `_window`'s usual arm — a viewer sees their own requests plus everything that landed on a
    server they own, an admin sees everything — and a machine with none of these is **absent from the
    map**, not present with a zero: `server_rollup` writes the zero for every row it renders, so the
    page says "this window found none" rather than losing a server the table already shows.
    """
    conds = _window([], since, user_id, until)
    conds.append(RequestLog.relay_server_id.is_not(None))
    rows = (
        await db.exec(
            select(RequestLog.relay_server_id, func.count())
            .where(*conds)
            .group_by(RequestLog.relay_server_id)
        )
    ).all()
    return {int(server_id): int(count) for server_id, count in rows}


async def routing_overview(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> tuple[dict, list[dict]]:
    """`routing_report` and `routing_by_model` from one scan of the window (#1082).

    The Analytics page asks both over the same rows; reading the ledger twice for the same window
    doubled its cost on a long window. One select carries `model_requested` beside the routing columns,
    and the overall report and the per-model grouping are folded from the same Python rows.
    """
    conds = _window([], since, user_id, until)
    rows = (await db.exec(
        select(RequestLog.model_requested, *_ROUTING_COLS)
        .outerjoin(Server, RequestLog.server_id == Server.id)
        .where(*conds)
    )).all()
    report = _routing_metrics([row[1:] for row in rows])
    groups: dict[str, list[tuple]] = defaultdict(list)
    for row in rows:
        groups[row[0]].append(row[1:])
    by_model = [
        {"model": model, **_routing_metrics(members)}
        for model, members in groups.items()
    ]
    by_model.sort(key=lambda d: d["requests"], reverse=True)
    return report, by_model[:limit]


async def routing_by_model(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> list[dict]:
    """Per-model routing report: pin hit rate, warm-model rate, throughput."""
    conds = _window([], since, user_id, until)
    # #620: joined for `Server.engine_type`, because a model that runs on both a Strata host and a
    # llama.cpp host has prefill samples on one of them and none on the other.
    rows = (await db.exec(
        select(RequestLog.model_requested, *_ROUTING_COLS)
        .outerjoin(Server, RequestLog.server_id == Server.id)
        .where(*conds)
    )).all()
    groups: dict[str, list[tuple]] = defaultdict(list)
    for row in rows:
        groups[row[0]].append(row[1:])
    out = [
        {"model": model, **_routing_metrics(members)}
        for model, members in groups.items()
    ]
    out.sort(key=lambda d: d["requests"], reverse=True)
    return out[:limit]


# --------------------------------------------------------------------------- pin displacement (#352)
# The displacement shadow's verdicts are grouped and priced here, so the question #352 asks —
# "is a client's pin costing it its turn, and what would moving it cost?" — is answerable from the
# ledger rather than from a guess. Only rows the shadow evaluated are read: an unevaluated row is
# absent, not a verdict (#66), so a deployment with the switch off reports "nothing measured"
# instead of the reassuring lie of zero displacements.
OTHER_SERVER = "another server"
"""#206 label for a pinned machine the viewer has no claim on.

The machine a pin named is not the machine that served the request, so unlike `server_name` it can
point at a host the viewer never sees: another account's pin, on a row that landed here. That
topology belongs to that account, so it becomes this label while the figures stay — the same split
`OTHER_KEY` makes, applied to a machine."""


def _verdict_flag(verdict: str) -> ColumnElement[Any]:
    """One #352 verdict as a 1/0 `case`, so a grouped report sums a column per verdict."""
    return case((RequestLog.flip_verdict == verdict, 1), else_=0)


def _no_alt_flag(*conditions: ColumnElement[bool]) -> ColumnElement[Any]:
    """One slice of the `no_alt` population as a 1/0 `case`, split by #673's outranking count (#864).

    The three slices together are every `no_alt` row: outranked with nowhere to move, nobody outranked
    it (merely late), and the count never taken. `NULL` is named rather than folded into either answer,
    because a `no_alt` row with no count is a build older than #673 and counting it as "late" would
    understate the callers the rule exists for (#66).
    """
    return case((and_(RequestLog.flip_verdict == VERDICT_NO_ALT, *conditions), 1), else_=0)


# #864: how big `displaced + cooldown` has to be before `suppressed_rate` is worth quoting. The bound is
# arithmetic, not taste: with n rows in the denominator one verdict moves the rate by 1/n, and the
# reading an operator is asked to make — "near 0, the window is never used" against "near 1, it is doing
# its job" — collapses once a single verdict is worth five points or more. Below it the report still
# prints the rate, and says it is too thin to quote, so `None` stops being the only signal that a fleet
# cannot produce this population at all. Measured on the live fleet 2026-12-20: a 24 h window carries 3
# such rows (flagged), 7 d carries 43, 30 d carries 834 — the bound fires on the window an operator
# reaches for first and clears on the one that actually has evidence.
SUPPRESSED_RATE_MIN_POPULATION = 20


def _wait_expr() -> ColumnElement[Any]:
    """The queue wait a flip would have removed, or NULL when this row paid no wait.

    NULL is kept rather than coalesced to 0: `func.avg` skips it, so the mean is over the requests
    that actually waited, and a row that never queued does not drag the number down. Averaging a
    coalesced 0 would claim a flip saves nothing on every request that was served immediately —
    precisely the rows the shadow never flagged.
    """
    return case((RequestLog.queue_wait_ms.is_not(None), RequestLog.queue_wait_ms))


async def flip_report(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> dict:
    """What the #352 pin-displacement shadow saw in one window, and what moving those clients cost.

    The trade has two sides and this reports both, so a flip can be judged rather than assumed:

    * **The verdicts.** How often a pinned client was outranked on its machine with a peer able to
      start it (`displaced`), how often the flip window refused to move it a second time
      (`cooldown`), how often the cache was spent for capacity rather than priority (`load`), how
      often there was nowhere to move to (`no_alt`), and how often a `previous_response_id` chain
      forbade the question (`chain`, #355).
    * **The price.** `cost_ms` is the priced rebuild of the prompts those clients would have
      abandoned — what a flip *spends* — read against the queue waits on the same rows, which is
      what a flip *saves*. `avg_displaced_wait_ms` is the saving side.

    **The headline is the split of `no_alt`, not the rate** (#864). A fleet where each model lives on
    one authorized machine produces `no_alt` for every pinned request it cannot start now, and produces
    `displaced` and `cooldown` never at all — so the rate below is permanently `None` on the common fleet
    shape, while `no_alt` has a population on exactly those fleets. #673's `flip_outranking` splits it:
    `no_alt_late` is a caller nobody outranked, simply waiting; `no_alt_starved_nowhere_to_move` is
    the case the flip rule exists for — waiters ahead of it on the pinned machine and nowhere else the
    model could run — and `no_alt_starved_share` is the fleet figure, taken over the rows the count can
    answer for (late plus starved) so uncounted rows cannot push it toward zero. `no_alt_uncounted` keeps
    the `NULL`s apart from both: a count of `NULL` means the count was never taken, and folding it into
    "merely late" hides the rule (#66).

    `suppressed_rate` stays, and is still the number that chooses `pin_flip_cooldown_s` where its
    population exists: the share of displacement-shaped verdicts the window held back. Near 0 means the
    limit is never used and the window could be shorter; near 1 means this fleet's clients get displaced
    repeatedly and the window is doing its job. A `None` is **not** the near-0 reading: it means the limit
    was never *asked*. `suppressed_rate_population` is the denominator it was divided by and
    `suppressed_rate_quotable` says whether that denominator is big enough for the two readings to mean
    anything — below `SUPPRESSED_RATE_MIN_POPULATION` one verdict moves the rate by five points or
    more, so a thin window now says "too few rows to quote" instead of printing a number that reads as
    evidence.

    Scope and masking are the same as every other analytics read: admins see everything, a
    non-admin sees their own traffic plus traffic on servers they own (#133's scope, #206's
    identities). On another account's row the *figures* stay — they are load and cost on the
    viewer's machine — while both the key and the machine the pin named become masked labels, so a
    server owner cannot reconstruct a stranger's routing map. Buckets are keyed by
    (key, model, pinned machine): the triple a flip would actually move, which is the granularity
    the per-(key, model) window is armed at.
    """
    conds = _window([], since, user_id, until)
    conds.append(RequestLog.flip_verdict.is_not(None))
    waited = _wait_expr()
    # Summed, not bare: a grouped report needs each verdict as an aggregate column, and an
    # un-aggregated `case` in an aggregate query would read one arbitrary row instead of the window.
    flags = [func.sum(_verdict_flag(v)) for v in VERDICTS]
    totals = (
        await db.exec(
            select(
                func.count(),
                *flags,
                func.coalesce(func.sum(RequestLog.flip_cost_ms), 0),
                func.count(RequestLog.flip_cost_ms),
                func.avg(waited),
                func.count(RequestLog.queue_wait_ms),
                func.avg(case((RequestLog.flip_verdict == VERDICT_DISPLACED,
                               RequestLog.queue_wait_ms))),
                # #864's three slices of `no_alt`, read positionally after the existing columns so the
                # `base` arithmetic above stays put when a column is added here.
                func.sum(_no_alt_flag(RequestLog.flip_outranking > 0)),
                func.sum(_no_alt_flag(RequestLog.flip_outranking == 0)),
                func.sum(_no_alt_flag(RequestLog.flip_outranking.is_(None))),
            ).where(*conds)
        )
    ).one()
    # One select, read positionally: the count, one column per verdict, then the cost pair, the
    # wait pair, the displaced-only mean, and the `no_alt` split. `1 + len(VERDICTS)` is where the
    # non-count columns start, so the report cannot drift when a verdict is added to the vocabulary.
    evaluated = int(totals[0] or 0)
    verdicts = {v: int(totals[1 + i] or 0) for i, v in enumerate(VERDICTS)}
    base = 1 + len(VERDICTS)
    cost_total = int(totals[base] or 0)
    cost_count = int(totals[base + 1] or 0)
    avg_wait = totals[base + 2]
    wait_rows = int(totals[base + 3] or 0)
    avg_displaced_wait = totals[base + 4]
    no_alt_starved = int(totals[base + 5] or 0)
    no_alt_late = int(totals[base + 6] or 0)
    no_alt_uncounted = int(totals[base + 7] or 0)
    # Both sides of the trade are reported as means over the rows that carry them, because the two
    # populations differ: a verdict can be recorded on a request that never waited, and a queue
    # wait exists on rows the shadow may not have evaluated at all.
    moved = verdicts[VERDICT_DISPLACED] + verdicts[VERDICT_COOLDOWN]
    # The three slices partition `no_alt` by construction — `> 0`, `== 0`, `IS NULL` — so a window that
    # does not add up is a query bug, not a state to report, and is left to fail visibly.
    no_alt_rows = verdicts[VERDICT_NO_ALT]
    # The share is taken over the rows #673's count can answer for, not over `no_alt` entire: an
    # uncounted row cannot be called late or starved, so putting it in the denominator would push the
    # share toward 0 and read as "this fleet has no starved callers" on a fleet whose rows predate the
    # count. `no_alt_uncounted` is reported beside it so the reader sees how much the share does not
    # cover (#66).
    no_alt_counted = no_alt_late + no_alt_starved
    out: dict[str, Any] = {
        "evaluated": evaluated,
        "verdicts": verdicts,
        # #864's headline figure, on every fleet: `no_alt` split by #673's outranking count. On a fleet
        # where each model lives on one authorized machine this is the only figure the shadow can
        # produce, and the starved slice is the case the flip rule exists for.
        "no_alt": no_alt_rows,
        "no_alt_late": no_alt_late,
        "no_alt_starved_nowhere_to_move": no_alt_starved,
        "no_alt_starved_share": (
            round(no_alt_starved / no_alt_counted, 3) if no_alt_counted else None),
        "no_alt_uncounted": no_alt_uncounted,
        # The two verdicts the flip window is the bound on. Their sum is the churn the maintainer's
        # rule limits, so the ratio below is the limit's own utilisation.
        "displaced": verdicts[VERDICT_DISPLACED],
        "cooldown": verdicts[VERDICT_COOLDOWN],
        "suppressed_rate": round(verdicts[VERDICT_COOLDOWN] / moved, 3) if moved else None,
        # A `None` rate means "never asked", not "never used", and a small `moved` means the rate is a
        # one-row accident. Both are said outright so a reader cannot take either as evidence the
        # window does nothing (#864).
        "suppressed_rate_population": moved,
        "suppressed_rate_quotable": bool(moved) and moved >= SUPPRESSED_RATE_MIN_POPULATION,
        "cost_ms": cost_total,
        "avg_cost_ms": round(cost_total / cost_count) if cost_count else None,
        # What a flip would remove, over the evaluated rows that actually waited.
        "wait_ms": int(avg_wait * wait_rows) if avg_wait is not None else 0,
        "wait_rows": wait_rows,
        "avg_wait_ms": round(avg_wait, 1) if avg_wait is not None else None,
        "avg_displaced_wait_ms": (round(avg_displaced_wait, 1)
                                  if avg_displaced_wait is not None else None),
    }
    if evaluated == 0:
        out["buckets"] = []
        return out

    kid_expr: ColumnElement[Any]
    name_expr: ColumnElement[Any]
    pinned_expr: ColumnElement[Any]
    pinned_name_expr: ColumnElement[Any]
    if user_id is None:
        kid_expr, name_expr = (cast("ColumnElement[Any]", RequestLog.key_id),
                               cast("ColumnElement[Any]", ClientKey.name))
        pinned_expr = cast("ColumnElement[Any]", RequestLog.flip_pinned_server_id)
        pinned_name_expr = cast("ColumnElement[Any]", PinnedServer.name)
    else:
        kid_expr = case(
            (RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS, _ANON_BUCKET),
            (RequestLog.user_id == user_id, RequestLog.key_id),
            else_=_OTHER_BUCKET,
        )
        name_expr = case(
            (RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS, ANONYMOUS_LABEL),
            (RequestLog.user_id == user_id, ClientKey.name),
            else_=OTHER_KEY,
        )
        # A keyless caller has no account whose map could be leaked, so its pinned machine is named
        # like the viewer's own — the same exception `usage_by_key` makes rather than the masking.
        mine = or_(RequestLog.auth_source == AUTH_SOURCE_ANONYMOUS,
                   RequestLog.user_id == user_id)
        pinned_expr = case((mine, RequestLog.flip_pinned_server_id), else_=_OTHER_BUCKET)
        pinned_name_expr = case((mine, PinnedServer.name), else_=OTHER_SERVER)
    rows = (
        await db.exec(
            select(
                kid_expr, name_expr, RequestLog.model_requested, pinned_expr, pinned_name_expr,
                func.count(),
                *flags,
                func.coalesce(func.sum(RequestLog.flip_cost_ms), 0),
                func.avg(waited),
                func.count(func.distinct(RequestLog.key_id)),
            )
            .outerjoin(ClientKey, RequestLog.key_id == ClientKey.id)
            .outerjoin(PinnedServer, RequestLog.flip_pinned_server_id == PinnedServer.id)
            .where(*conds)
            .group_by(kid_expr, name_expr, RequestLog.model_requested,
                      pinned_expr, pinned_name_expr)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    buckets: list[dict[str, Any]] = []
    for row in rows:
        kid, name, model, pinned, pname, cnt = row[0], row[1], row[2], row[3], row[4], row[5]
        base = 6
        buckets.append({
            "key_id": None if kid in (_OTHER_BUCKET, _ANON_BUCKET) else kid,
            "key_name": name,
            "masked": kid == _OTHER_BUCKET,
            "anonymous": kid == _ANON_BUCKET or kid is None,
            # How many distinct keys this masked bucket stands for — #206's promise that a masked
            # row keeps the scale of what it hides without naming it.
            "key_count": int(row[base + len(VERDICTS) + 2] or 0),
            "model": model,
            "server_id": None if pinned == _OTHER_BUCKET else pinned,
            "server_name": pname,
            "server_masked": pinned == _OTHER_BUCKET,
            "evaluated": int(cnt),
            **{v: int(row[base + i] or 0) for i, v in enumerate(VERDICTS)},
            "cost_ms": int(row[base + len(VERDICTS)] or 0),
            "avg_wait_ms": (round(row[base + len(VERDICTS) + 1], 1)
                            if row[base + len(VERDICTS) + 1] is not None else None),
        })
    out["buckets"] = buckets
    return out


# --------------------------------------------------------------------------- eviction shadow (#344)
#
# #344's five `shadow_evict_*` columns answer one question per candidate — *would pushing the resident
# model out to load this one be worth the swap?* — and until now the only way to read the answer was
# row by row or with SQL over the ledger, which is not what an operator does when deciding whether
# cache is worth spending. `evict_report` is the fleet-wide mirror of `flip_report` above, over the
# same window and the same scope, grouped by machine because the eviction trade is per machine.


def _evict_cond(verdict: str) -> ColumnElement[Any]:
    """The predicate "this row carries #344's `verdict`", spelled once for every aggregate below.

    The cast is SQLModel's typing, not a lie: a column's `__eq__` is a SQL comparison at runtime and
    only reads as `bool` to the type checker, which is why `case(...)` call sites elsewhere in this
    module build the same predicate inline.
    """
    return cast("ColumnElement[Any]", RequestLog.shadow_evict_verdict == verdict)


def _evict_flag(verdict: str) -> ColumnElement[Any]:
    """One #344 verdict as a 1/0 `case`, so a grouped report sums a column per verdict."""
    return case((_evict_cond(verdict), 1), else_=0)


def _evict_only(verdict: str, column: Any) -> ColumnElement[Any]:
    """One #344 figure, kept only on rows carrying `verdict` and NULL everywhere else.

    NULL rather than 0 is the point: `avg` and `max` then read only the rows this verdict answered, so
    `evict_avg_cost_ms` is the mean rebuild price of the swaps the shadow *approved* rather than the
    mean over a window whose other rows carry no price at all (#66; `_wait_expr` is the same trick on
    the wait side of `flip_report`).
    """
    return case((_evict_cond(verdict), column))


def _evict_band(lo: float | None, hi: float | None) -> ColumnElement[Any]:
    """One band of the saving-to-cost ratio as a 1/0 `case`, stated without a division.

    Multiplying the cost by the band bound rather than dividing the saving by it keeps the arithmetic
    integer and exact, and a cost of zero — a resident whose chain is measured but tiny — therefore
    lands in the highest band instead of raising or vanishing from the distribution. A NULL cost is not
    a zero cost: it means the question was never weighed, so it belongs to no band (#66).
    """
    cost = RequestLog.shadow_evict_cost_ms
    saved = RequestLog.shadow_evict_saved_ms
    conds = [cost.is_not(None)]
    if lo is not None:
        conds.append(saved >= lo * cost)
    if hi is not None:
        conds.append(saved < hi * cost)
    return case((and_(*conds), 1), else_=0)


_EVICT_RATIO_BANDS: tuple[tuple[str, float | None, float | None], ...] = (
    ("below_1x", None, 1.0),
    ("from_1x", 1.0, _EVICT_ENFORCE_RATIO),
    ("from_enforce_ratio", _EVICT_ENFORCE_RATIO, 2.0 * _EVICT_ENFORCE_RATIO),
    ("from_2x_enforce_ratio", 2.0 * _EVICT_ENFORCE_RATIO, None),
)
"""How far past — or short of — the enforcing floor each weighed swap came, in multiples of its cost.

The bands are anchored on `_EVICT_ENFORCE_RATIO` (2.0) rather than on round milliseconds, because that
ratio is the number #344's acting commit takes its threshold from. `from_1x` is the population that
pays for itself but not twice over — the difference between a fleet where eviction is never wanted and
one where it is nearly wanted — and the top band says how much margin the floor is leaving.
"""


async def evict_report(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 20,
) -> dict:
    """What the #344 eviction shadow saw in one window, and what a swap would have paid for.

    Two sides, like `flip_report`: the eight verdicts of `routing/residency.EVICT_VERDICTS`, and the
    price of the two verdicts that were actually weighed. `evaluated` counts only rows the shadow
    judged — an absent row means the question was never asked (the switch off, a host that really
    holds several models, the wanted model already resident, nothing resident, a machine this router
    has never queued on), which #66 reads as "not measured" and never as zero.

    The two sides of the trade are reported per verdict rather than summed together, because they mean
    opposite things: `evict` is the queueing a swap removes (`saved_ms`) beating the rebuild the pushed
    out conversation pays (`cost_ms`), and `costly` is the same two numbers failing to reach the floor.
    `worth_it_rate` is that floor's own utilisation — the share of *weighed* swaps that cleared it — and
    the number #344's acting commit chooses its threshold from, exactly as `suppressed_rate` is the
    number `pin_flip_cooldown_s` is chosen from. The ratio bands say how far past or short of the floor
    the weighed swaps came; the verdicts that stopped the question before the weighing (a resident in
    flight, a pinned resident, #333's timer) are not evidence about a threshold and are counted in
    `verdicts` but in no band.

    Scope and masking follow every other read (#133's scope, #206's identities), with one difference
    that follows from what this report groups on: a flip's *pinned* machine belongs to the caller's
    routing map, while what a machine holds resident belongs to that machine's operator. So a machine
    the viewer owns is named, and a machine they do not own — which their scope can only ever contain
    their own traffic on — becomes `OTHER_SERVER` with its figures kept, and the bucket says how many
    machines it stands for. Out-of-queue refusals (#133) carry verdicts with no machine to name; they
    stay in the totals and `unattributed_rows` says how many, so buckets and totals reconcile.
    """
    conds = _window([], since, user_id, until)
    conds.append(RequestLog.shadow_evict_verdict.is_not(None))
    cost, saved = RequestLog.shadow_evict_cost_ms, RequestLog.shadow_evict_saved_ms
    ratio = saved * 1.0 / cost
    # Named aggregates rather than positional columns: this report reads twenty-odd figures per window,
    # and a fixed index per column is exactly how such a select drifts when a verdict is added.
    aggregates: list[tuple[str, ColumnElement[Any]]] = [("evaluated", func.count())]
    aggregates += [(v, func.sum(_evict_flag(v))) for v in EVICT_VERDICTS]
    for verdict in (VERDICT_EVICT, VERDICT_COSTLY):
        aggregates += [
            (f"{verdict}_rows", func.sum(_evict_flag(verdict))),
            (f"{verdict}_saved_ms", func.coalesce(func.sum(_evict_only(verdict, saved)), 0)),
            (f"{verdict}_cost_ms", func.coalesce(func.sum(_evict_only(verdict, cost)), 0)),
            (f"{verdict}_waiters", func.coalesce(
                func.sum(_evict_only(verdict, RequestLog.shadow_evict_waiters)), 0)),
            (f"{verdict}_max_waiters", func.max(_evict_only(verdict,
                                                           RequestLog.shadow_evict_waiters))),
            (f"{verdict}_avg_cost_ms", func.avg(_evict_only(verdict, cost))),
            (f"{verdict}_avg_saved_ms", func.avg(_evict_only(verdict, saved))),
            (f"{verdict}_max_saved_ms", func.max(_evict_only(verdict, saved))),
            (f"{verdict}_avg_ratio", func.avg(_evict_only(verdict, ratio))),
        ]
    aggregates.append(("priced_rows", func.count(cost)))
    aggregates += [(name, func.sum(_evict_band(lo, hi))) for name, lo, hi in _EVICT_RATIO_BANDS]
    totals = (await db.exec(select(*[expr for _name, expr in aggregates]).where(*conds))).one()
    out: dict[str, Any] = {name: totals[i] for i, (name, _expr) in enumerate(aggregates)}
    out["verdicts"] = {v: int(out.pop(v) or 0) for v in EVICT_VERDICTS}
    out["evaluated"] = int(out["evaluated"] or 0)
    out["priced_rows"] = int(out["priced_rows"] or 0)
    out["enforce_ratio"] = _EVICT_ENFORCE_RATIO
    for name, _lo, _hi in _EVICT_RATIO_BANDS:
        out[name] = int(out[name] or 0)
    # Out-of-queue refusals are verdicts with no machine attached (#133), so they are in the totals and
    # in no bucket; without this figure the two would simply disagree.
    out["unattributed_rows"] = int((await db.exec(
        select(func.count()).where(*conds, RequestLog.server_id.is_(None))
    )).one() or 0)

    for verdict in (VERDICT_EVICT, VERDICT_COSTLY):
        out[f"{verdict}_rows"] = int(out[f"{verdict}_rows"] or 0)
        for key in (f"{verdict}_saved_ms", f"{verdict}_cost_ms", f"{verdict}_waiters"):
            out[key] = int(out[key] or 0)
        for key in (f"{verdict}_avg_cost_ms", f"{verdict}_avg_saved_ms", f"{verdict}_avg_ratio",
                    f"{verdict}_max_saved_ms", f"{verdict}_max_waiters"):
            value = out[key]
            out[key] = round(value, 1) if value is not None else None
    # The floor's utilisation, over the weighed swaps only: a verdict that stopped the question before
    # the weighing says nothing about whether the price was worth paying.
    weighed = out["evict_rows"] + out["costly_rows"]
    out["worth_it_rate"] = round(out["evict_rows"] / weighed, 3) if weighed else None

    if out["evaluated"] == 0:
        out["buckets"] = []
        return out

    server_expr: ColumnElement[Any]
    name_expr: ColumnElement[Any]
    if user_id is None:
        server_expr, name_expr = (cast("ColumnElement[Any]", RequestLog.server_id),
                                  cast("ColumnElement[Any]", Server.name))
    else:
        mine = RequestLog.server_id.in_(_owned_server_ids(user_id))
        server_expr = case((mine, RequestLog.server_id), else_=_OTHER_BUCKET)
        name_expr = case((mine, Server.name), else_=OTHER_SERVER)
    bucket_aggregates: list[tuple[str, ColumnElement[Any]]] = [("evaluated", func.count())]
    bucket_aggregates += [(v, func.sum(_evict_flag(v))) for v in EVICT_VERDICTS]
    bucket_aggregates += [
        ("evict_saved_ms", func.coalesce(func.sum(_evict_only(VERDICT_EVICT, saved)), 0)),
        ("evict_cost_ms", func.coalesce(func.sum(_evict_only(VERDICT_EVICT, cost)), 0)),
        ("costly_saved_ms", func.coalesce(func.sum(_evict_only(VERDICT_COSTLY, saved)), 0)),
        ("costly_cost_ms", func.coalesce(func.sum(_evict_only(VERDICT_COSTLY, cost)), 0)),
        ("max_waiters", func.max(RequestLog.shadow_evict_waiters)),
        # How many machines a masked bucket stands for — #206's promise that a masked row keeps the
        # scale of what it hides without naming any of them.
        ("server_count", func.count(func.distinct(RequestLog.server_id))),
    ]
    rows = (
        await db.exec(
            select(server_expr, name_expr, *[expr for _name, expr in bucket_aggregates])
            .outerjoin(Server, RequestLog.server_id == Server.id)
            .where(*conds, RequestLog.server_id.is_not(None))
            .group_by(server_expr, name_expr)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    buckets: list[dict[str, Any]] = []
    for row in rows:
        bucket = {name: row[2 + i] for i, (name, _expr) in enumerate(bucket_aggregates)}
        server_id, server_name = row[0], row[1]
        masked = server_id == _OTHER_BUCKET
        bucket["server_id"] = None if masked else server_id
        bucket["server_name"] = server_name
        bucket["server_masked"] = masked
        bucket["server_count"] = int(bucket["server_count"] or 0)
        bucket["evaluated"] = int(bucket["evaluated"] or 0)
        bucket.update({v: int(bucket.pop(v) or 0) for v in EVICT_VERDICTS})
        for key in ("evict_saved_ms", "evict_cost_ms", "costly_saved_ms", "costly_cost_ms"):
            bucket[key] = int(bucket[key] or 0)
        bucket["max_waiters"] = (int(bucket["max_waiters"])
                                 if bucket["max_waiters"] is not None else None)
        priced_here = bucket["evict"] + bucket["costly"]
        bucket["worth_it_rate"] = (round(bucket["evict"] / priced_here, 3)
                                   if priced_here else None)
        buckets.append(bucket)
    out["buckets"] = buckets
    return out


# --------------------------------------------------------------------------- routing digest (#408)
#
# The queue work that ships next is sized by questions this fleet can only answer once real traffic is
# running through it — how deep waits actually go, how often a refusal is really a caller giving up,
# how many swaps a machine really pays, whether the four shadows that write columns today find anything
# at all. And the deployment that will produce that traffic is a container nobody can shell into, so a
# figure that can only be read by running SQL is a figure that will never be read. This section answers
# those questions in one window, for one page, from one set of queries.
#
# Two rules bind here because of how the answer gets used:
#
# * **Aggregation happens in the database, never in Python.** #338 is the evidence: one runaway client
#   wrote 140,742 ledger rows in an hour, and the Analytics window that fetched its rows row-by-row
#   measured 274 ms against 0.1 ms on a quiet day. A digest meant to be read *during* an incident must
#   not cost anything to read, and the deepest queue windows are exactly the ones where a walk over the
#   rows is worst. So every number below is a `count`/`sum`/`avg`/`case` the database computes, and the
#   only lists are per-server and per-model groups cut at a limit.
# * **Absent is not zero.** Every shadow reports how many rows it *evaluated* beside its verdict
#   counts, because a switch that is off leaves its columns NULL (#66). `evict: 0` in a digest whose
#   eviction shadow is off would otherwise read as "no swap was ever worth it", which is the exact
#   opposite of what happened, and #344's acting commit would be chosen from it.
#
# `routing_digest` returns the numbers; `admin.digest.digest_text` renders them as the plain text the
# operator copies out of the page. Neither reads a request body, and neither can see a row the viewer
# has no claim on: the scope is `_window`'s, the same one every other read here uses.

# Wait and load windows bucketed at the boundaries the router's own decisions are made at, so a bucket
# boundary is a policy line rather than a round number: 60 s is the ceiling every load-test tooling was
# calibrated against, 600 s is the ceiling #409 ships, and a wait that lands in the last bucket is a
# request that sat at the ceiling and was still not served. `≥60 s` for loads is #9's rule in one glance
# — a load that long dwarfs any generation speed the same slot could have earned.
_WAIT_BUCKETS: tuple[tuple[str, int | None, int | None], ...] = (
    ("<10ms", None, 10),
    ("10-100ms", 10, 100),
    ("100ms-1s", 100, 1_000),
    ("1-10s", 1_000, 10_000),
    ("10-60s", 10_000, 60_000),
    ("1-10min", 60_000, 600_000),
    (">=10min", 600_000, None),
)
_LOAD_BUCKETS: tuple[tuple[str, int | None, int | None], ...] = (
    ("<100ms", None, 100),
    ("100ms-1s", 100, 1_000),
    ("1-5s", 1_000, 5_000),
    ("5-15s", 5_000, 15_000),
    ("15-60s", 15_000, 60_000),
    (">=60s", 60_000, None),
)


def _in_bucket(column: Any, lo: int | None, hi: int | None) -> ColumnElement[Any]:
    """One half-open bucket of a millisecond column, as a boolean SQL expression."""
    conds = [column.is_not(None)]
    if lo is not None:
        conds.append(column >= lo)
    if hi is not None:
        conds.append(column < hi)
    return and_(*conds)


def _bucket_flag(column: Any, lo: int | None, hi: int | None) -> ColumnElement[Any]:
    """The same bucket as a 1/0 `case`, so a grouped report sums it in one pass."""
    return case((_in_bucket(column, lo, hi), 1), else_=0)


# The row predicates from `_failed` / `_faults` / `_unsupported` as bare expressions rather than list
# mutators, so one query can count all of them at once. They are the *same* predicates every other view
# in this module uses — `_failed` and `_faults` build theirs by appending these to a list — so the
# digest's `failed` and `faults` are the numbers the Analytics page prints, not a second definition of
# "failed" that a reviewer would have to reconcile (#204's drift this module exists to prevent). The
# digest's `served` flag is `_SERVED_ROWS` from above for the same reason (#614): it used to be
# `status < 400` here, which counted an attempt whose engine never answered as served, and a digest row
# could then read as served *and* as a fault at once.
_FAILED_ROWS = or_(RequestLog.status >= 400, RequestLog.error_class.is_not(None))
# The fault predicate as one expression, so a grouped reader cannot re-derive it: #234's gap rows,
# #322's abandonments, #334's pre-warm rows, #432's wait-that-ran-out rows and #617's router-answered
# rows are all out, and a digest column that left any of them in would disagree with `_faults` and
# `_FAULT_FLAG`.
_FAULT_ROWS = and_(
    _FAILED_ROWS, _NOT_GAP, _NOT_CALLER_GONE, _NOT_ROUTER_OWNED, _NOT_ENGINE_PATIENCE,
    _NOT_ROUTER_ANSWER,
)
# The two null-server predicates are defined beside the class exclusions they read against
# (`_NULL_SERVER_ROWS`, `_ADMISSION_ROWS` — #133, #617, #831). The histogram's `refused` column is the
# first, which is what keeps `count - refused` the slotted population #393 sizes its depth bounds
# against; every digest figure that answers *how many callers were turned away* is the second.
# #322's callers who hung up, spelled as an expression. Under #393's wait ruling this becomes the
# failure rate that matters: the router no longer ends a wait, the client does.
_ABORTED_ROWS = RequestLog.error_class.in_(tuple(sorted(CALLER_GONE_CLASSES)))


async def _fetch(
    reader: LedgerReader | None, db: AsyncSession, statements: Sequence[Any],
) -> list[list[tuple[Any, ...]]]:
    """Run statements off the event loop when a reader is available, otherwise through the session.

    Both branches return one list of tuples per statement, so the figures built from them are shaped
    once however the reads ran (#603). The session branch stays on sqlmodel's `exec` — the house method
    for every read in this module — and normalizes what it returns, see below.

    A reader that could not open its connection returns `None` and the statements go to the session,
    logged — see `ledger_reader.fetch_all` for why degrading beats failing here.
    """
    if reader is not None:
        read = await reader.fetch_all(statements)
        if read is not None:
            return read
    out: list[list[tuple[Any, ...]]] = []
    for statement in statements:
        rows = (await db.exec(statement)).all()
        # sqlmodel returns scalars for a single-column select (its `select()` builds `SelectOfScalar`)
        # and SQLAlchemy `Row`s for a multi-column one; a raw cursor returns a tuple for both, so the
        # scalar case is lifted here rather than shaping the figures two ways downstream. Every statement
        # this helper runs projects numbers, so a `Sequence` row is a `Row` and never a string.
        out.append([tuple(row) if isinstance(row, Sequence) else (row,) for row in rows])
    return out


async def _distribution(
    db: AsyncSession, column: Any, conds: list, *, extra: list | None = None,
    quantiles: tuple[float, ...] = (0.5, 0.9, 0.99), reader: LedgerReader | None = None,
) -> dict[str, Any]:
    """Count, mean, max and exact quantiles of one millisecond column, all computed by SQLite.

    SQLite has no percentile function, so each quantile is read by `OFFSET` from the sorted column at
    index `round(q * (n - 1))` — exact, not interpolated, and one bounded query each.

    **The bounded read is not a cheap read (#415).** No millisecond column on `requestlog` is indexed —
    the table has exactly three indexes, `(key_id, ts)`, `(server_id, ts)` and `(ts)` — so the planner
    has nothing to satisfy `ORDER BY <column>` with and **sorts the whole filtered population to return
    one row**. Measured on the live ledger (441,712 rows): one such read is 242 ms with no window or
    scope filter at all, and `count(*)` over the same table is 3 ms, which is the comparison that says
    the cost is the sort and not the scan. Three quantiles per column, over `queue_wait_ms` (all,
    served-only, refused-only) and `warm_gate_ms`, is around a dozen full sorts of the window: the
    digest's 24 h window answers in 0.07 s on a quiet day and its 30-day window in 8.9 s, and the cost
    grows with **rows in the window**, which is what a storm day is made of (#338: 140,742 rows in an
    hour). What *was* wrong here is the sentence that used to claim "a handful of index scans" — a claim
    the schema cannot support, and the reason this function's cost was invisible to the next reader.

    **Where the sort runs now (#603).** The ruling of 2026-12-13 (option 2) is neither an index nor an
    estimate from `_histogram`'s buckets: a `reader` runs these statements on a **read-only SQLite
    connection in a worker thread** (`monitor/ledger_reader`), so a digest no longer holds one of the
    router's pooled connections, and its seconds of sorting cannot queue behind the router's own
    statements on that connection. The statement handed to the thread is the statement the session would
    have been given, compiled for SQLite — one definition of each number, two executors — and the
    quantiles stay exact, because the move changes where the sort runs and not what it computes.
    `tests/test_digest_offloop_agreement.py` is the guard the ruling carries with it.

    What the move did **not** buy is worth stating, because #603's premise was a stalled loop and that is
    not what a measurement shows (120,000-row ledger, 72 h window, eight concurrent readers running while
    the digest computed): 2.7 s wall either way, ~1,700 companion reads completed during each, and the
    same ~1.1 s of loop-thread CPU in both paths. The session path was never holding the loop — aiosqlite
    executes each statement on its connection's own thread and Python's sqlite3 releases the GIL inside
    `sqlite3_step`. The loop cost that remains is Python shaping rows, not the sort. Without a `reader`,
    or when the file cannot be opened read-only, the sorts run on the session as they did before.

    `extra` narrows the population beyond the shared window and scope (served-only, refusal-only), and
    `rows` reports the population the figures were computed over, so a caller can tell a window in which
    nothing waited from a window in which nothing was asked.
    """
    where = [*conds, column.is_not(None)]
    if extra:
        where.extend(extra)
    aggregate = (await _fetch(reader, db, [
        select(func.count(), func.avg(column), func.max(column)).where(*where),
    ]))[0]
    row = aggregate[0] if aggregate else (0, None, None)
    n = int(row[0] or 0)
    out: dict[str, Any] = {
        "rows": n,
        "avg_ms": round(row[1], 1) if row[1] is not None else None,
        "max_ms": int(row[2]) if row[2] is not None else None,
    }
    # `round()` with one argument already returns an int, so the outer `int()` #421 flagged was
    # restating a fact the expression above it guarantees. One dispatch for the whole set: on the
    # reader these reads share one snapshot, so `p50` cannot be taken from a population larger than the
    # `rows` above it.
    picks = [(f"p{round(q * 100)}_ms", min(n - 1, max(0, round(q * (n - 1)))))
             for q in quantiles] if n else []
    found = await _fetch(reader, db, [
        select(column).where(*where).order_by(column).limit(1).offset(index)
        for _, index in picks
    ]) if picks else []
    for (key, _), rows in zip(picks, found, strict=True):
        out[key] = int(rows[0][0]) if rows else None
    for q in quantiles:
        # An empty population still names its quantiles, as `None` and not as a missing key: the digest
        # prints these lines whatever the window holds, and a key that vanished would read as a page bug.
        out.setdefault(f"p{round(q * 100)}_ms", None)
    return out


async def _histogram(
    db: AsyncSession, column: Any, buckets: tuple[tuple[str, int | None, int | None], ...], conds: list,
    *, extra: list | None = None, split: bool = True,
) -> list[dict[str, Any]]:
    """The same column split into named buckets in one query, with the served and refused share.

    One row of sums, so a window with a hundred thousand refusals costs the same as a quiet one. Each
    bucket reports `count` (every row in the population), `served` (the ones an engine answered,
    `_SERVED_ROWS` — #614 made that one word mean one thing here too) and `refused` (the ones with no
    machine behind them, `_NULL_SERVER_ROWS`, #133). A bucket's `count` is the number the queue's depth
    bounds are sized against; the split inside it says whether deep waiting is paying for itself or only
    postponing a refusal, which is the whole question #393's increment 1 is built to answer.

    The population #393 actually sizes against — an attempt that got a slot, whether or not the engine
    then answered — is `count - refused`, not `served`: a `transport_error` row waited, got in, and
    failed. Saying it here is the reason there is no third name for it, which is what #614 is about.

    This `refused` is the **arithmetic**, and it is the one place the null-server spelling is used raw.
    #831 (option A) ruled that §9's estimate row stays in it: the column is subtracted from `count`, the
    estimate never had a slot and never could have, and taking it out would inflate the slotted
    population. Where a digest figure answers "how many callers were turned away" instead — its
    `totals.refusals`, the `refusals` / `engine_errors` listing, `queue_bounds`, the refused-wait
    distribution and the per-name refusal counts — that is `_ADMISSION_ROWS`, which drops the rows the
    router answered in an engine's place. Two names, one for each question; `docs/routing.md` §10 says so.

    `split=False` drops the two share columns for a population that is already one class — the load
    buckets are served rows by construction, so a `served` column that always equals `count` would be
    decoration, and decoration in a number a maintainer copies into chat is a thing they have to check.
    """
    where = [*conds]
    if extra:
        where.extend(extra)
    selects = [func.coalesce(func.sum(_bucket_flag(column, lo, hi)), 0) for _, lo, hi in buckets]
    if split:
        selects += [
            func.coalesce(func.sum(case((and_(_in_bucket(column, lo, hi), _SERVED_ROWS), 1), else_=0)), 0)
            for _, lo, hi in buckets
        ]
        selects += [
            func.coalesce(func.sum(case((and_(_in_bucket(column, lo, hi), _NULL_SERVER_ROWS), 1),
                                        else_=0)), 0)
            for _, lo, hi in buckets
        ]
    totals = (await db.exec(select(*selects).where(*where))).one()
    width = len(buckets)
    out: list[dict[str, Any]] = []
    for i, (label, _, _) in enumerate(buckets):
        entry: dict[str, Any] = {"bucket": label, "count": int(totals[i] or 0)}
        if split:
            entry["served"] = int(totals[width + i] or 0)
            entry["refused"] = int(totals[2 * width + i] or 0)
        out.append(entry)
    return out


async def _verdict_counts(db: AsyncSession, column: Any, verdicts: tuple[str, ...], conds: list) -> dict:
    """How many rows carried each verdict of one shadow, over the rows that carry any verdict at all.

    `evaluated` is the count of non-NULL rows, which is what makes a zero verdict a measurement instead
    of a guess (#66): the shadow being off, and the shadow finding nothing to say, leave different
    numbers here and identical ones everywhere else.
    """
    selects = [func.coalesce(func.sum(case((column.is_not(None), 1), else_=0)), 0)]
    selects += [
        func.coalesce(func.sum(case((column == verdict, 1), else_=0)), 0) for verdict in verdicts
    ]
    totals = (await db.exec(select(*selects).where(*conds))).one()
    out: dict[str, Any] = {"evaluated": int(totals[0] or 0)}
    verdict_counts = {v: int(totals[1 + i] or 0) for i, v in enumerate(verdicts)}
    out["verdicts"] = verdict_counts
    # A verdict the vocabulary does not have still happened to a real row, and hiding it would make the
    # counts above lie about adding to `evaluated`. Unlikely, and expensive to ignore.
    known = sum(verdict_counts.values())
    if known != out["evaluated"]:
        out["unrecognised"] = out["evaluated"] - known
    return out


async def routing_digest(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    server_limit: int = 20, model_limit: int = 20,
) -> dict[str, Any]:
    """One window read the way the queue work needs reading: totals, waits, loads, verdicts, per machine.

    The sections exist because #393, #381, #411 and #404 each ask a different question of the same
    rows, and until now every one of them was answered by hand-written SQL over the ledger — which
    nobody can do to a container.

    * `totals` — requests, served, failed, faults, route gaps and caller-gone attempts, with token
      totals, on the predicates every other view in this module already agrees on (#125, #234, #322).
      Under #393's wait ruling the caller ends a wait rather than the router, so `abandoned` is the
      failure rate that matters and `faults` is the one that used to be read as the whole story.
    * `refusals` / `engine_errors` — the failure classes, split where they were answered: the rows the
      router refused without choosing a machine are its admission decisions and say something about
      capacity, the server-attributed ones are an engine's answers and say something about a machine.
      Both lists are `_ADMISSION_ROWS` and `server_id IS NOT NULL`: §9's estimate row is neither, so it is
      in `totals.failed` and in no class list here (#831).
    * `queue_bounds` — #642, one step further into the same refusal rows: which depth bound answered
      the `queue_full` refusals, the fleet's line (`fleet`) or one credential's share of it (`per_key`),
      with `unrecorded` for rows a router wrote before it recorded the difference. `refusals` cannot say
      this, because #393 comment 13464 ruled both bounds to that one class — and "lift this key's
      `waiting_bound`" and "add capacity" are not the same instruction to an operator.
    * `queue_wait` / `load_windows` — the two windows the ledger already times (#211), as quantiles and
      policy-aligned buckets. These are #411's calibration input and #393's depth-bound input at once.
      The wait block's `refused` figure and the buckets' `refused` column are **not** the same
      population (#831): the figure counts the callers turned away and their waits, the column is every
      row that named no machine, and `count - refused` is therefore the slotted population #393's depth
      bounds are sized against. The estimate row is out of the first and in the second.
    * `verdicts` — the four shadows that write columns and are shown nowhere in aggregate today:
      #315's shared backlog (with #397's startability cross-tab, which is the evidence #397's acting
      commit waits for), #352's pin displacement, #344's eviction, and #165's residency shadow.
    * `per_server` / `per_model` — the same figures grouped, because every one of these decisions is
      taken per machine (a swap, a warm gate, an eviction) or per name (a depth bound, a refusal).

    Scoped exactly like the other reads: an admin sees the fleet, anyone else sees their own traffic
    plus traffic on servers they own. Identities never enter a digest at all — these are counts.

    Its quantile reads are the one part of this page that does not run on the event loop (#603, ruled
    2026-12-13): each exact percentile sorts the whole window, and a 30-day window over a storm's ledger
    is seconds of loop the router needs for inference. See `_distribution` for the two executors and the
    test that keeps them agreeing; every other read here is a single pass over the window and stays on
    the session.
    """
    conds = _window([], since, user_id, until)
    # One reader for the whole digest, so every percentile of one page sees the same database file. It is
    # a path plus a compile step, not a held connection (`monitor/ledger_reader`), and it is `None` for an
    # in-memory database — which is why the digest has two executors rather than a hard requirement.
    reader = ledger_reader()

    def _flag(cond: ColumnElement[Any]) -> ColumnElement[Any]:
        """One predicate as a summed 1/0, so a dozen counts cost one pass over the window.

        `case`, not `COUNT(*) FILTER (WHERE ...)`: the latter needs SQLite 3.30 and renders a query shape
        the rest of this module never sends, and the house pattern for a flag is already `case`
        (`_verdict_flag`, `_FAULT_FLAG`). `coalesce` so an empty window reads 0 rather than NULL — the one
        place a NULL genuinely misleads, because a digest full of NULLs reads as a broken page rather
        than as a quiet fleet.
        """
        return func.coalesce(func.sum(case((cond, 1), else_=0)), 0)

    # --- one pass over the window for the row-level counts. The two timestamps are the window's own
    # evidence: a digest saying "3 requests, first at 09:14" says something a digest saying "0 requests"
    # does not, and the difference is whether traffic has begun arriving at all.
    row = (
        await db.exec(
            select(
                func.count(),
                _flag(_SERVED_ROWS),
                _flag(_FAILED_ROWS),
                _flag(_FAULT_ROWS),
                _flag(_GAP_ROWS),
                _flag(_ABORTED_ROWS),
                # #831: the capacity figure, so the router-answered rows are out — a 200 the router wrote
                # for itself turned no caller away. The subtracted-from-`count` half of the same column
                # lives in `_histogram` and keeps them.
                _flag(_ADMISSION_ROWS),
                _flag(RequestLog.streamed.is_(True)),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
                func.coalesce(func.sum(RequestLog.cached_tokens), 0),
                # #786: the prompt tokens of the rows whose engine published a cache count, which is the
                # denominator `cached_tokens` above was actually taken over. Engines that publish nothing
                # (LM Studio, #437) put their whole prompt in the total while contributing no cached slice,
                # so a share of the two is a blend of cache behaviour and reporting coverage — and on a
                # fleet of mute engines it is 0 %, which is a claim about the caches rather than about the
                # counters. Kept as a count of tokens rather than a percentage so every surface that wants
                # the honest share can divide it against its own window.
                func.coalesce(func.sum(case((RequestLog.cached_tokens.is_not(None),
                                             RequestLog.prompt_tokens), else_=0)), 0),
                func.min(RequestLog.ts),
                func.max(RequestLog.ts),
            ).where(*conds)
        )
    ).one()
    totals = {
        "requests": int(row[0] or 0),
        "served": int(row[1] or 0),
        "failed": int(row[2] or 0),
        "faults": int(row[3] or 0),
        "unsupported": int(row[4] or 0),
        "abandoned": int(row[5] or 0),
        "refusals": int(row[6] or 0),
        "streamed": int(row[7] or 0),
        "prompt_tokens": int(row[8] or 0),
        "completion_tokens": int(row[9] or 0),
        "cached_tokens": int(row[10] or 0),
        # #786: `cached_tokens` over this is the cache share the reporting engines actually achieved;
        # over `prompt_tokens` it is the blend the line used to print. 0 means no engine published a
        # counter in this window, which is not the same as a cache that never hits (#66).
        "cache_reporting_prompt_tokens": int(row[11] or 0),
        "first_ts": row[12],
        "last_ts": row[13],
    }
    # Every rate here is over `requests`, which excludes the router's own pre-warm rows (#334) by
    # `_window`'s default: a fleet at idle spends most of its rows loading models for nobody, and a
    # failure rate computed over those would report the router's housekeeping as traffic no client made.
    out: dict[str, Any] = {"window": {"since": since, "until": until}, "totals": totals}

    # --- the failure classes, split by where they were answered. A null-server row is the router's own
    # admission decision (#133) and speaks about capacity; a server-attributed row is an engine's answer
    # and speaks about a machine. Blended into one list they speak about neither.
    #
    # #831 (option A) narrows the first list to rows a caller was actually turned away by
    # (`_ADMISSION_ROWS`): §9's estimate row is answered by the router and chooses no engine, but it is a
    # 200, so it belongs under neither heading. It is still in `totals.failed`, still in
    # `errors_by_class`, and still on the Requests page under its own class name — the digest is the one
    # surface that no longer lists it, which is what a caller-count heading asked for.
    async def _classes(*, refusals: bool) -> list[dict[str, Any]]:
        where = [*conds, _FAILED_ROWS]
        where.append(_ADMISSION_ROWS if refusals else RequestLog.server_id.is_not(None))
        found = (
            await db.exec(
                select(
                    RequestLog.error_class, func.count(),
                    func.min(RequestLog.status), func.max(RequestLog.status),
                    func.count(func.distinct(RequestLog.model_requested)), func.max(RequestLog.ts),
                )
                .where(*where)
                .group_by(RequestLog.error_class)
                .order_by(func.count().desc())
                .limit(12)
            )
        ).all()
        listed: list[dict[str, Any]] = []
        for cls, count, lo, hi, models, last in found:
            listed.append({
                # A row that failed with no class is a pre-dispatch abort, and "other" is what the
                # Requests page already calls it (#125) — one name for one bucket, or the digest and the
                # listing disagree about what the same rows are.
                "error_class": cls or "other",
                "count": int(count),
                "statuses": f"{lo}" if lo == hi else f"{lo}-{hi}",
                "models": int(models or 0),
                "last_ts": last,
            })
        return listed

    out["refusals"] = await _classes(refusals=True)
    out["engine_errors"] = await _classes(refusals=False)

    # --- #642: of the `queue_full` refusals, **which bound spoke**. Both bounds answer the one class
    # #393 comment 13464 ruled them to, so the class alone cannot say what was full, and the two answers
    # are nothing alike: the fleet's line at `queue_global_depth` means the fleet is out of slots and the
    # remedy is capacity, while #342's `queue_per_key_depth` means one credential holds its own share and
    # the remedy is that key's `waiting_bound` exception. A window refusing 90 % on one hammering key read
    # in this digest exactly like a fleet at 256, which is the misdiagnosis the ticket was filed for.
    #
    # `unrecorded` is the third figure and it is not a number to fold into either bound: a `queue_full`
    # row written before this build recorded nothing, so the honest reading is "this window mixes a router
    # that could not say" (#66). A window with no depth refusals at all answers three zeros, which is a
    # measurement rather than a gap.
    #
    # The population is the capacity predicate (#831). It reads the same rows either spelling here —
    # `queue_full` is never a router-answer class, so `_ADMISSION_ROWS` and `_NULL_SERVER_ROWS` cannot
    # differ on a row this query selects — but this figure answers "how many callers did each bound turn
    # away", so it names the predicate that means that.
    async def _depth_bounds() -> dict[str, int]:
        found = (
            await db.exec(
                select(RequestLog.queue_bound, func.count())
                .where(*conds, _ADMISSION_ROWS, RequestLog.error_class == QUEUE_FULL_CLASS)
                .group_by(RequestLog.queue_bound)
            )
        ).all()
        split = {QUEUE_BOUND_FLEET: 0, QUEUE_BOUND_PER_KEY: 0, "unrecorded": 0}
        for bound, count in found:
            key = bound if bound in QUEUE_BOUNDS else "unrecorded"
            split[key] += int(count or 0)
        return split

    out["queue_bounds"] = await _depth_bounds()

    # --- the two windows the ledger already times (#211): the queue and the warm gate. Quantiles are
    # over served rows (`_SERVED_ROWS`, #614), because a refusal's wait is a fixed ceiling rather than a
    # distribution — every `queue_timeout` row waited exactly `queue_wait_timeout_s` — while the histogram
    # covers every row so a depth bound can be sized against the whole population, split by whether the
    # deep wait bought a slot or only postponed a refusal. An attempt that got a slot and then failed is
    # in `all` and in the buckets, and not in `served`: after #614 the word means an engine answered, and
    # nothing that waited here is hidden, only re-labelled.
    quantiles = (0.5, 0.9, 0.99)
    out["queue_wait"] = {
        "all": await _distribution(db, RequestLog.queue_wait_ms, conds, quantiles=quantiles,
                                   reader=reader),
        "served": await _distribution(db, RequestLog.queue_wait_ms, conds,
                                      extra=[_SERVED_ROWS], quantiles=quantiles, reader=reader),
        # The wait paid *for a refusal*, so the capacity predicate (#831): §9's estimate carries the wait
        # its failed attempts ran up, and averaging it into "how long is a refused wait" would price a
        # wait that bought a 200 as though it had bought a refusal. The buckets below keep the raw
        # null-server spelling, because their `refused` column is subtracted from `count`.
        "refused": await _distribution(db, RequestLog.queue_wait_ms, conds,
                                       extra=[_ADMISSION_ROWS], quantiles=(), reader=reader),
        "buckets": await _histogram(db, RequestLog.queue_wait_ms, _WAIT_BUCKETS, conds),
    }
    out["load_windows"] = {
        # Two populations, because the gate ran far more often than a swap happened: `warm_gate_ms` 0
        # means "the gate asked, the model was already here" (#211), and a distribution over all gated
        # rows is 92 % zeros — `p50_ms` of 0, which is true and useless. #411 calibrates a swap, so the
        # quantiles and the buckets it reads are over the rows that actually paid one.
        "gated": await _distribution(db, RequestLog.warm_gate_ms, conds,
                                     extra=[_SERVED_ROWS], quantiles=(), reader=reader),
        "loads": await _distribution(db, RequestLog.warm_gate_ms, conds,
                                     extra=[_SERVED_ROWS, RequestLog.warm_gate_ms > 0],
                                     quantiles=quantiles, reader=reader),
        "buckets": await _histogram(db, RequestLog.warm_gate_ms, _LOAD_BUCKETS, conds,
                                    extra=[_SERVED_ROWS, RequestLog.warm_gate_ms > 0], split=False),
    }

    # --- the four shadows. Each counts its verdicts over its own evaluated rows and reports `evaluated`
    # so a switch that is off reads as "not measured" rather than as a clean bill of health (#66).
    # #381's lease, #393's pool and #355's chain yield all pick their defaults from these numbers.
    out["verdicts"] = {
        "flip": await _verdict_counts(db, RequestLog.flip_verdict, VERDICTS, conds),
        "evict": await _verdict_counts(db, RequestLog.shadow_evict_verdict, EVICT_VERDICTS, conds),
        "backlog": await _verdict_counts(db, RequestLog.backlog_verdict, BACKLOG_VERDICTS, conds),
        "lease": await _verdict_counts(db, RequestLog.shadow_lease_verdict, LEASE_VERDICTS, conds),
        "warm_wait": await _verdict_counts(db, RequestLog.warm_wait_verdict, WARM_WAIT_VERDICTS, conds),
    }

    # #475's two sides, on the rows that carry a verdict. The split is the whole point of the section:
    # a wait figure is either a projection from that machine's own queue depth and measured mean served
    # time, or the one-second floor the router answers with when nobody is queued ahead of it, and a
    # `wait-cheaper` count computed over floors is a count of comparisons against the shortest wait the
    # estimate may claim. Each mean is taken over the rows that carry that side, so an unpriced
    # population never reads as a cheap one (#66): `AVG` ignores the NULLs it was not given.
    warm_wait_totals = (await db.exec(
        select(
            _flag(RequestLog.warm_wait_drain_measured.is_(True)),
            _flag(RequestLog.warm_wait_drain_measured.is_(False)),
            func.avg(RequestLog.warm_wait_ms),
            func.avg(case((RequestLog.warm_wait_drain_measured.is_(True), RequestLog.warm_wait_ms),
                          else_=None)),
            func.avg(RequestLog.warm_wait_cost_ms),
        ).where(*conds, RequestLog.warm_wait_verdict.is_not(None))
    )).one()

    def _ms(value: Any) -> int | None:
        """Milliseconds as a whole number, `None` kept as `None` rather than as 0 (#66)."""
        return None if value is None else round(float(value))

    out["verdicts"]["warm_wait"].update({
        "drain_measured": int(warm_wait_totals[0] or 0),
        "drain_floor": int(warm_wait_totals[1] or 0),
        "mean_wait_ms": _ms(warm_wait_totals[2]),
        "mean_wait_ms_measured_drain": _ms(warm_wait_totals[3]),
        "mean_cost_ms": _ms(warm_wait_totals[4]),
    })

    # #315's cross-tab, and the one column that decides whether #397's acting commit has evidence yet.
    # `backlog_alt_startable` says what the machine could actually have done with the waiter the shared
    # backlog preferred, so `idle_fill` rows split by it separate under-use (the model was `resident` or
    # `loadable` there and the slot went unused anyway) from "idle for a reason" (`held`, `refused`, or
    # still `loading`). Until live traffic fills this column there is nothing to act on — which is
    # exactly why it is in the digest rather than left in a column no page shows.
    backlog_rows = (
        await db.exec(
            select(
                RequestLog.backlog_verdict, RequestLog.backlog_alt_startable, func.count(),
            )
            .where(*conds, RequestLog.backlog_verdict.is_not(None))
            .group_by(RequestLog.backlog_verdict, RequestLog.backlog_alt_startable)
        )
    ).all()
    cross_tab: dict[str, dict[str, int]] = {}
    for verdict, startable, count in backlog_rows:
        cross_tab.setdefault(verdict or "", {})[startable or "not recorded"] = int(count)
    idle_row = (
        await db.exec(
            select(
                func.count(),
                func.avg(RequestLog.queue_wait_ms), func.avg(RequestLog.backlog_alt_wait_ms),
                func.max(RequestLog.backlog_alt_count), func.avg(RequestLog.backlog_alt_count),
            )
            .where(*conds, RequestLog.backlog_verdict == VERDICT_IDLE_FILL)
        )
    ).one()
    backlog = out["verdicts"]["backlog"]
    backlog["startability"] = cross_tab
    # The two waits side by side are #315's acceptance bar in one line: a shared backlog may not make
    # the waiter it passed over wait materially longer than the request it preferred had already waited.
    backlog["idle_fill"] = {
        "rows": int(idle_row[0] or 0),
        "avg_wait_ms": round(idle_row[1], 1) if idle_row[1] is not None else None,
        "avg_alt_wait_ms": round(idle_row[2], 1) if idle_row[2] is not None else None,
        "max_alt_count": int(idle_row[3]) if idle_row[3] is not None else None,
        "avg_alt_count": round(idle_row[4], 1) if idle_row[4] is not None else None,
    }

    # --- #381 Phase 1: the lease's own shape, which the verdict histogram above cannot give. Counting
    # `rotation` rows says how often machines ping-pong; only the *interval* between the swap that let a
    # model go and the swap asked for now says what a ceiling would have to be to break that ping-pong
    # without holding a machine longer than its traffic wants. So `rotation_age` carries exact quantiles:
    # it is the one distribution #381's acting default is chosen from, and the reason the phase ships
    # with no default at all — the maintainer turned down arithmetic done by hand from a single observed
    # warm-gate figure, and this is the arithmetic he asked for instead.
    #
    # The other two columns are read for their mean and max rather than percentiles: a reader deciding
    # whether the rule costs anything wants "how long does a held caller wait, and how much waiting does
    # the hold buy", not a tail. Both are over the verdicts where the rule keeps the machine where it is
    # (`HELD_VERDICTS`), because the waiting on a `granted` row belongs to a different model — the one
    # being pushed out — and reading the two sums together would turn the trade the ceiling is priced from
    # into one total. Granted is therefore summed beside held, never into it.
    lease = out["verdicts"]["lease"]
    held = cast("ColumnElement[Any]", RequestLog.shadow_lease_verdict.in_(HELD_VERDICTS))
    granted = cast("ColumnElement[Any]", RequestLog.shadow_lease_verdict == VERDICT_GRANTED)
    lease["rotation_age"] = await _distribution(
        db, RequestLog.shadow_lease_age_ms, conds,
        extra=[RequestLog.shadow_lease_verdict == VERDICT_ROTATION],
        reader=reader,
    )
    lease["hold_left"] = await _distribution(
        db, RequestLog.shadow_lease_hold_ms, conds, extra=[held], quantiles=(), reader=reader)
    lease["wait_spent"] = await _distribution(
        db, RequestLog.shadow_lease_wait_ms, conds, extra=[held], quantiles=(), reader=reader)
    # Both sides of the trade in one pass: what a hold costs the caller it delays, and what it saves the
    # cohort it protects, as callers and as accrued seconds. Held and granted sit in the same row because
    # the interesting finding is their *ratio* — a fleet where holds buy far more waiting than they cost
    # is the fleet that wants a ceiling, and one where they do not is the fleet that should not have one.
    lease_sums = (await db.exec(
        select(
            _flag(held), _flag(granted),
            func.coalesce(func.sum(case((held, RequestLog.shadow_lease_wait_ms), else_=0)), 0),
            func.coalesce(func.sum(case((held, RequestLog.shadow_lease_waiters), else_=0)), 0),
            func.max(RequestLog.shadow_lease_waiters),
            func.coalesce(func.sum(case((granted, RequestLog.shadow_lease_wait_ms), else_=0)), 0),
            func.coalesce(func.sum(case((granted, RequestLog.shadow_lease_waiters), else_=0)), 0),
            func.max(RequestLog.shadow_lease_hold_ms),
        ).where(*conds, RequestLog.shadow_lease_verdict.is_not(None))
    )).one()
    lease["held_rows"] = int(lease_sums[0] or 0)
    lease["granted_rows"] = int(lease_sums[1] or 0)
    lease["held_wait_ms"] = int(lease_sums[2] or 0)
    lease["held_waiters"] = int(lease_sums[3] or 0)
    lease["max_waiters"] = int(lease_sums[4]) if lease_sums[4] is not None else None
    lease["granted_wait_ms"] = int(lease_sums[5] or 0)
    lease["granted_waiters"] = int(lease_sums[6] or 0)
    lease["max_hold_left_ms"] = int(lease_sums[7]) if lease_sums[7] is not None else None

    # --- #165 Phase 1/2's conversation columns: how much of the window's traffic is chat-shaped enough
    # to carry a conversation identity at all, and what the residency shadow thought holding would have
    # saved. #355's chain-yield trigger and #381's lease are both priced from here.
    conv = (
        await db.exec(
            select(
                func.count(RequestLog.conversation_id),
                func.count(func.distinct(RequestLog.conversation_id)),
                _flag(RequestLog.conv_turn_no > 1),
                func.max(RequestLog.conv_turn_no),
                func.count(RequestLog.shadow_conv_eligible),
                _flag(RequestLog.shadow_conv_eligible.is_(True)),
                func.coalesce(func.sum(RequestLog.shadow_saved_ms), 0),
                func.avg(RequestLog.shadow_hold_ms),
                func.max(RequestLog.shadow_hold_ms),
                func.count(RequestLog.shadow_interrupt_id),
            ).where(*conds)
        )
    ).one()
    out["verdicts"]["conversation"] = {
        "rows": int(conv[0] or 0),
        "conversations": int(conv[1] or 0),
        "chained_rows": int(conv[2] or 0),
        "max_turn": int(conv[3]) if conv[3] is not None else None,
        "shadow_evaluated": int(conv[4] or 0),
        "shadow_eligible": int(conv[5] or 0),
        "saved_ms": int(conv[6] or 0),
        "avg_hold_ms": round(conv[7], 1) if conv[7] is not None else None,
        "max_hold_ms": int(conv[8]) if conv[8] is not None else None,
        "interrupts": int(conv[9] or 0),
    }

    # --- per machine. Every one of these decisions is taken on one machine — a swap, a warm gate, an
    # eviction, a queue a machine drains — so a fleet figure that looks fine can hide the one machine
    # doing all the work. The backlog verdicts are here too, because "kept its own queue" is a fact
    # about the machine that chose to.
    server_rows = (
        await db.exec(
            select(
                RequestLog.server_id, Server.name,
                func.count(),
                _flag(_SERVED_ROWS), _flag(_FAULT_ROWS), _flag(_ABORTED_ROWS),
                _flag(RequestLog.warm_gate_ms > 0),
                func.coalesce(func.sum(RequestLog.warm_gate_ms), 0),
                func.max(RequestLog.warm_gate_ms),
                func.avg(case((RequestLog.queue_wait_ms.is_not(None), RequestLog.queue_wait_ms))),
                func.max(RequestLog.queue_wait_ms),
                _flag(RequestLog.backlog_verdict == VERDICT_CROSS_SERVER),
                _flag(RequestLog.backlog_verdict == VERDICT_IDLE_FILL),
                _flag(RequestLog.flip_verdict == VERDICT_DISPLACED),
                _flag(RequestLog.shadow_evict_verdict == VERDICT_EVICT),
                # #381: the lease verdicts here for the same reason the backlog ones are — "this machine
                # is being kept on one model while its queue wants another" is a fact about the machine
                # that chose to, and a fleet-wide held count that looks mild can be one machine thrashing
                # between two models every turn. `lease_held` covers every verdict that keeps the machine
                # where it is; `lease_rotation` is the subset being asked straight back to what its last
                # swap let go, and `lease_max_rotation_age_ms` is that machine's own worst ping-pong
                # interval — the number its ceiling has to be bigger than, read per machine rather than
                # off the fleet's aggregate, because a 3-model box and a 12-model box do not want one
                # number.
                _flag(RequestLog.shadow_lease_verdict.in_(HELD_VERDICTS)),
                _flag(RequestLog.shadow_lease_verdict == VERDICT_ROTATION),
                func.max(case((RequestLog.shadow_lease_verdict == VERDICT_ROTATION,
                               RequestLog.shadow_lease_age_ms))),
            )
            .outerjoin(Server, RequestLog.server_id == Server.id)
            .where(*conds, RequestLog.server_id.is_not(None))
            .group_by(RequestLog.server_id, Server.name)
            .order_by(func.count().desc())
            .limit(server_limit)
        )
    ).all()
    out["per_server"] = [
        {
            "server_id": sid, "server_name": name,
            "requests": int(count), "served": int(served), "faults": int(faults),
            "abandoned": int(abandoned),
            "swaps": int(swaps), "swap_ms": int(swap_ms or 0),
            "max_swap_ms": int(max_swap) if max_swap is not None else None,
            "avg_wait_ms": round(avg_wait, 1) if avg_wait is not None else None,
            "max_wait_ms": int(max_wait) if max_wait is not None else None,
            "backlog_cross_server": int(cross), "backlog_idle_fill": int(idle_fill),
            "pin_displaced": int(displaced), "evict_worth_it": int(evictable),
            "lease_held": int(lease_held), "lease_rotation": int(lease_rotation),
            "max_rotation_age_ms": (int(max_rotation_age)
                                    if max_rotation_age is not None else None),
        }
        for (sid, name, count, served, faults, abandoned, swaps, swap_ms, max_swap,
             avg_wait, max_wait, cross, idle_fill, displaced, evictable,
             lease_held, lease_rotation, max_rotation_age) in server_rows
    ]

    # --- per name. A waiting bound is a per-name decision (#393's per-model depth bound), so "is one
    # model starving" cannot be answered from a per-server table — and the refusal rows that say which
    # name is starved have no server to be grouped under at all (#133).
    model_rows = (
        await db.exec(
            select(
                RequestLog.model_requested, func.count(),
                _flag(_SERVED_ROWS), _flag(_FAULT_ROWS), _flag(_ABORTED_ROWS),
                # The digest prints this as `refused` beside the name a client asked for, and #831 ruled
                # that figure the capacity way: which name is starved, not which rows named no machine.
                _flag(_ADMISSION_ROWS),
                _flag(RequestLog.warm_gate_ms > 0),
                func.avg(case((RequestLog.queue_wait_ms.is_not(None), RequestLog.queue_wait_ms))),
                func.max(RequestLog.queue_wait_ms),
                func.max(RequestLog.ts),
            )
            .where(*conds)
            .group_by(RequestLog.model_requested)
            .order_by(func.count().desc())
            .limit(model_limit)
        )
    ).all()
    out["per_model"] = [
        {
            "model": model, "requests": int(count), "served": int(served), "faults": int(faults),
            "abandoned": int(abandoned), "refusals": int(refusals), "swaps": int(swaps),
            "avg_wait_ms": round(avg_wait, 1) if avg_wait is not None else None,
            "max_wait_ms": int(max_wait) if max_wait is not None else None,
            "last_ts": last,
        }
        for (model, count, served, faults, abandoned, refusals, swaps,
             avg_wait, max_wait, last) in model_rows
    ]
    return out


# --------------------------------------------------------------------------- speed analytics (#86)

# Columns a speed report aggregates over, in a fixed tuple order.
_SPEED_COLS = (
    RequestLog.status, RequestLog.latency_ms, RequestLog.ttft_ms,
    RequestLog.prompt_tokens, RequestLog.completion_tokens,
    # #486: cached prompt tokens, so the prefill rate counts only what the engine computed.
    RequestLog.cached_tokens,
    # #614: appended for the same reason — every index above still points at the same column — and it is
    # what lets this reader test *served* the same way the SQL readers do. A status-0 attempt has a
    # `latency_ms` and no answer in it, and a rate built from those rows measures the router's patience.
    RequestLog.error_class,
    # #436: and the same again for what the prefill denominator actually is. A streamed attempt has a
    # first token the router timed; a non-streamed one has no such boundary at all (its `ttft_ms` is its
    # `latency_ms`), so the two kinds of sample are only comparable if a surface can tell them apart.
    RequestLog.streamed,
    # #620 (ruling 23071): the hosting family, because on a family that stamps the first token before
    # prefill completes there is no prefill clock to build a rate from at all. Appended, as ever, so the
    # indices above still name the columns they always did.
    Server.engine_type,
)
_SP_ST, _SP_LAT, _SP_TTFT, _SP_PROMPT, _SP_COMPL, _SP_CACHED, _SP_ERRCLS, _SP_STREAMED, _SP_ENGINE = range(9)


def _speed_metrics(
    rows: list[tuple], min_samples: int, *, min_text_tokens: int = SPEED_MIN_TEXT_TOKENS
) -> dict:
    """Prefill / decode / output tokens-per-second over served requests, with confidence.

    Each rate is the mean of the per-request rates (same formulas as `_derived`). A rate is only
    reported when at least ``min_samples`` requests actually produced one — a single sample is never
    enough to rank a model, so a lone fast (or slow) request cannot skew the number. The per-metric
    sample counts are returned so an agent knows how much each rate is worth.

    decode_tps is only meaningful for streamed requests that report usage: a non-streamed request has
    ``ttft ≈ latency`` so its decode window collapses to ~0 and is excluded here (and by the
    ``latency > ttft`` guard). Both generation rates additionally require a reply of at least
    ``min_text_tokens`` completion tokens (#216, see `SPEED_MIN_TEXT_TOKENS`); prefill is unaffected
    by that floor because it is measured on the prompt, which a probe request sends in full.

    #486: prefill's numerator is ``_uncached_prompt`` — the prompt less the tokens the engine served
    from its prefix cache — because those cost it no computation. Two counts come back with it so a
    surface can say what the figure is worth: `prefill_samples` is the requests that had something to
    prefill (a fully-cached prompt contributes nothing, since its first token is a cache lookup), and
    `prefill_cached_reported` is how many of the requests measured at all carried a cached count. Zero
    there means the engine reports none — LM Studio reports none at all, #437 — so the rate is the
    whole prompt over TTFT, the pre-#486 figure, and the page has to say so rather than quietly
    mixing two kinds of number.

    #436 measured the third thing this rate depends on, and #620's ruling 23071 decided it. It is a
    # denominator fact: a request answered in one piece has no first token for the router to time, and
    # the ledger writes its `ttft_ms` as its `latency_ms`, so its "prefill window" contains the reply and
    # the reply's length is in the denominator. Such a row is now **refused from the rate**, exactly as
    # decode has always refused it — `prefill_refused_non_streamed` says how many, and on the live fleet
    # that was 241 of 6,682 served rows, a fleet mean of 302.3 tok/s against 17,726.3 for the streamed
    # rows of the same prompts. `prefill_streamed_samples` is kept and now equals `prefill_samples`: every
    # sample in the rate was timed to a first token, which is the invariant a caller can assert.
    #
    # The ruling's second half refuses a whole machine. On an engine family that stamps the first token
    # before prefill completes (Strata, on #620's measurement) the token is a real first-token time and
    # not a prefill clock, so its rows go to `prefill_refused_no_clock` and `prefill_tps` is None rather
    # than a number three orders of magnitude wrong. A per-model group can span machines of different
    # families, so the test is per row: a strata host contributes nothing here while a llama.cpp host
    # serving the same model still does, and the refusal counts say which of the two happened.
    """
    served = [r for r in rows if _is_served(r[_SP_ST], r[_SP_ERRCLS])]
    prefill_vals: list[float] = []
    prefill_measured = 0
    prefill_cached_reported = 0
    refused_non_streamed = 0
    refused_no_clock = 0
    decode_vals: list[float] = []
    output_vals: list[float] = []
    for r in served:
        lat, ttft, ptok, ctok = r[_SP_LAT], r[_SP_TTFT], r[_SP_PROMPT], r[_SP_COMPL]
        if ptok and ttft and ttft > 0:
            prefill_measured += 1
            if r[_SP_CACHED] is not None:
                prefill_cached_reported += 1
            computed = _uncached_prompt(ptok, r[_SP_CACHED])
            if computed:
                # The two refusals in the order a reader asks them: did this row have a first token the
                # router timed at all, and was that token a prefill clock on the machine that answered?
                if not r[_SP_STREAMED]:
                    refused_non_streamed += 1
                elif not prefill_clock_for(r[_SP_ENGINE]):
                    refused_no_clock += 1
                else:
                    prefill_vals.append(computed / (ttft / 1000.0))
        if ctok and ctok >= min_text_tokens and lat is not None and ttft is not None and lat > ttft:
            decode_vals.append(ctok / ((lat - ttft) / 1000.0))
        if ctok and ctok >= min_text_tokens and lat and lat > 0:
            output_vals.append(ctok / (lat / 1000.0))

    def rate(vals: list[float]) -> float | None:
        if len(vals) < min_samples:
            return None
        return round(sum(vals) / len(vals), 1)

    return {
        "samples": len(served),
        "prefill_samples": len(prefill_vals),
        "decode_samples": len(decode_vals),
        "output_samples": len(output_vals),
        "prefill_measured": prefill_measured,
        "prefill_cached_reported": prefill_cached_reported,
        # Equal to `prefill_samples` since #620 refused the rows without a first token: the field is what
        # #436 published to make the mixture visible, and it stays so a caller can assert it is gone.
        "prefill_streamed_samples": len(prefill_vals),
        "prefill_refused_non_streamed": refused_non_streamed,
        "prefill_refused_no_clock": refused_no_clock,
        "prefill_tps": rate(prefill_vals),
        "decode_tps": rate(decode_vals),
        "output_tps": rate(output_vals),
    }


async def speed_report(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    min_samples: int = 3, limit: int | None = 50, min_text_tokens: int = SPEED_MIN_TEXT_TOKENS,
) -> dict:
    """Tokens-per-second at three granularities: per model, per server, per (server, model).

    Per-model-on-server groups by ``model_resolved`` — the concrete model actually served — not
    ``model_requested`` (which may name a virtual model). Returns the three lists plus the
    ``window`` start and the ``min_samples`` gate so callers can reason about confidence.
    ``min_text_tokens`` (#216) is the completion-token floor a sample must clear to count towards a
    generation rate, reported back alongside ``min_samples`` so a surface can say *why* a rate is
    missing instead of showing a bare dash.
    Each list is ranked by samples and cut at ``limit`` (the speed board's top-N); ``limit=None``
    returns every group — the model catalog needs the full table, not a leaderboard, or a
    low-rank model's row would silently report zero samples (#86, found by the #100 suite).
    """
    conds = _window([], since, user_id, until)
    rows = (
        await db.exec(
            select(RequestLog.server_id, RequestLog.model_resolved, Server.name, *_SPEED_COLS)
            .outerjoin(Server, RequestLog.server_id == Server.id)
            .where(*conds)
        )
    ).all()

    by_model: dict[str, list[tuple]] = defaultdict(list)
    by_server: dict[int | None, list[tuple]] = defaultdict(list)
    by_server_model: dict[tuple[int | None, str], list[tuple]] = defaultdict(list)
    server_names: dict[int | None, str | None] = {}
    for row in rows:
        sid, mres, sname = row[0], row[1], row[2]
        metrics_row = row[3:]
        by_server[sid].append(metrics_row)
        server_names[sid] = sname
        if mres:  # a concrete model was served; group it per-model and per-(server,model)
            by_model[mres].append(metrics_row)
            by_server_model[(sid, mres)].append(metrics_row)

    models = [{"model": m, **_speed_metrics(v, min_samples, min_text_tokens=min_text_tokens)}
              for m, v in by_model.items()]
    servers = [
        {"server_id": sid, "server_name": server_names.get(sid),
         **_speed_metrics(v, min_samples, min_text_tokens=min_text_tokens)}
        for sid, v in by_server.items()
    ]
    server_models = [
        {"server_id": sid, "server_name": server_names.get(sid), "model": mres,
         **_speed_metrics(v, min_samples, min_text_tokens=min_text_tokens)}
        for (sid, mres), v in by_server_model.items()
    ]
    for lst in (models, servers, server_models):
        lst.sort(key=lambda d: d["samples"], reverse=True)

    return {
        "window_start": since.isoformat(),
        "min_samples": min_samples,
        "min_text_tokens": min_text_tokens,
        "models": models[:limit],
        "servers": servers[:limit],
        "server_models": server_models[:limit],
    }


# --------------------------------------------------------------------------- unified per-server stats (#204)
# One stat set per server, quoted identically by the dashboard, the Servers page and Analytics.
# Before this, three surfaces named the same ideas differently: `Tok/s` meant an EWMA on the
# dashboard and a windowed decode rate on Analytics, errors were a rate in one place and a count
# in another, and no page showed a server's tokens at all. These keys are that contract —
# `templates/_server_stats.html` is the only place they are rendered, and a page supplies the
# window it measured rather than inventing its own vocabulary.
#
# Two measurements deliberately coexist and are labelled as such:
#   * `ewma_*`   — live estimate over the last few requests (`routing/metrics.py`), what the
#                  `fastest` strategy routes on. Not an average.
#   * `avg_*` / `*_tps` — windowed over `since`, the same figures the analytics REST reports.
PER_SERVER_STATS: tuple[str, ...] = (
    # what the viewer may inspect at all: False for a server merely shared with them (#206),
    # in which case every field below reads None rather than a value or a zero
    "owned",
    # live queue + serving state (in-memory, no window)
    "active", "queued", "max_concurrent", "serving_model", "single_model_mode", "status",
    # #333: the router's own recent model-swap behaviour on this machine — swaps it caused,
    # candidates the swap cooldown passed over, models held out of a reload — counted over the
    # cooldown window rather than the page's `since`. In-memory like the six above.
    "swaps_in_window", "swap_refusals", "swap_holds",
    # windowed counts
    "requests", "errors", "unsupported", "error_rate", "prompt_tokens", "completion_tokens",
    # #752: route-level refusals this machine was the subject of, counted from `relay_server_id`
    # rather than `server_id`. Beside `errors` and never inside it — see that field's own tooltip and
    # `relay_failures_by_server` for why a chain read that never routed is a separate fact.
    "relay_failures",
    # windowed averages over served dispatches
    "avg_ttft_ms", "avg_latency_ms", "avg_queue_wait_ms", "pin_hit_rate", "warm_ready_rate",
    # windowed average tokens/sec, gated on a minimum sample count (speed_report, #86). The
    # per-rate sample counts (#216) say *why* a rate is missing: `speed_samples` is the served
    # requests in the window, the two `speed_*_samples` count only the requests that actually
    # generated text, so a page can distinguish "not enough traffic yet" from "traffic that never
    # generated anything worth measuring". #489: the shared table draws `prefill_tps` and
    # `decode_tps`; `output_tps` stays computed and stays on this row — the REST surface and the
    # Analytics per-model table both show it, and a caller of the rollup may want it — but it no
    # longer shares a cell with the two rates it is routinely mistaken for.
    "prefill_tps", "decode_tps", "output_tps", "speed_samples",
    "speed_decode_samples", "speed_output_samples",
    # live EWMA, kept distinct
    "ewma_ttfb_ms", "ewma_latency_ms", "ewma_tps",
    # #706: the engine reported no cached count on any measured prefill in the window, so cached-ratio
    # readings are blind on this box. A boolean, not a windowed figure, so #206 keeps it for a grantee
    # (it describes the engine, like `status` and the engine tag) — see `server_rollup` for the ruling.
    # Per-window, not per-engine: the speed report is scoped to the viewer's own traffic.
    "engine_cache_blind",
)


# The windowed half of a rollup row, #206. `routing_by_server`/`speed_report` scope a non-admin's
# window to "their own requests + requests on servers they own", so a foreign server's aggregate
# would silently answer "how much did *you* use it?" while an owned row answers "everything
# attributed to it" — two different questions in one column, which is exactly the drift #204 was
# filed to remove. A row the viewer does not own therefore withholds the whole windowed set:
# dashes everywhere rather than a partial, differently-measured picture of someone else's engine.
WINDOWED_SERVER_FIELDS: tuple[str, ...] = (
    "requests", "served", "errors", "unsupported", "error_rate", "prompt_tokens",
    "completion_tokens", "relay_failures",
    "avg_queue_wait_ms", "avg_ttft_ms", "avg_latency_ms", "pin_hit_rate", "warm_ready_rate",
    "prefill_tps", "decode_tps", "output_tps", "speed_samples",
    "speed_decode_samples", "speed_output_samples",
)


async def server_rollup(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None,
    is_admin: bool, min_samples: int = 3,
) -> list[dict]:
    """Every server the viewer can access, with the one per-server stat set attached.

    The live half comes from `server_status` (scheduler/metrics registries — no window), the
    windowed half from `routing_by_server` (counts, tokens, served-only averages, pin/warm rates)
    and `speed_report` (average tokens/sec, gated so a cold server is not ranked on one request).
    `speed_samples` plus `speed_decode_samples`/`speed_output_samples` (#216) travel with the rates
    so a surface can say whether a missing figure means too little traffic or traffic that never
    generated text worth measuring.
    For a server merely shared with the viewer, `server_status` already nulls the owner's own live
    fields and this nulls `WINDOWED_SERVER_FIELDS` too (#206), leaving name, id and health status —
    enough to route to it, not enough to profile it. `connect_mode` is nulled with the owner-only
    set (#194), so a grantee cannot tell a directly-reached engine from one behind a tunnel agent.
    A server with no traffic in the window still gets a row with zeroes and Nones: silence is a
    fact about a server, and dropping the row would make the fleet table disagree with the
    Servers page. Out-of-queue refusals stay out of a server's numbers (#133) — they were the
    router's admission decision, not this engine's work. The one route-level fact that does reach a
    row is `relay_failures` (#752), counted from `relay_server_id` on a separate reader so #133's rate
    keeps answering "what did this machine answer".
    """
    servers = await server_status(db, user_id=user_id, is_admin=is_admin)
    scope = None if is_admin else user_id
    routing = {
        r["server_id"]: r
        for r in await routing_by_server(db, since=since, until=until, user_id=scope, limit=None)
    }
    speed = {
        r["server_id"]: r
        for r in (await speed_report(
            db, since=since, until=until, user_id=scope, min_samples=min_samples, limit=None
        ))["servers"]
    }
    # #752: the route-level half, read from the column #133's readers deliberately ignore. A machine
    # with none of these is absent from the map, so the row writes the 0 rather than dropping it.
    relay = await relay_failures_by_server(db, since=since, until=until, user_id=scope)
    out: list[dict] = []
    for s in servers:
        r = routing.get(s["id"], {})
        sp = speed.get(s["id"], {})
        row = {
            **s,
            "requests": r.get("requests", 0),
            "served": r.get("served", 0),
            "errors": r.get("errors", 0),
            # #234: beside `errors`, and withheld with the rest of the windowed set (#206).
            "unsupported": r.get("unsupported", 0),
            # #752: beside the fault count, never inside it or under the rate. The machine is named by
            # a refusal row that is null-server on purpose, so this is the only place a chain read that
            # never routed reaches the machine's own row.
            "relay_failures": relay.get(s["id"], 0),
            "error_rate": r.get("error_rate"),
            "prompt_tokens": r.get("prompt_tokens", 0),
            "completion_tokens": r.get("completion_tokens", 0),
            "avg_ttft_ms": r.get("avg_ttft_ms"),
            "avg_latency_ms": r.get("avg_latency_ms"),
            "avg_queue_wait_ms": r.get("avg_queue_wait_ms"),
            "pin_hit_rate": r.get("pin_hit_rate"),
            "warm_ready_rate": r.get("warm_ready_rate"),
            "prefill_tps": sp.get("prefill_tps"),
            "decode_tps": sp.get("decode_tps"),
            "output_tps": sp.get("output_tps"),
            "speed_samples": sp.get("samples", 0),
            # #216: the served requests that actually generated measurable text. A page names the
            # missing gate with these instead of leaving a bare dash to be read as "this engine is
            # slow".
            "speed_decode_samples": sp.get("decode_samples", 0),
            "speed_output_samples": sp.get("output_samples", 0),
            # #706: the engine reported no cached count on any measured prefill in the window, so
            # every cached-ratio reading here is blind — LM Studio's Chat Completions door and the
            # llama.cpp family behind it (#437, #209/#210). Derived from the rows with thrash's
            # `unmeasured` discipline: `prefill_measured > 0` with `prefill_cached_reported == 0`
            # says the instrument saw prefill to measure and the engine never confessed a cache,
            # while a cold server (nothing measured) stays False — an absent reading is not a blind
            # one. The speed report is scoped to the viewer's own traffic, so the verdict is
            # per-window: a grantee with no traffic of their own reads False, not blind.
            #
            # #206 visibility: this is *not* in `WINDOWED_SERVER_FIELDS`, so the key survives the
            # masking that nulls the owner-only set — like `status` and the engine-type tag, it is
            # meant to describe the engine rather than the traffic. Note what that does and does not
            # buy: the derivation reads `sp`, the *viewer's* speed report, and `speed_report` above is
            # scoped to `user_id=scope`, so for a grantee `sp` is empty and this evaluates False. The
            # badge is therefore owner-or-admin-only in practice, and a grantee sees the key as False
            # rather than seeing the engine's real verdict. That is the honest reading of a figure
            # this function cannot compute for them; widening it would mean deriving cache-blindness
            # from something not scoped to the viewer, which no current read offers. The counts behind
            # it are the owner's and are masked with the rest of the windowed set; the badge's tooltip
            # quotes no windowed figure for exactly that reason.
            "engine_cache_blind": bool(
                sp.get("prefill_measured", 0) and not sp.get("prefill_cached_reported", 0)
            ),
        }
        if not s["owned"]:
            # Zeroes would read as "this engine served nothing", which is a claim about someone
            # else's machine; None reads as "not yours to see", which is the truth (#206).
            for key in WINDOWED_SERVER_FIELDS:
                row[key] = None
        out.append(row)
    return out


def _request_row(
    log: RequestLog, *, key_name: str | None, username: str | None, server_name: str | None,
    pinned_name: str | None, server_owner_id: int | None, user_id: int | None,
    engine_type: str | None = None,
    server_display_name: str | None = None,
    relay_server_name: str | None = None,
    relay_server_display_name: str | None = None,
) -> dict[str, Any]:
    """One ledger row as the dict every per-request surface shows, with #206's masking applied.

    Shared by `recent_requests` and `request_detail` (#408) on purpose: the masking rules — whose
    timings are whose, when a key label becomes "another user's key", when a pinned machine becomes
    "another server" — are the part most likely to be subtly wrong, and a detail page that reimplemented
    them would be a second answer to "what may this viewer see" for the same row.

    The caller supplies the joined names (`recent_requests` joins them, and a detail read joins the
    same tables); everything else is read off the row itself. `server_owner_id` is the one fact the
    join adds for #471, and only the id — no owner name reaches here, so this function cannot name a
    stranger's account even by accident. `engine_type` (#620) is the other fact the join adds: the
    hosting family decides whether this row's first token is a prefill clock, so a prefill figure that
    would be fiction on that machine is not derived at all.
    """
    derived = _derived(
        latency_ms=log.latency_ms, ttft_ms=log.ttft_ms, queue_wait_ms=log.queue_wait_ms,
        prompt_tokens=log.prompt_tokens, completion_tokens=log.completion_tokens,
        cached_tokens=log.cached_tokens,
        streamed=log.streamed, engine_type=engine_type,
    )
    # Cached vs uncached input (#66): uncached is only known when the engine reported a
    # cached count; otherwise it stays None (unknown), distinct from a genuine 0. That is a
    # stricter question than `_uncached_prompt` answers — a rate needs a number either way and
    # falls back to the whole prompt — so the two disagree by design on a row from an engine that
    # reports no cached count: `uncached_tokens` is None ("cannot be known"), while
    # `derived["prefill_tps"]` is the whole-prompt figure, labelled as such wherever it is shown.
    cached = log.cached_tokens
    uncached = None
    if log.prompt_tokens is not None and cached is not None:
        uncached = log.prompt_tokens - cached
    # #206: another account's row keeps its timings and token counts — that is the server
    # owner's load picture — while the account and key behind it stay that account's own.
    # #334: the router's own pre-warm row is not a stranger's request either. It has no account
    # to mask because there was none, so it is labelled the router's work rather than reported as
    # someone who never connected — the same exception #208 makes for keyless traffic.
    router_work = is_router_work_row(log)
    foreign = is_foreign_row(log.user_id, user_id) and not router_work
    anonymous = is_anonymous_row(log)
    # #352: the machine a pin pointed at is part of the routing map of whoever made this
    # request, so on another account's row it is withheld like their key is (#206). A keyless
    # row keeps it: there is no account whose map could be leaked, the same exception
    # `usage_by_key` makes rather than reporting a stranger who does not exist.
    pinned_masked = foreign and not anonymous
    return {
        "id": log.id, "ts": log.ts,
        "client_ip": log.client_ip, "key_id": None if foreign else log.key_id,
        "key_name": OTHER_KEY if foreign else key_name,
        "username": OTHER_USER if foreign else username, "masked": foreign and not anonymous,
        # #208: the marker is the only way to tell "nobody had a key" apart from an older row
        # the router never attributed. Such a row is nobody's identity, so it is never masked.
        "anonymous": anonymous, "auth_source": log.auth_source,
        # #334: true when the router wrote this row about an attempt of its own, so a reader can
        # tell a pre-warm from an unattributed request without reading the absent identities as a
        # claim about who made it.
        "router_work": router_work,
        "model": log.model_requested, "model_resolved": log.model_resolved,
        # #760: the profile this row asked for, when it asked for one — the fact the request log
        # and the dashboard mark the model cell with (colour + glyph) and resolve inline after
        # it. Not an identity and not masked: on a virtual row `model` already carries this
        # same string, so exposing it widens nothing a viewer may see (#206 never masks the
        # model columns). Null on every real-model row and on rows written before the column.
        "virtual_profile": log.virtual_profile,
        "server_id": log.server_id, "server_name": server_name,
        # #986: display name first (the server card's label), slug kept as tooltip/fallback.
        "server_display_name": server_display_name,
        # #752/#986: route-level refusals keep `server_id` NULL and name the machine they were
        # about in `relay_server_id`; the log shows that machine as `relay · <name> #<id>` rather
        # than an em dash. Names are resolved defensively like server_name above.
        "relay_server_id": log.relay_server_id,
        "relay_server_name": relay_server_name,
        "relay_server_display_name": relay_server_display_name,
        # #471: the two facts the ownership ladder is made of, so a remote reader can measure SPEC-P1
        # and SPEC-F2 instead of reporting `nodata`. Both tiers are the router's **own admission
        # decision** — which rung it put this request on — so they survive masking like `error_class`
        # and #315's `backlog_alt_rank`: a tier is a class the router chose, not an identity behind the
        # request, and a server owner learning that a stranger's row was tiered High tells them
        # something about this router's queue, not about that stranger's account.
        # `caller_is_owner` is the ladder's other half. It is derived here, from the row's account id
        # and the resolved server's owner id, rather than carried as those ids: #206 puts `owner_id`
        # and `owner` among the server fields a grantee never sees, and this listing's viewers include
        # grantees — a caller reading their own row on a machine shared to them must not learn whose
        # engine answered. A relation answers the ladder's question without naming anybody: on a
        # foreign row the most it can say is "this caller is not the owner", which `masked` already
        # says. Null where no machine was resolved — a refusal has no machine to be owned by, which is
        # the same #133 silence the server columns carry.
        # A tier is null where the row predates the columns, or where there was no key tier to record
        # (#208's keyless caller): "not recorded", never "low" (#66).
        "key_priority": log.key_priority.value if log.key_priority else None,
        "request_priority": log.request_priority.value if log.request_priority else None,
        "caller_is_owner": (
            None if server_owner_id is None
            else log.user_id is not None and log.user_id == server_owner_id
        ),
        "status": log.status, "error_class": log.error_class,
        # #234 Part 2: on a gap row, why the router asked this server. Kept on a masked row like
        # `error_class` — it is a fact about the router's routing choice on the viewer's own
        # server, not an identity. Null on every other row and on rows written before #234.
        "gap_reason": log.gap_reason,
        # #341: on a refusal row, which hosts admission ruled out and under which rule. Like
        # `error_class` it is a fact about the router's own decision, not an identity, and it is
        # only ever on a null-server row — a refusal never appears in a server-scoped listing, so
        # a foreign owner cannot read another fleet's exclusion list. Null on a served row.
        "admission_note": log.admission_note,
        # #609: #314's hop on the row the hop produced — the machines this request's walk was refused at
        # with `queue_full` and then walked past, which is what a served row could never say before this
        # column (#341's note belongs to refusals only). Masked like `flip_pinned_server_id` and
        # `chain_rehome_server_id` (#206): the machines named here are not this row's server, so on a
        # foreign row they are somebody else's fleet. Null where nothing was hopped past, and on every
        # row written before #609 (#66: the two are not separable from the row).
        "queue_full_skipped_ids": None if pinned_masked else log.queue_full_skipped_ids,
        # #642: which depth bound refused this caller, on the refusal row it produced. Not masked: the
        # value names a rule (`fleet` / `per_key`), not a machine and not an identity, so a grantee
        # reading their own refused row learns something about this router's queue and nothing about
        # anybody else. Null on a served row and on every row written before #642.
        "queue_bound": log.queue_bound,
        # #352: the displacement shadow's verdict for this attempt, the machine its pin pointed
        # at, and what rebuilding its prompt there would cost. The verdict and its price are
        # facts about the router's own decision, like `error_class`, so they survive masking;
        # the pinned machine is the caller's routing map and does not (#206). Read the cost
        # against `queue_wait_ms` on the same row: that wait is what leaving the pin removed.
        # Null on every row written before #352 and on every row the shadow did not evaluate.
        # #673's count is the half these three could not say: how many waiters on the pinned machine
        # outranked this request when the verdict was weighed. It is why `no_alt` became readable — 0
        # with it is "late, not outranked", 3 is the case the rule exists for — and the reason the
        # verdict vocabulary stayed as it is instead of gaining a second `no_alt` name that would have
        # re-labelled rows already written. It survives masking on #471's line, drawn at the same place
        # by `backlog_alt_count`: a waiter *count* is a shape of the router's own queue, where whose
        # waiters they are is an identity. Null where the count was never taken, which includes the
        # `chain` verdict's rows and every row written before this column.
        "flip_verdict": log.flip_verdict, "flip_cost_ms": log.flip_cost_ms,
        "flip_outranking": log.flip_outranking,
        "flip_pinned_server_id": None if pinned_masked else log.flip_pinned_server_id,
        "flip_pinned_server_name": OTHER_SERVER if pinned_masked else pinned_name,
        # #344: the resident-model eviction shadow — what was resident on this machine, what
        # pushing it out would cost that conversation, and what waiting on this machine the swap
        # would have removed. Like `model_status` and `flip_cost_ms` these describe the machine
        # the request landed on rather than the caller's routing map, so they survive masking,
        # and a server-scoped listing can only ever show the viewer's own engine. Read
        # `shadow_evict_saved_ms` against `queue_wait_ms` on the same row. Null on every row
        # where the question was not asked (#66): the switch off, not a single-model host, the
        # wanted model already resident, nothing else resident, or a refusal that is not about a
        # swap.
        "shadow_evict_verdict": log.shadow_evict_verdict,
        "shadow_evict_model": log.shadow_evict_model,
        "shadow_evict_cost_ms": log.shadow_evict_cost_ms,
        "shadow_evict_saved_ms": log.shadow_evict_saved_ms,
        "shadow_evict_waiters": log.shadow_evict_waiters,
        # #381 Phase 1: the rotation lease — which model the grace half of the rule keeps this machine
        # on, how long the caller wanting the other one waits for that answer, the waiting on this
        # machine that answer spends, and how long the machine has been rotating. Where #344's five
        # columns above ask whether pushing the resident out was *worth it*, these six say what the
        # rule does with the machine regardless: #344's question only exists when something is resident
        # to push, and a machine held by #333's ping-pong timer answers that question with `cooldown`
        # and stops there. Same masking rule as the five above — every one describes the machine the
        # request landed on, which is what that machine's owner is allowed to know about their own
        # engine (#206). NULL where the rule had nothing to say (#66): the switch off, not a
        # single-model host, the wanted model already resident, nothing else resident, and for the two
        # wait columns a machine this router has never queued on or a verdict with no side to spend.
        # Read `shadow_lease_hold_ms` against `queue_wait_ms` on the same row: on a request the quiet
        # period queued, the second is the first acting.
        "shadow_lease_verdict": log.shadow_lease_verdict,
        "shadow_lease_owner": log.shadow_lease_owner,
        "shadow_lease_hold_ms": log.shadow_lease_hold_ms,
        "shadow_lease_wait_ms": log.shadow_lease_wait_ms,
        "shadow_lease_waiters": log.shadow_lease_waiters,
        "shadow_lease_age_ms": log.shadow_lease_age_ms,
        # #315: the shared-backlog counterfactual for this row's dispatch — who one global queue
        # would have put in this machine's slot instead, and how long that waiter had already been
        # waiting. The verdict and its rank are the router's own queue decision, so they survive
        # masking like `error_class`; `backlog_alt_model` names a model, which this listing already
        # shows unmasked for every row. Read `backlog_alt_wait_ms` against `queue_wait_ms`: the two
        # are the waits of the two candidates for the same slot. Null where no question was asked
        # (#66), and on every row written before #315.
        "backlog_verdict": log.backlog_verdict,
        "backlog_alt_rank": log.backlog_alt_rank,
        "backlog_alt_wait_ms": log.backlog_alt_wait_ms,
        "backlog_alt_model": log.backlog_alt_model,
        "backlog_alt_count": log.backlog_alt_count,
        # #397: of that preferred waiter's model, what this machine could actually have done — the
        # `routing/startability` vocabulary (`resident` / `loading` / `loadable` / `held` /
        # `refused` / `unknown`). It turns `idle_fill` from "a slot went unused" into "a slot went
        # unused while something that could have run here was waiting elsewhere", which is the
        # difference between under-use and a machine that was idle for a reason. Null where the
        # question was not asked (#66), and on every row written before #397.
        "backlog_alt_startable": log.backlog_alt_startable,
        # #475: SPEC-Q2's start-vs-wait shadow on this dispatch — where the start-now order sent the
        # request to a machine that could begin it while another one already held the model and was
        # mid-turn, the row carries both sides of that choice. `warm_wait_ms` is that other machine's
        # projected drain (#362's own `Retry-After` estimate, which counts what is queued ahead and not
        # the turn already running, so it is optimistic about waiting) and `warm_wait_cost_ms` is what
        # rebuilding this request's prompt on the machine chosen was expected to cost at #165's rate
        # (one rate across a fleet whose engines differ, per #438, so it is optimistic the other way).
        # `warm_wait_drain_measured` says which kind of figure the wait is — `true` a projection from
        # that box's own queue depth and measured mean served time, `false` the one-second floor a box
        # with nobody queued ahead of it answers with — which is what keeps a ratio over floors from
        # reading as a ratio over measurements. The verdict names which side won, or `unpriced` when one
        # side could not be read at all, so an unpriced population never reads as agreement. Four figures
        # and not five: the spared machine's **id** stays on the ledger, because this is a counterfactual
        # machine — one the router deliberately did not use — and a second machine's identity is #206's
        # to decide about, not a shadow's. Null where no such trade was observed (#66).
        "warm_wait_verdict": log.warm_wait_verdict,
        "warm_wait_ms": log.warm_wait_ms, "warm_wait_cost_ms": log.warm_wait_cost_ms,
        "warm_wait_drain_measured": log.warm_wait_drain_measured,
        # #355: SPEC-C1's shadow half on a chained turn — what the request's own body carried, what
        # replaying that history on a stranger machine would cost, and how able the rest of this
        # key's fleet was to start the chain's model. Every one describes the **shape** of a body the
        # router read and immediately threw away: no conversation content is stored anywhere, which is
        # the privacy half of the ruling and the reason these four are four rather than a history.
        # They survive masking for the same reason `flip_verdict` and `backlog_alt_startable` do —
        # they are facts about the router's own decision, not an identity or a caller's routing map.
        # The wait the ruling asked about is not repeated here: a chained turn has exactly one
        # candidate, so `queue_wait_ms` on this same row **is** the wait on the machine holding the
        # prefix. Since #633 the same four columns also ride a turn identified by its own prefix hash,
        # where the turn has a whole candidate list and the holder is inferred from the pin — on those
        # rows the wait is simply the wait this caller spent, and `conv_parent_verdict` being NULL is
        # what tells the two populations apart. NULL means no question was asked (#66): the switch off,
        # a body neither classifier reads (no `input`, no `messages`), a request with no conversation
        # identity at all — keyless traffic, or the single-shot speech and image routes — and every row
        # written before #355. `chain_alt_count` 0 is not a gap —
        # it is the answer "asked, and no other server this key may use offers this model".
        "chain_reconstructable": log.chain_reconstructable,
        "chain_replay_cost_ms": log.chain_replay_cost_ms,
        "chain_alt_startable": log.chain_alt_startable,
        "chain_alt_count": log.chain_alt_count,
        # #355's acting pair: the machine this chained turn left and why it could not serve the turn.
        # These two are the only way to tell a served chain that was re-homed from one the pinned route
        # held, so a reader of this row can see the ruling act, and the cold re-prefill it paid is
        # already above in `chain_replay_cost_ms`. NULL means the turn did not move. The machine is the
        # caller's routing map — the box their own chain had been running on — so on another account's
        # row it is withheld exactly as `flip_pinned_server_id` is (#206); the reason word is a fact
        # about the router's decision, like `error_class`, and stays.
        "chain_rehome_server_id": None if pinned_masked else log.chain_rehome_server_id,
        "chain_rehome_reason": log.chain_rehome_reason,
        # #513: SPEC-F4's acting half on the queue side — how many places this request's admission took
        # from lower-ranked waiters, how many times it was itself sent back to the tail while waiting, and
        # the rank of the arrival that last pushed it. Both directions are on the same row so a reader of
        # one refusal can see whether that wait was pushed or pushy; a livelock is the pattern of the
        # second number rising on rows that end in `queue_timeout`. None where nothing happened, which is
        # every request that never reached the depth bound (#66). A rank, not an identity, so these need
        # no masking: they say nothing about who was displaced (#206).
        "queue_displacements": log.queue_displacements,
        "queue_times_displaced": log.queue_times_displaced,
        "queue_pushed_by_rank": log.queue_pushed_by_rank,
        # #408: #165's Phase-1 conversation identity and Phase-2b residency shadow, surfaced for the
        # detail view. They were already written and already read by `thrash_report`, but only in
        # aggregate — nothing could answer "what did the router think about *this* request".
        # `conversation_id` is the router's own hash of the request's conversation shape, never its
        # content, so it survives on a masked row like the verdicts do: it names a conversation, not a
        # person, and without it the residency verdicts on the row cannot be grouped into the turns
        # they were weighed against.
        "conversation_id": log.conversation_id, "conv_turn_no": log.conv_turn_no,
        "conv_prefix_blocks": log.conv_prefix_blocks, "conv_chain_chars": log.conv_chain_chars,
        # #514: whether a `previous_response_id` the caller supplied backed this identity, resolved it,
        # contradicted it, or was a name the router has no record of. NULL means no parent was named —
        # the difference between "the caller said nothing about a conversation" and "the caller agreed
        # with what the router inferred" (#66).
        "conv_parent_verdict": log.conv_parent_verdict,
        # `shadow_conv_eligible` says the residency question was asked and answered false or true; NULL
        # means it was never asked (#66). `shadow_hold_ms`/`shadow_saved_ms` are the two sides of the
        # hold #381's lease is priced from, and `shadow_interrupt_id` names the conversation a load
        # would have interrupted. `shadow_residency_server_id` (#532's Q2 ruling) is the machine those
        # three were computed from — not necessarily `server_id`, because the fleet award can move the
        # dispatch after the shadow is asked — so on another account's row it is withheld exactly as the
        # residency machine ids below are (#206).
        "shadow_conv_eligible": log.shadow_conv_eligible, "shadow_hold_ms": log.shadow_hold_ms,
        "shadow_saved_ms": log.shadow_saved_ms, "shadow_interrupt_id": log.shadow_interrupt_id,
        "shadow_residency_server_id": None if pinned_masked else log.shadow_residency_server_id,
        # #439: the acting half on this same row, kept beside the counterfactual rather than merged
        # into it. A residency wait is what this caller actually waited **before** a slot was taken
        # — 0 means residency was consulted and the arrival went straight through, NULL that it never
        # was — `residency_declined_by` names the rule that refused a considered hold, and
        # `residency_saved_ms` is the re-prefill the hold was buying. A request page that showed the
        # shadow and not this half would let an operator read "the rule would have held" while the
        # router really did hold, or the other way round.
        # #532's Q1 ruling splits the wait one column per ask: `residency_wait_ms` is the box the
        # candidate walk asked, `residency_reask_wait_ms` the box the fleet award granted. What this
        # caller really waited is the sum, so a reader who wants one number adds the two, and the pair of
        # machine ids below is what each term is read against.
        "residency_wait_ms": log.residency_wait_ms,
        "residency_reask_wait_ms": log.residency_reask_wait_ms,
        "residency_saved_ms": log.residency_saved_ms,
        "residency_declined_by": log.residency_declined_by,
        # #446: the two facts that make a long hold a reading. `residency_wait_bound` names the rule that
        # produced the wait — `turn` / `window` / `grace`, or `hold-cap` when nothing measured bounded it
        # — and `residency_pair_waiters` counts who else was standing for this machine and model, which
        # is the difference between a cap-length hold starved by a warm prefix and one the router simply
        # could not price. NULL means residency never asked; 0 on the count is an answer (#66).
        "residency_wait_bound": log.residency_wait_bound,
        "residency_pair_waiters": log.residency_pair_waiters,
        # #532: which machine each answer above was about — the box this request's candidate walk queued
        # against, and the box the fleet award handed its slot from after it moved the request (#531). They
        # are what makes a residency wait attributable now that each ask has its own column: read
        # `residency_wait_ms` against the first id and `residency_reask_wait_ms` against the second, and a
        # term whose id is not `server_id` is seconds spent defending a machine the request walked away
        # from. Both name a machine in the caller's routing map, so on another account's row they are
        # withheld exactly as the pin's and the chain re-home's are (#206). NULL means that question was
        # never asked (#66).
        "residency_asked_server_id": None if pinned_masked else log.residency_asked_server_id,
        "residency_reask_server_id": None if pinned_masked else log.residency_reask_server_id,
        # #569: whose warm claim the wait above was defending, as two relations rather than an account.
        # These are not masked, and the reason is #471's: `caller_is_owner` on the same row was ruled a
        # class the router chose rather than an identity behind a request, so it survives on a masked
        # row for exactly the readers who need to measure something — and these two are the same shape.
        # `residency_holder_same_account` tells a caller whether the seconds they paid were spent behind
        # their own other conversation; `residency_holder_owns_asked` tells an operator whether a hold
        # was defending the box's owner or somebody else's claim, which is the population #570's ruled
        # 20 s cap applies to. Neither names a machine or an account, so a grantee reading their own row
        # on a shared box learns nothing about who else is on it. NULL means the holder was not known —
        # a resident older than this build, or a keyless caller — which stays distinct from False (#66).
        # #765 adds the caller's own relation to the asked machine, because the two above cannot identify
        # the capped population on their own: `residency_holder_owns_asked` is False for a stranger
        # waiting behind another stranger too, and #570's ruling leaves that pair alone. With this column
        # the population is the three relations read together, and a window can say how often the cap was
        # in play as well as how often it fired. Same shape, same ruling: a relation, no identity,
        # unmasked for the same reason, NULL where either side has no account.
        "residency_holder_same_account": log.residency_holder_same_account,
        "residency_holder_owns_asked": log.residency_holder_owns_asked,
        "residency_caller_owns_asked": log.residency_caller_owns_asked,
        "queue_wait_ms": log.queue_wait_ms, "ttft_ms": log.ttft_ms,
        # #211: the warm-handoff load window on this attempt. Read beside the queue wait and the
        # latency: the three are consecutive, so a JIT host's load seconds stop being unattributed.
        "warm_gate_ms": log.warm_gate_ms,
        "router_flip": log.router_flip,
        "router_gate_estimate_ms": log.router_gate_estimate_ms,
        "latency_ms": log.latency_ms, "prompt_tokens": log.prompt_tokens,
        "completion_tokens": log.completion_tokens, "pin_state": log.pin_state,
        "model_status": log.model_status, "streamed": log.streamed,
        "cached_tokens": cached, "uncached_tokens": uncached,
        **derived,
    }


async def recent_requests(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
    limit: int = 50, errors_only: bool = False, server_ids: list[int] | None = None,
    error_class: str | None = None,
    key_id: int | None = None, user_filter: int | None = None, model: str | None = None,
    text_match: str | None = None,
) -> list[dict]:
    """Per-request detail: client IP, key name, user, model, server, queue wait, warm-gate load
    window, total time, tokens, and derived prefill/decode rates — joined so tombstoned names survive.

    The three timing fields (`queue_wait_ms`, `warm_gate_ms`, `latency_ms`, #211) are consecutive
    windows on one attempt, so they add up to the client's wall time rather than overlapping.

    `errors_only=True` (#125) restricts the listing to failed attempts (see `_failed`).
    `server_ids` restricts it further to those servers' dispatches.

    A row belonging to somebody other than the viewer — another account's request that landed on
    a server the viewer owns — keeps its timings and token counts (that is the owner's load) but
    loses its identities (#206): `key_name`/`username` become `OTHER_KEY`/`OTHER_USER` and
    `key_id` becomes None, so the row cannot be linked back to a stranger's key. `masked` says
    which rows are masked; `client_ip` stays, because diagnosing a server is what an owner needs
    it for.

    #471 adds the ownership ladder's three inputs (`key_priority`, `request_priority`,
    `caller_is_owner`) so SPEC-P1 and SPEC-F2 can be measured against a remote router. The two tiers
    are the router's own admission decision and ride a masked row; `caller_is_owner` is the relation
    the ladder reads, derived here from the row's account and the resolved server's owner, because
    #206 withholds a foreign server's owner from a grantee and grantees read this listing.

    #208: a keyless request is `masked` False and `anonymous` True, and carries its `auth_source`
    marker. It has no identity to withhold and nobody's account to name — masking it would tell a
    server owner "another user" ran on their engine when the true answer is that no credential was
    presented.

    #334 is the other row with no identity: an idle-time pre-warm is the router asking its own engine
    to load a model for nobody. It is `router_work` True, `masked` False, and carries
    `error_class` `prewarm_load`, which is what distinguishes it from an old row nobody attributed
    rather than leaving a server owner to read it as a stranger's request. Every aggregate view
    excludes those rows (`_window`'s `include_router_work`), so they appear here and nowhere else:
    counting the router's housekeeping as traffic would invent requests no client made.

    #352 adds the pin-displacement shadow's four columns (`flip_verdict`, `flip_pinned_server_id`,
    `flip_cost_ms`, `flip_outranking`, plus the pinned machine's `flip_pinned_server_name`). The verdict,
    its price and the outranking count are the router's own decision and stay on a masked row; the
    machine the pin pointed at is the caller's routing map, so a foreign row reads "another server" for
    it. The count stays under that same line on #471's reasoning, which `backlog_alt_count` drew first:
    how many waiters a machine has is a shape of the router's queue, whose waiters they are is an
    identity (#673).

    #344 adds the eviction shadow's five (`shadow_evict_verdict`, `shadow_evict_model`,
    `shadow_evict_cost_ms`, `shadow_evict_saved_ms`, `shadow_evict_waiters`): the model a load of
    this request's model would have pushed out on that machine, what its conversation pays rebuilding
    its prompt, and the waiting on that machine the swap would have removed. All five describe the
    machine the request landed on, which is what a server owner is allowed to see about their own
    engine (#206), so none of them is masked; they are NULL on the rows where no question was asked,
    which is most of the ledger. They are NULL on the rows where no question was asked: the switch
    off, not a single-model host, the wanted model already resident, nothing else resident, a machine
    this router has never queued on, or a refusal that is not about a swap.

    #381 adds the rotation lease's six (`shadow_lease_verdict`, `shadow_lease_owner`,
    `shadow_lease_hold_ms`, `shadow_lease_wait_ms`, `shadow_lease_waiters`, `shadow_lease_age_ms`): of
    the models this machine's traffic moves between, which one the grace half of the lease rule names as
    the machine holds now and keeps or releases, how long the caller wanting the other waits, how much
    waiting on that machine the answer spends — as accrued seconds and as callers — and how long the
    machine has been on its current owner. On a `rotation` row that last figure is the interval between
    the swap that let this request's model go and the swap being asked for now, which is the number a
    rotation ceiling has to be chosen from. Like #344's five, all six describe the machine rather than
    the caller's routing map and are never masked; unlike them they are also written on rows where no
    swap was worth anything, because the lease asks about the machine, not about the price.

    #315 adds the shared-backlog shadow's six (`backlog_verdict`, `backlog_alt_rank`,
    `backlog_alt_wait_ms`, `backlog_alt_model`, `backlog_alt_count`, and since #397
    `backlog_alt_startable`): what one fleet-wide queue would have handed this machine's freed slot,
    who it preferred over this request, how long that waiter had waited, the model it wanted, how many
    other waiters this machine could have served at that instant, and — the #397 addition — whether
    this machine could have *begun* that model rather than merely being permitted to queue it. They
    describe the router's own queue decision, like `error_class` and `admission_note`, so
    they survive masking; `backlog_alt_model` names a model rather than a machine, and model ids are
    already public on this listing. `idle_fill` rides the passed-over waiter's row, which on a refusal
    is the row whose wait ran out — the `server_id` there stays NULL (#133) and the verdict is what
    makes that silence readable. Null on every row where no question was asked (#66): the switch off,
    nothing waiting anywhere in the fleet at that instant, the request taking a slot without queueing,
    or a waiter that recorded no allowed-server rule.

    #475 adds SPEC-Q2's start-vs-wait shadow's four (`warm_wait_verdict`, `warm_wait_ms`,
    `warm_wait_cost_ms`, `warm_wait_drain_measured`): where the start-now order sent this request to a
    machine that could begin it while another already held the model and was mid-turn, what that other
    machine was projected to free up in, and what rebuilding this request's prompt here was expected to
    cost. They describe the router's own admission decision, so they survive masking like the six above.
    The spared machine's id is the one part of the shadow this listing does not publish: it names a
    machine the router deliberately did not use, and a second machine's identity is #206's to decide
    about, so the count of machines left warm is a ledger number. Null where no such trade was
    observed (#66): the switch off, nothing warm-but-busy in the candidate list, or a build before
    #475."""
    conds = _window([], since, user_id, until, include_router_work=True)
    if errors_only:
        # The listing is the one view that shows the router's own attempts (#334), and a pre-warm
        # whose load failed is a fault on a real engine: hiding it here would leave a 502 on an
        # operator's machine that no page admits happened.
        conds = _failed(conds, include_router_work=True)
    if server_ids is not None:
        conds.append(RequestLog.server_id.in_(server_ids))
    if error_class is not None:
        # #762: the dashboard's Unsupported routes tile links here with `error_class=unsupported`,
        # which is a shorthand for the two gap classes (#234). A concrete class name passes through.
        if error_class == "unsupported":
            conds.append(RequestLog.error_class.in_(list(GAP_ERROR_CLASSES)))
        else:
            conds.append(RequestLog.error_class == error_class)
    # #764: filter controls for the request log page.
    #
    # #206: these narrow what the viewer may *see*, not what the ledger holds. A server owner's window
    # deliberately includes other tenants' rows that landed on their engine — the counts are their load
    # — but the identity behind those rows is withheld (`_request_row` renders `another user` /
    # `another user's key` and nulls `key_id`). Filtering on the masked column would answer through the
    # back door exactly what the mask refuses: `?user_id=<a stranger's id>` returns that stranger's row
    # alone, so the row still reads "another user" while the *set* it appeared in has already said "yes,
    # that account used my engine" — and with `key_id` numeric it is an enumeration, walk ids and keep
    # the ones that return a row. `docs/security.md` §4 is the rule: another tenant's identity is not
    # shared with a server owner.
    #
    # So a non-admin filters on the identity they are allowed to name — their own — and on the masked
    # labels the rows actually print, which are constants and name nobody. An admin is unscoped and
    # filters on the columns.
    if key_id is not None:
        # "Only when they are the viewer's own" — and the guard has to *refuse*, not merely decline
        # to narrow. Dropping the condition would leave the stranger's row in the result, because the
        # scope predicate already let it in, so the page would answer with the unfiltered list — the
        # same leak wearing a different shape. A stranger's key is therefore refused the way an
        # impossible query is refused: it matches nothing.
        #
        # "Own" is a key the viewer holds, which is the same set the Key dropdown offers, so this is
        # a subquery and not a comparison against the viewer's user id — a key id and a user id are
        # different sequences and comparing them would refuse the viewer's own key whenever the two
        # numbers happened not to line up.
        #
        # The two conditions are ANDed, not chosen between. The first draft used the subquery *in place
        # of* the comparison for a non-admin, which asked only "is this one of my keys" and so accepted
        # every value: `?key_id=<my other key>` returned every row the viewer holds rather than that
        # key's rows. No leak — a stranger's id still could not surface a stranger's row — but the Key
        # dropdown did nothing for the one viewer who needs it most, and a single-key fixture cannot
        # tell a working filter from a broken one, which is why the test here holds two of their own.
        conds.append(RequestLog.key_id == key_id)
        if user_id is not None:
            conds.append(
                RequestLog.key_id.in_(
                    select(ClientKey.id).where(ClientKey.user_id == user_id)
                )
            )
    if user_filter is not None:
        if user_id is None or user_filter == user_id:
            conds.append(RequestLog.user_id == user_filter)
        else:
            conds.append(false())
    if model is not None:
        conds.append(RequestLog.model_requested == model)
    if text_match is not None:
        # #764: quick text-match. Case-insensitive substring over the columns the viewer may *name*:
        # model and server for anyone; key label and username only for their own rows.
        #
        # A non-admin also matches the two masked labels, because those are what the foreign rows
        # actually print and a "contains" box that cannot find them is a control that lies. The
        # labels are module constants — `another user`, `another user's key` — so matching one
        # narrows to the masked rows and names nobody.
        pattern = f"%{text_match}%"
        match = [RequestLog.model_requested.ilike(pattern), Server.name.ilike(pattern),
                 Server.display_name.ilike(pattern)]
        if user_id is None:
            match.append(ClientKey.name.ilike(pattern))
            match.append(User.username.ilike(pattern))
        else:
            # Both ANDed to the viewer's own id rather than merely ORed in, so a *stranger's* label
            # cannot match by way of the join: `q=<stranger's username>` reaches `User` through
            # `RequestLog.user_id`, and without the AND it would confirm the account ran here.
            match.append(and_(User.id == user_id, User.username.ilike(pattern)))
            match.append(and_(ClientKey.user_id == user_id, ClientKey.name.ilike(pattern)))
            # The masked labels. Each is a constant, so whether the typed text can reach it is
            # decided in Python; when it cannot, no condition is added at all rather than a
            # condition that matches nothing, so the OR stays exactly as wide as it should be.
            if _substring_of(OTHER_USER, text_match):
                match.append(_foreign_row_cond(user_id))
            if _substring_of(OTHER_KEY, text_match):
                match.append(_foreign_row_cond(user_id))
        conds.append(or_(*match))
    stmt = (
        select(RequestLog, ClientKey.name, User.username, Server.name, Server.owner_id,
               PinnedServer.name, Server.engine_type, Server.display_name, RelayServer.name,
               RelayServer.display_name)
        .outerjoin(ClientKey, RequestLog.key_id == ClientKey.id)
        .outerjoin(User, RequestLog.user_id == User.id)
        .outerjoin(Server, RequestLog.server_id == Server.id)
        .outerjoin(PinnedServer, RequestLog.flip_pinned_server_id == PinnedServer.id)
        .outerjoin(RelayServer, RequestLog.relay_server_id == RelayServer.id)
        .where(*conds)
        .order_by(RequestLog.id.desc())
        .limit(limit)
    )
    out: list[dict] = []
    for (log, key_name, username, server_name, server_owner_id, pinned_name, engine_type,
         server_display_name, relay_server_name, relay_server_display_name) in (
        await db.exec(stmt)
    ).all():
        out.append(_request_row(
            log, key_name=key_name, username=username, server_name=server_name,
            pinned_name=pinned_name, server_owner_id=server_owner_id, user_id=user_id,
            engine_type=engine_type, server_display_name=server_display_name,
            relay_server_name=relay_server_name,
            relay_server_display_name=relay_server_display_name,
        ))
    return out


async def request_detail(
    db: AsyncSession, *, log_id: int, user_id: int | None,
) -> dict[str, Any] | None:
    """One ledger row by id, in the shape #408's detail page renders — or None if the viewer cannot see it.

    The visibility rule is `_window`'s scope rule verbatim (#351): an admin sees any row, anyone else
    sees their own requests plus requests that ran on a server they own. Returning `None` rather than
    raising is what lets the route answer 404 for "no such row" and "not yours" with one shape, which is
    the right direction for a mistake: a row that exists but belongs to someone else must not advertise
    that it exists.

    Nothing here is scoped to a time window, unlike every other read in this module. That is deliberate
    and it is the one unbounded lookup the admin UI makes: a row is addressed by its primary key, the
    ledger's own append-only id, so the query is a single index seek rather than the range scan the
    windowed reads pay. A ledger row is also the unit the queue work reasons about — "why was *this*
    request refused" — and a detail page that required picking a window first would make someone find
    the row in a list before they could ask the question about it.

    Masking is identical to the listing's, because it is the same function (`_request_row`): another
    account's request that ran on the viewer's engine keeps its timings and token counts — that is the
    owner's load — and loses the account and key behind it (#206). The request's own content is not in
    the ledger at all, so there is nothing here to withhold beyond identities (§11).
    """
    conds = [RequestLog.id == log_id]
    if user_id is not None:
        conds.append(or_(
            RequestLog.user_id == user_id,
            RequestLog.server_id.in_(_owned_server_ids(user_id)),
        ))
    row = (
        await db.exec(
            select(RequestLog, ClientKey.name, User.username, Server.name, Server.owner_id,
                   PinnedServer.name, Server.engine_type, Server.display_name, RelayServer.name,
                   RelayServer.display_name)
            .outerjoin(ClientKey, RequestLog.key_id == ClientKey.id)
            .outerjoin(User, RequestLog.user_id == User.id)
            .outerjoin(Server, RequestLog.server_id == Server.id)
            .outerjoin(PinnedServer, RequestLog.flip_pinned_server_id == PinnedServer.id)
            .outerjoin(RelayServer, RequestLog.relay_server_id == RelayServer.id)
            .where(*conds)
        )
    ).first()
    if row is None:
        return None
    (log, key_name, username, server_name, server_owner_id, pinned_name, engine_type,
     server_display_name, relay_server_name, relay_server_display_name) = row
    return _request_row(
        log, key_name=key_name, username=username, server_name=server_name,
        pinned_name=pinned_name, server_owner_id=server_owner_id, user_id=user_id,
        engine_type=engine_type, server_display_name=server_display_name,
        relay_server_name=relay_server_name,
        relay_server_display_name=relay_server_display_name,
    )


# The leaderboard's four metrics, one spelling each. `total_tokens` and `tokens_out` are the two
# figures the feature was asked for; `requests` is the third, and it counts *attempts* the way every
# other view in this module counts them rather than served requests, because a leaderboard that
# ranked on successful completions would hide the accounts whose traffic was refused — which is the
# load picture an operator most wants to see.
LEADERBOARD_METRICS: tuple[str, ...] = ("total_tokens", "tokens_out", "requests")
# The default the page opens on and the one a `?metric=` it does not recognise falls back to.
DEFAULT_LEADERBOARD_METRIC = "total_tokens"

# The columns each metric orders by, as SQL expressions. `tokens_out` is the completion sum and
# nothing else: a reader asking "who generated the most text" is asking about output, and folding
# prompt tokens in would rank the accounts that send the largest prompts rather than the ones that
# produce the most.
#
# These are *aggregate* expressions, and an aggregate cannot be bound as a parameter — SQLite parses
# `ORDER BY ? desc` as an ordering on a constant and silently ignores it, which is how a first cut of
# this ranked every metric identically and the board looked like it had one ranking forever. So the
# choice is made here, in Python, by picking one of three fixed expressions: the metric name never
# reaches SQL as a value, only as the expression it selects.
#
# The `0` inside `coalesce` is `sa.literal` rather than a plain int so the expression reads the same
# way in the SQL text as it does in the source: a literal renders as `0`, an int would render as a
# bound `?`. Measured, the plain int orders identically on this stack — `literal` here is a choice
# about what the emitted SQL looks like in a slow query log, not a fix for a SQLite behaviour.
_LEADERBOARD_ORDER: dict[str, ColumnElement[Any]] = {
    "total_tokens": func.coalesce(func.sum(RequestLog.prompt_tokens), literal(0))
    + func.coalesce(func.sum(RequestLog.completion_tokens), literal(0)),
    "tokens_out": func.coalesce(func.sum(RequestLog.completion_tokens), literal(0)),
    "requests": func.count(),
}


# Which key of a board row carries each metric's figure. The board readers return `count`,
# `completion_tokens` and `total_tokens` because those are the `RequestLog` columns they aggregate;
# the metric names are what `?metric=` accepts. Two spellings of one fact is a cost, and it is
# smaller than the alternative — a third name invented here that neither end of the page uses.
LEADERBOARD_METRIC_KEYS: dict[str, str] = {
    "total_tokens": "total_tokens",
    "tokens_out": "completion_tokens",
    "requests": "count",
}

# How many entries the page draws as bars (#990). Twelve is the point where a bar per row is still
# one line each on a laptop without scrolling, because the graph is the shape of the board, not the
# board: the table underneath it keeps every row it was given.
LEADERS_CHART_LIMIT = 12


def leaders_chart(
    rows: list[dict], metric: str = DEFAULT_LEADERBOARD_METRIC,
    limit: int = LEADERS_CHART_LIMIT,
) -> tuple[list[dict], int]:
    """The board's leading entries as bars, each sized against the leader. Returns ``(bars, ranked)``.

    Used by the page to draw the ranking as length as well as order (#990). The bars are percentages
    of the **leader**, so a half-length bar is half the leader's figure and the graph keeps reading
    correctly when the board's units change from requests to tokens.

    Three rules this half owns, each because a page that guessed them got one wrong somewhere:

    * **Nothing is drawn when the leader is zero.** A row with a 0 in the ranked column is a real
      entry — a board of accounts that made requests but whose engines reported no usage — and a
      graph of twelve equal empty tracks answers no question, so the page draws the table alone.
      Returning no bars rather than zero-width ones is what lets the template ask one question.
    * **`ranked` is the count of rows in, not of bars out.** The caption has to say how much of the
      board the graph leaves out, and a caller that asks for `len(bars)` to learn that gets the
      number of bars twice.
    * **The order is the reader's, unchanged.** The board readers already sort by the metric's SQL
      expression, and re-sorting here by the rounded percentage would let two rows tie on a
      percentage and lose the tie-break the query applied.
    """
    key = LEADERBOARD_METRIC_KEYS.get(metric, LEADERBOARD_METRIC_KEYS[DEFAULT_LEADERBOARD_METRIC])
    total = len(rows)
    if not rows:
        return [], total
    # `max`, not `rows[0]`: the readers do sort by the metric, and a bar over 100 % is impossible
    # today — but the one thing a graph must never do is print a 3 000 % bar, and reading the scale
    # off the largest figure costs one pass instead of trusting the caller's ordering.
    top = max(int(row.get(key) or 0) for row in rows)
    if top <= 0:
        return [], total
    bars = [
        {
            "label": row["label"],
            "label_id": row.get("label_id"),
            "value": int(row.get(key) or 0),
            # Rounded to one decimal so a bar that is 1/3 of the leader does not read as 33.33% of
            # anything; the fill has a 2 px floor, so a nonzero figure never disappears entirely.
            "pct": round(int(row.get(key) or 0) / top * 100, 1),
        }
        for row in rows[:limit]
    ]
    return bars, total


def parse_leaderboard_metric(value: str | None) -> str:
    """Resolve a `?metric=` into one of `LEADERBOARD_METRICS`, falling back to the default.

    An unrecognised value is not an error and not a refusal: the leaderboard is a page, and a link
    with a stale metric in it should show the board rather than a 400. #229's rule is kept in the
    other direction — the page says which metric it fell back to rather than pretending the choice
    was the reader's.
    """
    if value and value in LEADERBOARD_METRICS:
        return value
    return DEFAULT_LEADERBOARD_METRIC


async def _leaderboard_hidden_user_ids(db: AsyncSession) -> set[int]:
    """The accounts that must not appear on the boards.

    One query, read fresh per call rather than cached: the set is small, the page is not hot, and a
    cache would mean an account can opt out and still see its name on the board until it expires.

    Two groups, and they are not the same fact. An **opt-out** is the account's own choice
    (``hide_from_leaderboard``, set on the profile page). A **tombstone** is ``deleted_at``, which
    ``cascade.deactivate_user`` stamps when an account is erased: it anonymises the username and
    clears the credentials but leaves the row in place so ``RequestLog.user_id`` stays attributed,
    and it does *not* touch ``hide_from_leaderboard``. So an erasure alone would leave the
    anonymised row ranked under its tombstone name — an erasure is the stronger act, and the row it
    leaves must not be on a board either.
    """
    rows = (
        await db.exec(
            select(User.id).where(
                or_(
                    User.hide_from_leaderboard.is_(True),
                    User.deleted_at.is_not(None),
                ),
                User.id.is_not(None),
            )
        )
    ).all()
    return {uid for uid in rows if uid is not None}


def _leaderboard_conds(
    conds: list, since: datetime, until: datetime | None, hidden: set[int],
    *, owner_column: Any = None, model: str | None = None,
) -> list:
    """`_window` plus the opt-out filter, for the boards.

    The leaderboard is an admin-wide read, so `user_id` is None here and the scope filter is not
    applied: a board that showed only the viewer's own corner would not be a board. What it does
    apply is the opt-out, and it applies it to **every** board through the owning account — an
    opted-out account's user row, its servers and its keys all leave together, which is the whole
    point of the flag. `owner_column` is the `user_id`/`owner_id` column whose value names the
    account behind the row being grouped; rows whose owner opted out are excluded in SQL, not
    filtered out in Python afterwards, so the `LIMIT` cuts the visible rows rather than the top of a
    list that then loses its head.

    Rows with no account at all (a keyless request, a NULL `user_id`) are kept: there is no account
    to opt out, and the anonymous row is the router's own picture of traffic it admitted without a
    credential (#208).

    `model` narrows every board to one model's traffic. It exists for the same reason the other
    grouped readers take a `user_id`: a caller that wants one model's picture should be able to ask
    for it, and a board that could only be read fleet-wide would make the model board the one place
    a narrow question has no answer.
    """
    conds = _window(conds, since, None, until)
    if hidden and owner_column is not None:
        conds.append(or_(owner_column.is_(None), owner_column.not_in(tuple(hidden))))
    if model is not None:
        conds.append(RequestLog.model_requested == model)
    return conds


def _leaderboard_row_dict(
    label: str, label_id: Any, cnt: int, ptok: Any, ctok: Any,
) -> dict:
    """The one row shape the four boards share, so a template reads the same keys off all of them."""
    return {
        "label": label,
        "label_id": label_id,
        "count": int(cnt),
        "prompt_tokens": int(ptok or 0),
        "completion_tokens": int(ctok or 0),
        "total_tokens": int((ptok or 0) + (ctok or 0)),
    }


async def leaderboard_users(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    metric: str = DEFAULT_LEADERBOARD_METRIC, limit: int = 20, model: str | None = None,
) -> list[dict]:
    """Accounts ranked by one metric, opted-out accounts excluded.

    Admin-wide by construction: this is the board, not the viewer's scoped view, so it does not go
    through `_window`'s `user_id` arm and does not mask. The one identity rule it keeps is the
    opt-out — and it keeps it here rather than in the template, because a row the page renders is a
    row a screen reader, a copy-paste and a screenshot all keep.

    Sitting outside #206's withholding is ruled behaviour, not an oversight: the maintainer decided on
    #645 (2026-12-10) that the boards stay fleet-wide and named, with this opt-out as the consent
    mechanism and visibility as the default. `docs/security.md` §4 carries the scope and its limits —
    every other rule #206 set is still enforced here and elsewhere. The accuracy half #645 left open is
    settled by #651 (ruled 2026-12-13): the page labels itself for the accounts it ranks instead of
    claiming the fleet, and it says nothing about the rows that are not here. A line or a count of
    opted-out accounts would itself be information about the accounts the opt-out exists to hide, so the
    exclusion is silent and this reader is where it happens — the page cannot undo it by rendering more.
    """
    hidden = await _leaderboard_hidden_user_ids(db)
    conds = _leaderboard_conds([], since, until, hidden, owner_column=RequestLog.user_id, model=model)
    rows = (
        await db.exec(
            select(
                RequestLog.user_id,
                User.username,
                func.count(),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
            )
            .outerjoin(User, RequestLog.user_id == User.id)
            .where(*conds)
            .group_by(RequestLog.user_id, User.username)
            .order_by(_LEADERBOARD_ORDER[metric].desc(), RequestLog.user_id)
            .limit(limit)
        )
    ).all()
    return [
        _leaderboard_row_dict(
            username if username else ANONYMOUS_LABEL, uid, cnt, ptok, ctok
        )
        for uid, username, cnt, ptok, ctok in rows
    ]


async def leaderboard_users_contributed(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    metric: str = DEFAULT_LEADERBOARD_METRIC, limit: int = 20, model: str | None = None,
) -> list[dict]:
    """Owners ranked by what their machines served, whoever held the key. #812's board.

    The maintainer's ruling of 2026-12-14 (option A) settled the scope: *contributed* is "tokens
    their servers served, whoever held the key" — including traffic other accounts routed to a
    machine under a shared or narrowed grant (#141). The board measures capacity contribution, not
    personal sharing favour: a machine that serves for everyone ranks on its own work, and an owner
    who sends nothing herself still ranks, because the question is what the account *gave* the
    router, not what it took. That is why this groups on `Server.owner_id` and not on the request's
    `user_id` — the users board above answers the other question.

    The opt-out reads through the owner, the account being ranked here, exactly as it does on the
    servers board: an opted-out account's machine leaves the board even for traffic it served for
    others, because the flag says the account is off the boards. What the flag does **not** do is
    reach back out and subtract an opted-out account's traffic from someone else's machine — the
    footer's promise is the account's user row, its servers and its keys hidden together, and a
    traffic subtracted from another account's total would be a second, unruled reading of it. (The
    model board filters rows for the opposite reason: there the group is a model, and its total is
    *made of* the requests, so leaving opted-out requests in would make "most used" false.)

    #133's rule is kept with the servers board: null-server rows are door refusals, not a machine's
    work, so they never enter this board — a refusal contributed no tokens to anyone's capacity.
    """
    hidden = await _leaderboard_hidden_user_ids(db)
    conds = _leaderboard_conds([], since, until, hidden, owner_column=Server.owner_id, model=model)
    conds.append(RequestLog.server_id.is_not(None))
    rows = (
        await db.exec(
            select(
                Server.owner_id,
                User.username,
                func.count(),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
            )
            .join(Server, RequestLog.server_id == Server.id)
            .outerjoin(User, Server.owner_id == User.id)
            .where(*conds)
            .group_by(Server.owner_id, User.username)
            .order_by(_LEADERBOARD_ORDER[metric].desc(), Server.owner_id)
            .limit(limit)
        )
    ).all()
    return [
        _leaderboard_row_dict(username if username else ANONYMOUS_LABEL, uid, cnt, ptok, ctok)
        for uid, username, cnt, ptok, ctok in rows
    ]


async def leaderboard_servers(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    metric: str = DEFAULT_LEADERBOARD_METRIC, limit: int = 20, model: str | None = None,
) -> list[dict]:
    """Servers ranked by one metric, with the servers of opted-out accounts excluded.

    The server board names machines, and a machine's name carries its owner's account with it — so
    the opt-out has to reach this board through `Server.owner_id`, not only through the request's
    `user_id`. A server that served traffic for *other* accounts is still out: the flag says the
    account is off the boards, and a board that ranked its machine under a different label would be
    answering a question nobody asked.

    #133's rule is kept: null-server rows are out-of-queue refusals, not a server's load, so they
    never enter a per-server board.
    """
    hidden = await _leaderboard_hidden_user_ids(db)
    conds = _leaderboard_conds([], since, until, hidden, owner_column=Server.owner_id, model=model)
    conds.append(RequestLog.server_id.is_not(None))
    rows = (
        await db.exec(
            select(
                Server.id,
                Server.name,
                func.count(),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
            )
            .join(Server, RequestLog.server_id == Server.id)
            .where(*conds)
            .group_by(Server.id, Server.name)
            .order_by(_LEADERBOARD_ORDER[metric].desc(), Server.id)
            .limit(limit)
        )
    ).all()
    return [
        _leaderboard_row_dict(name, sid, cnt, ptok, ctok)
        for sid, name, cnt, ptok, ctok in rows
    ]


async def leaderboard_keys(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    metric: str = DEFAULT_LEADERBOARD_METRIC, limit: int = 20, model: str | None = None,
) -> list[dict]:
    """Keys ranked by one metric, with the keys of opted-out accounts excluded.

    A key is only ever as private as its owner, so the opt-out is read through `ClientKey.user_id`
    and a key belonging to an opted-out account is out even when the traffic it carried ran on
    somebody else's server. A keyless row (#208) has no key and no owner, so it is not on this
    board at all rather than on it as an anonymous row: the board ranks credentials, and there is no
    credential here.
    """
    hidden = await _leaderboard_hidden_user_ids(db)
    conds = _leaderboard_conds([], since, until, hidden, owner_column=ClientKey.user_id, model=model)
    conds.append(RequestLog.key_id.is_not(None))
    rows = (
        await db.exec(
            select(
                ClientKey.id,
                ClientKey.name,
                func.count(),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
            )
            .join(ClientKey, RequestLog.key_id == ClientKey.id)
            .where(*conds)
            .group_by(ClientKey.id, ClientKey.name)
            .order_by(_LEADERBOARD_ORDER[metric].desc(), ClientKey.id)
            .limit(limit)
        )
    ).all()
    return [
        _leaderboard_row_dict(name, kid, cnt, ptok, ctok)
        for kid, name, cnt, ptok, ctok in rows
    ]


async def leaderboard_models(
    db: AsyncSession, *, since: datetime, until: datetime | None = None,
    metric: str = DEFAULT_LEADERBOARD_METRIC, limit: int = 20, model: str | None = None,
) -> list[dict]:
    """Models ranked by one metric, with the traffic of opted-out accounts excluded.

    The model board is the one board with no owner of its own — a model is shared fleet-wide — but
    the accounts that *drove* it have opted out, and their requests are part of the figure. So the
    opt-out is applied to the rows rather than the groups: an opted-out account's requests do not
    count toward the model's total, which is the only reading under which "this model is the most
    used" stays true after the flag is set.

    Grouped on `model_requested`, the name the client asked for, because that is the name on the
    board a reader recognises; `model_resolved` would name an engine model behind a virtual model
    and put a different thing on the page than the one the request asked for.
    """
    hidden = await _leaderboard_hidden_user_ids(db)
    conds = _leaderboard_conds([], since, until, hidden, owner_column=RequestLog.user_id, model=model)
    conds.append(RequestLog.model_requested.is_not(None))
    rows = (
        await db.exec(
            select(
                RequestLog.model_requested,
                func.count(),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0),
            )
            .where(*conds)
            .group_by(RequestLog.model_requested)
            .order_by(_LEADERBOARD_ORDER[metric].desc(), RequestLog.model_requested)
            .limit(limit)
        )
    ).all()
    return [
        _leaderboard_row_dict(model, None, cnt, ptok, ctok)
        for model, cnt, ptok, ctok in rows
    ]


async def daily_history(
    db: AsyncSession, *, days: int = 90, server_id: int | None = None, model: str | None = None,
    limit: int = 2000,
) -> list[dict]:
    """Days folded into `RequestDayStats` — the figures that survive the retention purge (#716).

    Read straight out of the summary table, with no `RequestLog` row involved: a day older than
    `request_log_retention_days` is exactly the period this exists for, and a query over the raw table
    would answer "no traffic" for it, which is the opposite of true.

    Averages are derived here rather than stored, and are `None` when the count behind them is 0. That
    is #66's rule applied to a roll-up: a day whose rows recorded no queue wait has no mean wait, and
    `0` would claim every request of that day was admitted immediately. The sums and their counts are
    returned alongside so a reader can see how thin an average is — a mean over three rows and a mean
    over thirty thousand are otherwise indistinguishable.

    `server_id` 0 is "no machine was named" — a refusal at the door, or a machine deleted after its
    rows — and `server_named` says so on the row so a caller does not have to know the sentinel.

    There is no per-account view, and that is the table's shape rather than a filter: summaries carry no
    account, so only an admin reads them (`admin/analytics.py`). A non-admin's own history is the raw
    window, and it is bounded by the same retention setting.
    """
    since = (utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")
    conds = [RequestDayStats.day >= since]
    if server_id is not None:
        conds.append(RequestDayStats.server_id == server_id)
    if model:
        conds.append(RequestDayStats.model == model)
    rows = (
        await db.exec(
            select(RequestDayStats)
            .where(*conds)
            .order_by(RequestDayStats.day.desc(), RequestDayStats.requests.desc())
            .limit(limit)
        )
    ).all()

    def _avg(total: int, count: int) -> float | None:
        return round(total / count, 1) if count else None

    return [
        {
            "day": r.day,
            "server_id": r.server_id,
            "server_named": r.server_id != NO_MACHINE_SERVER_ID,
            "model": r.model,
            "requests": r.requests,
            "succeeded": r.succeeded,
            "client_error": r.client_error,
            "server_error": r.server_error,
            "streamed": r.streamed,
            "prompt_tokens": r.prompt_tokens,
            "completion_tokens": r.completion_tokens,
            "cached_tokens": r.cached_tokens,
            "latency_ms": {"sum": r.latency_ms_sum, "count": r.latency_ms_count,
                           "avg": _avg(r.latency_ms_sum, r.latency_ms_count)},
            "ttft_ms": {"sum": r.ttft_ms_sum, "count": r.ttft_ms_count,
                        "avg": _avg(r.ttft_ms_sum, r.ttft_ms_count)},
            "queue_wait_ms": {"sum": r.queue_wait_ms_sum, "count": r.queue_wait_ms_count,
                              "avg": _avg(r.queue_wait_ms_sum, r.queue_wait_ms_count)},
            "residency_wait_ms": {"sum": r.residency_wait_ms_sum, "count": r.residency_wait_ms_count,
                                  "avg": _avg(r.residency_wait_ms_sum, r.residency_wait_ms_count)},
            "residency_saved_ms": r.residency_saved_ms_sum,
            "warm_gate_ms": {"sum": r.warm_gate_ms_sum, "count": r.warm_gate_ms_count,
                             "avg": _avg(r.warm_gate_ms_sum, r.warm_gate_ms_count)},
            "updated_at": r.updated_at,
        }
        for r in rows
    ]
