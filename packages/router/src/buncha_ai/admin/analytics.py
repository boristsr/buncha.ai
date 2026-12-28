"""Analytics REST API (§10.2): JSON mirrors of the dashboard/analytics page queries.

Scoping matches the SSR pages: admins see everything, while a non-admin sees their own requests
plus every request that landed on a server they own (``monitor.analytics._window``), so a server
owner gets the whole load picture for their engines. Where a view carries an account identity
(``/users``, ``/keys``, ``/requests``), a row belonging to somebody else inside that set is
masked rather than hidden (#206) — the figures stay, the account and key behind them do not.

A ``window`` query parameter selects the look-back: 1h/24h/7d/30d, or a raw number of hours
clamped to 1 hour .. 30 days. An unrecognised value is not an error — it falls back to 24 hours.

``from`` and ``to`` (#351) replace that look-back with one absolute period, in the same UTC bounds
the analytics page links its chart bars with — a caller can ask for exactly the bucket a bar showed.
A malformed or inverted pair is a **422**, not a fallback: these endpoints are driven by programs,
and answering a different question than the one asked is how a report built on the answer goes
wrong. With ``from`` alone the period runs to now. Reads that take neither are ``/live``, ``/queue``
and ``/dashboard``, which are snapshots of the present rather than a period, and ``/thrash``, whose
verdict is mined from conversation telemetry over its look-back.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_admin, require_user
from ..config import get_settings
from ..db import session_scope
from ..i18n import current_locale, locale_source
from ..models import User, utcnow
from ..monitor import analytics, cooldowns, thrash

router = APIRouter(prefix="/admin/api/v1/analytics", tags=["admin-analytics"])

def _since(window: str) -> datetime:
    """The instant a rolling `window` reaches back to, or a 422 naming the value that names none (#463).

    The grammar lives in `analytics.parse_window_hours` so this route, the model catalog and
    `python -m scripts.thrash_report` accept the same values. What used to happen here was a fallback:
    a window the table did not list — `2h`, `6h`, `25h`, `abc` — answered 24 h, and only `window_start`
    in the response said so. That is the failure mode #351 already forbids a few lines below for
    `from`/`to`, and it cost the #446 measurement a wrong conclusion in kind, not just in magnitude.
    """
    try:
        hours = analytics.parse_window_hours(window)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return utcnow() - timedelta(hours=hours)


_FROM_DOC = (
    "Absolute period start as a UTC instant (2026-11-05T13:00, or a bare date for that day at "
    "midnight). Replaces `window`; `to` or now closes it."
)
_TO_DOC = "Absolute period end, same shape; omitted means now."


def _range(window: str, frm: str | None, to: str | None) -> tuple[datetime, datetime | None]:
    """The period a read covers: an absolute `from`/`to` pair (#351), else the rolling `window`.

    Bounds go through `analytics.parse_period_bound`, so a stamp with no offset is UTC — the clock
    the ledger is written on — and an explicit offset is honoured. A pair that cannot be parsed, or
    that ends at or before its start, or spans more than the 30 days the window clamp allows, is a
    422 naming the offending value: the SSR pages fall back to their window and say so, but an
    agent driving this API has to be told its question was not answered.
    """
    if frm is None and to is None:
        return _since(window), None
    try:
        start = analytics.parse_period_bound(frm) if frm else None
        end = analytics.parse_period_bound(to) if to else None
    except ValueError as exc:
        named = frm if frm else to
        raise HTTPException(
            status_code=422, detail=f"invalid period bound '{named}': expected a UTC instant "
            "like 2026-11-05T13:00"
        ) from exc
    if start is None:
        raise HTTPException(status_code=422, detail="'to' needs a 'from' to bound the period")
    if end is not None and end <= start:
        raise HTTPException(
            status_code=422, detail="'to' must be after 'from': the period names no range"
        )
    if end is None:
        end = utcnow()
    if (end - start) > timedelta(hours=analytics.MAX_PERIOD_HOURS):
        raise HTTPException(
            status_code=422,
            detail=f"period spans more than {analytics.MAX_PERIOD_HOURS} hours",
        )
    return start, end


def _bucket_hours(since: datetime, until: datetime | None, requested: int) -> int:
    """Bar size for `/timeseries`: the caller's, else hourly unless the period runs past two days."""
    if requested:
        return requested
    if until is None or (until - since) <= timedelta(days=2):
        return 1
    return 24


def _scope(user: User) -> int | None:
    return None if admin_authority_holds(user) else user.id


@router.get("/summary")
async def get_summary(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    since, until = _range(window, frm, to)
    return await analytics.summary(db, since=since, until=until, user_id=_scope(user))


@router.get("/timeseries")
async def get_timeseries(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    bucket_hours: int = Query(
        default=0, ge=0, le=168,
        description="Bar size in hours; 0 means hourly, except a period over two days, which bars "
                    "in days so a week stays readable (#351).",
    ),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    since, until = _range(window, frm, to)
    return await analytics.usage_over_time(
        db, since=since, until=until, user_id=_scope(user),
        bucket_hours=_bucket_hours(since, until, bucket_hours),
    )


@router.get("/servers")
async def get_servers(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    since, until = _range(window, frm, to)
    return await analytics.usage_by_server(db, since=since, until=until, user_id=_scope(user))


@router.get("/models")
async def get_models(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    since, until = _range(window, frm, to)
    return await analytics.usage_by_model(db, since=since, until=until, user_id=_scope(user))


@router.get("/history")
async def get_history(
    days: int = Query(default=90, ge=1, le=3650,
                      description="How many days of rolled-up summaries to read, newest first."),
    server_id: int | None = Query(default=None, description="Limit to one machine. ``0`` is the "
                                                            "days where no machine was named."),
    model: str | None = Query(default=None, description="Limit to one model, as the roll-up groups "
                                                        "it: the model served, else the one asked."),
    limit: int = Query(default=2000, ge=1, le=5000),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Days folded into the summary table, which is what survives the retention purge (#716).

    One row per (day, machine, model) as the retention job aggregated it just before deleting the raw
    rows: request count, the three status buckets, streamed count, prompt/completion/cached tokens, and
    each of the four timing windows as a sum with the count of rows behind it plus the mean those two
    give. A mean is ``null`` when its count is 0 — a day that recorded no queue wait has no mean wait,
    and ``0`` would say every request of that day was admitted immediately (#66).

    Admin-only, and the reason is the table's shape rather than caution: a summary carries no account,
    so there is nothing to scope a non-admin's view by, and letting one read fleet totals would report
    other accounts' volumes. A non-admin's own history is the raw window (``/requests``,
    ``/summary``), bounded by ``request_log_retention_days`` like everything else.

    Days older than the retention window appear here and nowhere else; days inside it are also in the
    raw rows, and both readings agree because the roll-up is the same rows summed.
    """
    return await analytics.daily_history(db, days=days, server_id=server_id, model=model, limit=limit)


@router.get("/refusals")
async def get_refusals(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Out-of-queue refusals per requested name (#133): count per error class, how many of them
    arrived on a streaming request (#215), and when that name was last refused. These rows carry
    no server — the router refused before selecting one — so this is the queryable record of
    capacity loss, and a refused virtual model is keyed by the profile name, which is what
    "which profile is capacity-starved?" needs. Rows are ranked by count and cut at 12 groups.

    Each group also carries ``admission_note`` (#341), the ``server_id:reason`` pairs saying which
    hosts admission ruled out and under which rule, so a refusal stops being one anonymous count.
    The note is part of the group key: a name refused because one host was at its cap and the same
    name refused because nothing advertises it are two rows, and a storm whose admissions were all
    identical collapses into one row instead of thousands of near-identical ones. Null on a group
    whose rows recorded nothing — history before #341, or an admission that excluded no host.

    The #206 scope applies, but a refusal has no server to be owned, so the owned-server half of
    the scope can never match these rows: a non-admin sees only their own refusals.
    """
    since, until = _range(window, frm, to)
    return await analytics.refusals_by_model(db, since=since, until=until, user_id=_scope(user))


@router.get("/users")
async def get_users(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    limit: int = Query(default=20, ge=1, le=200),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Requests + tokens grouped by account, ranked by request count and cut at ``limit`` rows.

    Admins see every account. A non-admin sees their own requests plus the traffic that landed on
    servers they own, and #206 folds every account that is not the viewer into ONE masked row:
    ``username`` becomes "another user", ``user_id`` becomes null, ``masked`` is true, and
    ``account_count`` says how many accounts that bucket covers. The owner keeps the requests,
    errors, tokens and mean latency — who those accounts are is not theirs to read.

    Keyless traffic (#208) is its own row instead of that bucket: ``anonymous`` is true, ``user_id``
    is null and ``account_count`` is 0, because a request admitted with no credential belongs to no
    account — an owner still has to see it, since it ran on their engine.
    """
    since, until = _range(window, frm, to)
    return await analytics.usage_by_user(
        db, since=since, until=until, user_id=_scope(user), limit=limit
    )


@router.get("/keys")
async def get_keys(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    limit: int = Query(default=20, ge=1, le=200),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Requests + tokens grouped by API key, ranked by request count and cut at ``limit`` rows.

    Scoped like ``/users``: admins see every key, a non-admin sees their own keys plus the traffic
    other accounts put on servers they own, and #206 folds that foreign traffic into ONE masked row
    — ``key_name`` becomes "another user's key", ``key_id`` becomes null, ``masked`` is true, and
    ``key_count`` says how many keys it covers. A server owner keeps the load numbers; another
    tenant's key label is not theirs to read.

    Keyless traffic (#208) is its own row instead of that bucket: ``anonymous`` is true and
    ``key_count`` is 0, because no key was ever presented — the owner sees the load without being
    told a key exists that isn't theirs.
    """
    since, until = _range(window, frm, to)
    return await analytics.usage_by_key(
        db, since=since, until=until, user_id=_scope(user), limit=limit
    )


@router.get("/live")
async def get_live(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    return await analytics.server_status(db, user_id=user.id, is_admin=admin_authority_holds(user))


@router.get("/queue")
async def get_queue(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Who is waiting right now, grouped by the model they are waiting for (#314).

    A live snapshot of the admission queues, in the shape the scheduling model wants (#315): the
    question is "there is a backlog for model X", not "server N has a queue of k". Each row gives
    the waiting count, how long the longest waiter has been waiting, and the machines holding them.
    Ordered longest-wait first, because that is the model a scheduler should act on.

    Read-only, and nothing routes on it yet — #312's replication rule is the first consumer. The
    ledger holds the history of refusals (#133); this is the present, which is what a capacity
    decision needs. A server the viewer does not own contributes nothing at all: its load is
    withheld everywhere else in the fleet views (#206), so a count assembled from it would still be
    a statement about it. A model whose backlog is entirely on such machines is absent, not zero.
    """
    return await analytics.queue_backlog(db, user_id=user.id, is_admin=admin_authority_holds(user))


@router.get("/dashboard")
async def get_dashboard(
    request: Request,
    minutes: int = Query(default=60, ge=10, le=360),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """One poll payload for the live dashboard (#120): live per-server state, the in-flight and
    queued totals, the waiting population by model (#314), the live realtime sockets per key (#270),
    and the per-minute graph series for the last `minutes` minutes.

    The SSR page renders the same numbers on first paint; ``static/dashboard.js`` polls this
    endpoint every few seconds so the page updates without a manual refresh. Totals are summed
    over the servers this viewer can see — the same scope as the server table — so the tiles
    never describe traffic the page cannot account for. A server shared with the viewer reports
    no live state at all (#206), so it contributes nothing to the totals: the tiles count the
    servers the viewer owns, which is what they can act on. ``backlog`` follows the same rule:
    it is per model rather than per server (#314), because "a backlog for model X" is the
    question the scheduling model asks, and a machine whose load is withheld contributes no
    waiters to it. ``totals.yours`` (#763) is the one figure that is **not** server-scoped: it is
    the viewer's own requests holding a slot right now, on every machine including the ones they
    can see no load figures for — the complement of ``active``, which counts everyone's traffic on
    the servers they own.
    """
    # #537: this payload carries badge *words*, not only numbers, so the request has to resolve the
    # viewer's language the way a page render does. `i18n.current_locale` is otherwise set only inside
    # ``admin/web.py``'s ``render()`` and defaults to the source locale, which meant the poll handed
    # English to a page that had just painted its own language. The `lr_locale` cookie the language
    # control writes (#353's follow-up) travels on this same-origin fetch, so the payload and the page
    # agree about who is reading them.
    token = current_locale.set(locale_source(request, user, get_settings().ui_locale)[0])
    try:
        servers = await analytics.server_status(db, user_id=user.id, is_admin=admin_authority_holds(user))
        series = await analytics.minute_series(db, minutes=minutes, user_id=_scope(user))
        # #270: realtime sockets ride beside the scheduler's counters rather than inside them — an idle
        # session takes no slot, so the two totals below can read 0 while a key holds four open.
        realtime = await analytics.realtime_session_rows(db, user_id=user.id, is_admin=admin_authority_holds(user))
        backlog = await analytics.queue_backlog(db, user_id=user.id, is_admin=admin_authority_holds(user))
        return {
            "servers": servers,
            "totals": {
                # `is not None` rather than `or 0`: a withheld figure must not become a load number.
                "active": sum(s["active"] for s in servers if s["active"] is not None),
                "queued": sum(s["queued"] for s in servers if s["queued"] is not None),
                "realtime": sum(r["sessions"] for r in realtime),
                # #763: the viewer's own requests in flight, on machines they cannot see at all.
                "yours": analytics.your_in_flight(user.id),
            },
            "backlog": backlog["models"],
            "realtime": realtime,
            "series": [
                {
                    "minute": b["minute"].isoformat(),
                    "count": b["count"],
                    "errors": b["errors"],
                    # #234: route gaps travel beside the faults so the polled graph draws the same
                    # three slices the server-side SVG does.
                    "unsupported": b["unsupported"],
                    "avg_latency_ms": b["avg_latency_ms"],
                }
                for b in series
            ],
        }
    finally:
        # The context var is this request's, and a FastAPI task can outlive the call it was set in;
        # leaving a locale parked here would be the next request's wrong language.
        current_locale.reset(token)


# --------------------------------------------------------------------------- routing analytics (§11)
@router.get("/routing")
async def get_routing(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Fleet routing effectiveness for one window: request and error counts with the error rate,
    the route-gap count beside them (#234), token totals, pinning effectiveness (hits, renewals,
    creations, sticky, hit rate), warm-model effectiveness (ready, loading, unloaded, ready rate),
    and the latency and throughput averages (queue wait, time to first token, generation span, total
    latency, prefill/decode/output tok/s).

    Two denominators coexist on purpose. Counts, rates and token totals cover every attributed row,
    including out-of-queue refusals — a refusal is a failure of the router's own, not an engine
    fault, so it belongs in the error total (#125, #133). `errors` are faults and `unsupported` is
    the engine's "no such route" answer, and the error rate counts only the former: routing already
    excludes that answer from a server's health verdict, so an error column that counted it would
    contradict the verdict and read a chat-only host asked for speech as a failing host (#234). The
    pin and warm rates and every average are measured over *served* rows only (status below 400), so
    a failed pinned attempt cannot masquerade as a warm hit. The generation averages honour the text
    floor (#216): a reply under 8 completion tokens contributes nothing, so a fleet of probe-shaped
    replies reports no rate rather than a scheduling number dressed up as throughput.
    """
    since, until = _range(window, frm, to)
    return await analytics.routing_report(db, since=since, until=until, user_id=_scope(user))


@router.get("/routing/servers")
async def get_routing_servers(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    since, until = _range(window, frm, to)
    return await analytics.routing_by_server(
        db, since=since, until=until, user_id=_scope(user)
    )


@router.get("/routing/models")
async def get_routing_models(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    since, until = _range(window, frm, to)
    return await analytics.routing_by_model(
        db, since=since, until=until, user_id=_scope(user)
    )


@router.get("/speed")
async def get_speed(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    min_samples: int = Query(default=3, ge=1, le=100),
    min_text_tokens: int = Query(default=analytics.SPEED_MIN_TEXT_TOKENS, ge=1, le=1000),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Tokens/sec per model, per server, and per (server, model) — prefill + decode + output (#86).

    Each rate is the mean of the per-request rates, gated on at least `min_samples` served requests
    that produced one, so a lone sample never ranks a model. Every group reports its own confidence
    (`samples`, `prefill_samples`, `decode_samples`, `output_samples`, plus `prefill_measured`,
    `prefill_cached_reported` and `prefill_streamed_samples` for the prefill basis), and the payload
    reports the window's start (`window_start`) and both gates, so a caller can tell "too little
    traffic" apart from "traffic that generated nothing measurable". The three lists are ranked by
    sample count and cut at the top 50 groups.

    `min_text_tokens` (#216) is the completion-token floor a request must clear to count towards the
    decode or output rate at all: a probe reply of one token measures scheduling, not generation.
    Prefill is unaffected by that gate — it is measured on the prompt, which even a probe sends in
    full — but its numerator is the **uncached** prompt (#486): the tokens the engine had to compute,
    not the ones it read back from its own prefix cache. An engine that reports no cached count is
    measured on the whole prompt, which `prefill_cached_reported = 0` makes visible. Decode
    additionally needs a real generation window (latency beyond time to first token), which only a
    streamed request that reports usage provides; a non-streamed request leaves the decode rate
    unmeasured rather than reporting the whole request as generation time. Prefill has no such guard
    yet, and #436 is the open question about it: a non-streamed attempt has no first-token boundary, so
    its `prefill_ms` **is** its `latency_ms` and its rate is the prompt over a window that contains the
    reply. `prefill_streamed_samples` is how many samples in `prefill_samples` were timed to a first
    token; the difference is how much of the rate was measured on attempts that had no such boundary, and
    a rate where that difference is large is not comparable with one where it is zero.

    Per-model-on-server groups by the concrete model actually served (`model_resolved`), while
    `/routing/models` groups by the name the client asked for — a virtual model appears there and
    not here.
    """
    since, until = _range(window, frm, to)
    return await analytics.speed_report(
        db, since=since, until=until, user_id=_scope(user), min_samples=min_samples,
        min_text_tokens=min_text_tokens,
    )


@router.get("/thrash")
async def get_thrash(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Conversation-thrash economics (#165 Phase 2a): cold/warm turn cost per (server, model),
    interruption events with estimated re-prefill waste, the residency-floor calibration sweep,
    the cache-regime view per server, and a per-server enforce/do-not-enforce verdict.

    Each server's `thrash_regime` is a state, not a boolean (#210): `seen` is §3's collapse
    signature, `not-seen` means the evidence was read and the cache held, and `unmeasured` means
    neither evidence path had anything to say. `thrash_regime_evidence` names the path that decided
    it — `cached-ratio`, the engine's own reported cached counts per prompt-size band, or
    `prefix-growth`, derived from the router's conversation telemetry on doors where the engine
    reports no cache field (`prefix_growth` carries those numbers, with TTFT per kilochars as a
    supporting figure that never decides the verdict; `rebuilt_turns` counts a residency-sized return
    that had an interrupter whether or not its chain grew — the same set that figure is drawn from since
    #621 ruled the two must be one population, the day a 1,721× rebuild price was printed beside
    `rebuilt_turns: 0` — and `interrupted_same_size_turns` is the part of it a growth test cannot see).
    The cached ratio wins wherever it has rows to
    read, so a server reporting reuse is never overruled by the router's inference. Reporting an empty
    evidence set as `not-seen` would read as a healthy cache, so the states stay distinct here as in
    the CLI. `engine_type` on each entry is the fingerprinted family, printed as a label: the verdict
    remains per server.

    The top-level `verdict` is a sentence for the whole window and names which case it is: no
    conversation-identity rows at all, conversations that never contended (the negative proved),
    contention with no floor that pays for the hold, or thrash with waste and a recommended floor.
    It then says what shadow mode measured, because enforcement is only recommended where mined
    history and the shadow replay agree. Per server, `verdict` is `enforce-candidate` (at least a
    second of re-prefill avoided and at least `enforce_ratio` times the wait it added),
    `do-not-enforce` or `no-contention`, and `recommendation` is one of `enforce-ready`,
    `shadow-candidate-history-quiet`, `do-not-enforce`, `no-eligible-conversations` or
    `shadow-not-evaluated`. The payload also carries `window_start`, the `overview` row counts and
    the `enforce_ratio` these verdicts were priced at.

    **Every one of those verdicts is priced in milliseconds on both sides** — the wait a hold imposed,
    against the re-prefill *time* it was estimated to avoid — so what they answer is whether residency
    pays in a caller's patience, not whether it pays on the machine. #610 rules the decision is made in
    engine work (output tokens per box-minute, and tokens processed per token produced), and re-pricing
    these verdicts onto it is that ticket's open half; `scripts/queue_guard.py`'s SPEC-H3 check is where
    the same window can be read in both currencies today. Until the re-pricing lands, read
    `not-worth-enforcing` as *"does not pay in caller patience"*.

    The numbers are mined from the Phase-1 conversation-identity columns, so the instrument
    must be on (and chat traffic must have run) for the window to say anything; an empty
    window reports that explicitly rather than inventing a verdict. Scoped like the other views:
    a non-admin sees their own requests plus traffic on servers they own.
    """
    return await thrash.thrash_report(db, since=_since(window), user_id=_scope(user))


@router.get("/flips")
async def get_flips(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    limit: int = Query(default=20, ge=1, le=200),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Pin-displacement shadow (#352): what holding a client on its pinned server cost in a window.

    `verdicts` counts the five answers the shadow recorded, over the rows it evaluated only — a
    window with the switch off reports `evaluated: 0`, which means "not measured", not "nobody was
    displaced" (#66). `displaced` is the case the maintainer's rule endorses: better-ranked traffic
    queued on the pinned machine while another server the key may use could have started the request
    this instant. `cooldown` is that same situation inside the flip window, so `suppressed_rate` —
    cooldown over displaced-plus-cooldown — is the window's own utilisation and, where its population
    exists, the number to re-choose `pin_flip_cooldown_s` from. `suppressed_rate_population` is that
    denominator and `suppressed_rate_quotable` says whether it is big enough for the two readings to
    mean anything; a `None` rate means the window was never **asked**, not that it never limited
    anything. On a fleet where each model lives on one authorized machine that population is
    unreachable by construction, so the headline figure here is the split of `no_alt`: `no_alt_late`
    (nobody outranked this caller) against `no_alt_starved_nowhere_to_move` (waiters ahead of it on the
    pinned machine with no peer to move to), with `no_alt_starved_share` between them and
    `no_alt_uncounted` keeping the rows #673 predates out of both answers (#864).
    `load` says the cache was spent for capacity rather than
    priority, `no_alt` that there was nowhere to move to, and `chain` that a `previous_response_id`
    turn forbade the question (#355).

    The trade is priced on two sides: `cost_ms` and `avg_cost_ms` are what rebuilding those prompts
    would have spent, and `avg_wait_ms` and `avg_displaced_wait_ms` are the queue waits a flip would
    have removed, over the rows that actually waited. `buckets` breaks the same figures down per
    (key, model, pinned server) — the triple a flip would actually move, and the granularity the
    window is armed at — ranked by how often the shadow flagged it.

    Scoped like the other views: a non-admin sees their own requests plus traffic on servers they
    own, and on another account's rows the figures stay while the key becomes "another user's key"
    and the pinned machine becomes "another server" (#206) — a server owner keeps the cost of a
    stranger's displacement without being able to redraw that stranger's routing map.
    """
    since, until = _range(window, frm, to)
    return await analytics.flip_report(db, since=since, until=until,
                                       user_id=_scope(user), limit=limit)


@router.get("/evictions")
async def get_evictions(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    limit: int = Query(default=20, ge=1, le=200),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Residency-eviction shadow (#344): what pushing a resident model out to load another would cost.

    `verdicts` counts the eight answers `routing/residency.EVICT_VERDICTS` defines, over the rows the
    shadow weighed only; `evaluated: 0` means "not measured", not "no swap was ever worth it" (#66) —
    the switch being off, the host not being single-model, the wanted model already resident and
    nothing else resident all leave no row at all rather than a verdict.

    The trade is priced on the two verdicts that reached the weighing. `evict` is the queueing a swap
    removes beating the rebuild the pushed-out conversation pays; `costly` is the same two numbers
    failing to reach `enforce_ratio` (2.0). Each side reports `saved_ms`, `cost_ms`, `avg_cost_ms`,
    `waiters` and `max_waiters`, so the question the shadow exists to answer — is eviction ever worth
    it here — is answerable without reading the ledger by hand. `worth_it_rate` is the share of
    weighed swaps that cleared the floor, the number #344's acting commit picks its threshold from, and
    the ratio bands (`below_1x`, `from_1x`, `from_enforce_ratio`, `from_2x_enforce_ratio`) say how far
    past or short of that floor the weighed swaps came: `from_1x` is the population that pays for
    itself but not twice over, which is the difference between a fleet where eviction is never wanted
    and one where it is nearly wanted.

    Grouped per machine, because the eviction trade is per machine. Scoped like the other views, with
    one difference that follows from what is grouped: a machine the viewer owns is named, while a
    machine they do not becomes "another server" with its figures kept (#206) — a flip's pinned machine
    is the caller's routing map, whereas which model sits resident is the machine operator's fact.
    `unattributed_rows` counts the verdicts carried by out-of-queue refusals (#133), which belong to
    the totals and to no machine.
    """
    since, until = _range(window, frm, to)
    return await analytics.evict_report(db, since=since, until=until,
                                        user_id=_scope(user), limit=limit)


@router.get("/cooldowns")
async def get_cooldowns(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """What each cooldown window is worth in this period (#718), so a value can be chosen from evidence.

    Six settings hold something back for a while — `pin_flip_cooldown_s` (#352),
    `model_swap_cooldown_s` and its rate axis `model_swap_cooldown_window_s` with
    `model_swap_cooldown_max_swaps` (#333), `warm_cooldown_s` (#312), `warm_busy_cooldown_s` (#181),
    `notify_spike_cooldown_s` (#110) — and until now the honest answer to "what should this be" was
    the default. This reports what each one actually did over the period.

    `pin_flip` reports the split first and the rate second (#864). `no_alt_late` and
    `no_alt_starved_nowhere_to_move` are the two ways a pinned caller ends up with no peer to move to,
    split by #673's outranking count, and on a fleet where each model lives on one machine they are the
    only figures this section can produce. `suppressed_rate` — `held_back` over `displaced` plus
    `held_back` — stays for the fleets that have that population: near 0 meaning the window never
    limited anything, near 1 meaning these clients are displaced repeatedly. It is `None` where the
    population is zero, which means the window was never **asked** and is not the near-0 reading, and
    `suppressed_rate_quotable` says so when the population exists but is too thin for one verdict to be
    worth less than five points.
    `swap` counts the `model_swap_cooldown` refusals and, for each machine held back, the gap until
    **that machine served that model again** (`ask_back_p50_s`, `ask_back_p90_s`, `ask_back_max_s`):
    a gap ending just past the window means the window was the whole wait, while a gap far past it
    means something else was the limit and the window only added a floor. A gap *shorter* than the
    window (`ask_back_under_window`) means the hold released on its own test, or the model was
    resident after all. `live_holds_now` is how many models the guard is holding this instant.
    `warm` counts `model_load_failed` and `model_warming` refusals and the outcome of the first later
    attempt on the same machine and model (`retry_success_rate`): the window is earning its keep when
    those follow-ups are served and costing it when they fail again.

    **Which machine is blamed.** A cooldown refusal is an out-of-queue refusal (#133): its row carries
    no `server_id`, because nothing waited and nothing was tried. The machines are read out of
    `admission_note` (#341), whose `server_id:reason` pairs name the hosts this window kept out —
    `swap_cooldown`, or `load_failed` and `warming`. One refusal can hold out a whole candidate list,
    so per-machine counts are **exclusions**, not refusals, and they can sum above the refusal total;
    `machine_exclusions`, `refusals_attributed` and `refusals_unattributed` are all reported, and a
    note the 240-char bound cut short is counted in `notes_truncated` rather than read as complete.

    The rate axis is read from shape rather than volume: `peak_exclusions_in_window` is the most one
    machine was held back inside a single `model_swap_cooldown_window_s` anywhere in the period, which
    is the only figure comparable with `max_swaps`, and `within_rate_window_share` is the proportion of
    one machine's holds that came back within one window of the last. `machines_at_cap` counts the
    machines whose peak reached the cap — zero means the axis was inert however busy the period looks.

    `warm_busy` and `notify_spike` cover the two windows that leave no ledger row, from the counters
    in the process that does the holding: `warm_busy` reports the mid-swap verdicts this process has
    seen, the attempts the short window passed over, the extra probes it paid while a machine stayed
    wedged, and the gap until that machine served the model again; `notify_spike` reports the alerts
    the spike window let through and the surges it suppressed, and answers `running: false` when no
    detector has been consulted at all — which is a state, not a zero. Both carry `scope: process`
    and a `since` stamp, and `process_scope` names them again: a restart erases them, so a period
    that spans one reports that restart's share and never the hours before it (#66). `knobs` lists
    all six with their effective values, what each one's evidence is, and whether that evidence is
    the ledger or this process; `verdict` is one sentence naming which case this window is, including
    "nothing was held back", which is *not measured*.

    `machines` gives both windows' figures per machine, masked like `/evictions`: a machine the viewer
    owns is named, a machine they do not becomes "another server" with its figures kept (#206). A
    refusal that named no machine is not a machine and gets no row — it is counted in the totals.
    Nothing acts on any of it: this is the measurement half, and the values remain the operator's to
    set.
    """
    since, until = _range(window, frm, to)
    return await cooldowns.cooldown_report(db, since=since, until=until, user_id=_scope(user))


@router.get("/requests")
async def get_requests(
    window: str = Query(default="24h"),
    frm: str | None = Query(default=None, alias="from", description=_FROM_DOC),
    to: str | None = Query(default=None, description=_TO_DOC),
    limit: int = Query(default=50, ge=1, le=500),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Per-request detail, newest first and cut at ``limit`` rows: client IP, key and account, the
    name the client asked for and the model actually served, server, status and error class, queue
    wait, time to first token, total time, tokens (prompt, completion, cached, and uncached when
    the engine reported a cached count), pin and warm-model state, whether it streamed, and the
    derived per-request figures (prefill/decode ms and prefill/decode/output tok/s — null when the
    engine reported no usage). Key and server names are joined, so tombstoned ones survive and
    history stays readable after a delete. This route lists every attempt in the window; the
    failed-attempt filter the Requests page offers (``errors_only``, #125) is not exposed here.

    ``queue_wait_ms``, ``warm_gate_ms`` and ``latency_ms`` (#211) are three consecutive windows on the
    same attempt — waiting for a slot, the warm gate carrying a single-model engine through a load while
    holding that slot, and the engine's own time — so adding them gives what the client waited.
    ``warm_gate_ms`` is null when no gate ran on the attempt and 0 when the model was already resident.

    A row belonging to another account that landed on a server the viewer owns keeps its timings
    and token counts — that is the owner's load picture — and loses its identities (#206):
    ``key_name`` and ``username`` become the masked labels, ``key_id`` becomes null, and ``masked``
    marks the row. ``client_ip`` stays, because it is what an owner diagnoses an outage or an IP
    allow list against.

    ``key_priority`` and ``request_priority`` (#471) are the two rungs this request was put on — the
    key's tier, and the priority the client asked for inside it — and ``caller_is_owner`` says whether
    the account that made the request owns the machine it ran on. All three ride a masked row like
    ``error_class`` does: they are the router's own admission decisions, not identities behind the
    request, and they are what makes the ruled ownership ladder (SPEC-P1, #386) measurable against a
    remote router instead of only from the machine holding the database. The machine's owner is
    deliberately *not* on the row — neither id nor name — because #206 withholds a foreign server's
    owner from a grantee, and grantees read this listing; a relation answers the ladder's question
    without naming anybody. A tier is null where nothing was recorded (a keyless caller, or a row an
    older router wrote) rather than defaulting to ``low``, and ``caller_is_owner`` is null where no
    machine was resolved: a refusal has no machine to be owned by, which is the same silence
    ``server_id`` keeps (#133).

    A keyless row (#208) is the opposite case: there is no identity on it to withhold. ``anonymous``
    is true, ``masked`` is false, and ``auth_source`` carries the ledger's own marker — ``"key"`` or
    ``"anonymous"`` — while null means the row predates the column and says nothing about either.

    A third identity-less row is the router's own work (#334): an idle-time pre-warm asks an engine to
    load the fleet's most-used model while nothing is waiting, so no key and no account is behind it.
    ``router_work`` is true, ``error_class`` is ``"prewarm_load"``, and ``masked`` stays false —
    reporting that row as another user's request would name a stranger who never connected. It carries
    the same three timing windows as a served attempt, with ``queue_wait_ms`` 0 because a pre-warm
    never queues, and ``warm_gate_ms`` equal to ``latency_ms`` because the probe *is* the attempt
    (#211's overlap, deliberately mirrored here). This is the only view that shows those rows: every
    aggregate excludes them, so the router's housekeeping cannot be read as traffic no client made.

    A route-gap row also carries ``gap_reason`` (#234): why the router asked that server for a route it
    does not mount — ``never_tried``, ``route_answered`` (its last answer on that path was not a gap, so
    the route came and went), ``forgotten_version`` (a re-fingerprint reported a different engine family
    or version), ``forgotten_refresh`` (a forced re-probe re-derived the verdict and found the same
    engine — an operator's Refresh models, or a tunnel agent reconnecting), ``forgotten_reset``,
    ``expired`` (a 200-with-error gap's 15-minute memory ran out, #925), or ``known`` (the answer
    arrived while this attempt was already in flight). Null means the attempt is
    not a route gap, or the row was written before #234 recorded this. A candidate whose gap was already
    remembered is skipped before dispatch and produces no row at all (#233), so a gap row is nearly
    always a discovery and says which kind.

    A refusal row also carries ``admission_note`` (#341): which hosts admission ruled out on the way
    to that refusal, as bounded ``server_id:reason`` pairs, ordered by reason and then by server id so
    an identical admission writes an identical string. The reasons are the admission rules that took a
    host out of the candidate list — ``capability`` (with the flags it needed, #64), ``route`` (with
    #327's verdict source, #330), ``gap_memory`` (#233), ``load_failed`` (#312), ``swap_cooldown``
    (#333), ``availability`` (#99), ``protocol`` (#192), ``peer_unnamed`` (#1186's federation gate),
    ``not_advertised``, ``offline`` (#32/#33),
    ``owner_parked`` (#292), ``not_shared``, ``blacklisted`` (#691), ``queue_full`` (#314),
    ``warming`` (#103),
    ``queue_timeout``, ``server_offline`` and ``client_cancelled`` (#169). A list over the cap is cut
    with a visible ``(+N more)``. Null means nothing was excluded, the request was served, or the row
    predates #341 — it is never an empty string (#66). The note names servers by id and never by name,
    and it only ever rides a null-server row, so it cannot appear in a server-scoped listing another
    account owns.
    """
    since, until = _range(window, frm, to)
    return await analytics.recent_requests(
        db, since=since, until=until, user_id=_scope(user), limit=limit
    )
