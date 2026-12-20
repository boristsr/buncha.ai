"""What the router's cooldown windows are actually worth in a period (#718).

Six settings hold something back for a while: the pin-flip window (#352), the model-swap ping-pong
window and its rate axis (#333), the load-failure window (#312), the mid-swap re-check window (#181),
and the notification spike window (#110). Each is a number an operator picks, and until now the only
honest answer to "what should it be" was the default. This module reads the ledger and says what each
window cost and what it bought over a period, in the same shape as `flip_report` and `evict_report`:
measured figures, a rate that is the window's own utilisation, and — where the evidence exists — the
interval a value would have to beat.

**Which machine a refusal belongs to.** A cooldown refusal is an out-of-queue refusal (#133): nothing
was waited on and nothing was tried, so its row carries no `server_id`. That is why the blame is read
from `admission_note` (#341), whose `server_id:reason` pairs name exactly the hosts this window kept
out — `swap_cooldown` for #333, `load_failed` and `warming` for #312. A row that does carry a
`server_id` (an in-queue refusal, or a shadow row) is attributed to it instead. A note that the 240-char
bound cut short is counted separately: a truncated note names the first few hosts only, and a report
that read it as the whole list would blame machines it happened to see (#66).

Two of the six leave no ledger row at all, and their evidence is therefore this process's counters
rather than a query (#718 commit 3): `warm_busy_cooldown_s` is counted by `routing/warmth`'s mid-swap
instrument and `notify_spike_cooldown_s` by the spike detector's own tally. Both are reported with
`scope: process` and a `since` stamp, and named in `process_scope`, because a restart erases them: a
period that spans one sees that restart's share, never the hours before it. `notify_spike` answers
`running: false` when no detector has been consulted, which is a state and not a zero (#66: an
unmeasured thing reads as unmeasured).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import case
from sqlmodel import func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import get_settings
from ..models import RequestLog, Server, utcnow
from ..notify.detector import spike_cooldown_stats
from ..proxy.admission import LOAD_FAILED, SWAP_COOLDOWN, WARMING, parse_note
from ..routing.displacement import VERDICT_NO_ALT
from ..routing.metrics import metrics_registry
from ..routing.warmth import busy_swap_stats, swap_counters
from .analytics import (
    OTHER_SERVER,
    SUPPRESSED_RATE_MIN_POPULATION,
    _owned_server_ids,
    _window,
)

# The ledger classes each window leaves behind. Named here, not inline, because a class list is the
# only place a reader can check that a window's evidence is what this report claims it is.
SWAP_CLASSES = ("model_swap_cooldown",)
LOAD_CLASSES = ("model_load_failed", "model_warming")
FLIP_COOLDOWN = "cooldown"
# The `admission_note` reason codes that mean *this* window did the excluding. A refusal whose note
# blames other rules (`offline`, `not_shared`, `blacklisted`) says nothing about a cooldown and must
# not count.
SWAP_REASONS = (SWAP_COOLDOWN,)
LOAD_REASONS = (LOAD_FAILED, WARMING)
# The two knobs whose evidence is this process's counters rather than the ledger (#718 commit 3):
# neither leaves a row of its own, so what is measured here resets when the router restarts.
_PROCESS_SCOPED = ("warm_busy_cooldown_s", "notify_spike_cooldown_s")


def _busy_section(settings: Any, stats: dict[str, Any]) -> dict[str, Any]:
    """#181's mid-swap window, read from this process's instrument (`warmth.busy_swap_stats`).

    The tuning question is the wedge's length against the window's length: `gap_p50_s` is how long
    a machine that said "mid-swap" took to answer that model again, and `reprobes` is how many
    probes a window shorter than that paid for. `skips` is the other side — attempts the window kept
    the engine from taking. All three are counts since this process started, not since `window_start`.
    """
    gaps = stats["gaps_s"]
    pokes = stats["pokes"]
    return {
        "scope": "process",
        "value_s": settings.warm_busy_cooldown_s,
        "since": stats["since"],
        "verdicts": stats["verdicts"],
        "skips": stats["skips"],
        "reprobes": stats["reprobes"],
        # Verdicts whose pair has not answered yet — including ones whose machine was invalidated,
        # which drops the wait rather than measuring it. `verdicts` can therefore exceed the samples.
        "open_waits": stats["open_episodes"],
        "live_pairs_now": stats["live_now"],
        "gap_measured": len(gaps),
        "gap_p50_s": _pct(gaps, 0.5),
        "gap_p90_s": _pct(gaps, 0.9),
        "gap_max_s": round(max(gaps), 1) if gaps else None,
        "pokes_p50": _pct([float(p) for p in pokes], 0.5),
        "pokes_max": max(pokes) if pokes else None,
    }


def _spike_section(settings: Any, stats: dict[str, Any] | None) -> dict[str, Any]:
    """#110's spike window, read from the bus loop's detector — or reported as not running.

    `running: False` is a state, not a zero: no detector means the window was never consulted, and
    printing `alerts_suppressed: 0` for it would read as evidence that the throttle prevents nothing.
    """
    if stats is None:
        return {
            "scope": "process", "value_s": settings.notify_spike_cooldown_s,
            "running": False, "since": None, "ticks": None,
            "alerts_fired": None, "alerts_suppressed": None, "hold_remaining_s": None,
        }
    return {"scope": "process", "value_s": settings.notify_spike_cooldown_s, "running": True, **stats}


KNOBS: tuple[dict[str, str], ...] = (
    {
        "id": "pin_flip_cooldown_s",
        "label": "Pin-flip window (#352)",
        "evidence": "the displacement shadow's own `cooldown` verdicts",
        "note": (
            "A pinned caller that was outranked inside the window is recorded as `cooldown` rather "
            "than moved, so where that population exists the window's utilisation is "
            "`suppressed_rate` — cooldown over displaced-plus-cooldown — and `suppressed_rate_quotable` "
            "says whether there are enough rows for that rate to carry its two readings. On a fleet where "
            "each model lives on one authorized machine it is `None` forever, which means the window was "
            "never **asked**, not that it limited nothing (#864). Read the split instead there: of the "
            "`no_alt` rows, `no_alt_starved_nowhere_to_move` are callers with waiters ahead of them on "
            "the pinned machine and nowhere else the model could run, and `no_alt_late` are callers "
            "nobody outranked. A fleet that produces only the second figure has no churn for this "
            "window to bound; a fleet producing the first is where its length matters. It is the only "
            "knob of the six whose evidence names the decision and nothing else: the flip never happens, "
            "so there is no later cost to read. Since #643 the window also holds the pin itself, and "
            "that half is not in this row — a held write is a served request with no ledger event of "
            "its own, so it is counted on `GET /admin/api/v1/pins` as `writes_held`. Read the two "
            "together to tell a window that reports from one that acts."
        ),
    },
    {
        "id": "model_swap_cooldown_s",
        "label": "Model-swap ping-pong window (#333)",
        "evidence": "503 `model_swap_cooldown` rows, per machine from `admission_note`, and what "
                    "each machine served next",
        "note": (
            "The window refuses a machine that is being asked back for the model its last swap "
            "dropped. What chooses its length is the ask-back: the gap from a refusal to the moment "
            "that same machine served that same model. A gap that ends just past the window says the "
            "window was the whole wait; a gap far past it says something else was the limit and the "
            "window is only adding a floor. A gap shorter than the window means the hold released "
            "early on its own test, or the model was resident after all."
        ),
    },
    {
        "id": "model_swap_cooldown_window_s",
        "label": "Model-swap rate window (#333's rate axis)",
        "evidence": "per-machine exclusions, and how many fit inside one window",
        "note": (
            "The rate axis refuses once a machine has made `max_swaps` router-caused swaps inside "
            "this window. `peak_exclusions_in_window` is the most a single machine was held back "
            "within one window anywhere in the period: at or above `max_swaps` the cap was reachable, "
            "well below it the ping-pong hold is doing the work and this axis is inert. "
            "`within_rate_window_share` says how much of the exclusion traffic is back-to-back rather "
            "than isolated."
        ),
    },
    {
        "id": "warm_cooldown_s",
        "label": "Load-failure window (#312)",
        "evidence": "503 `model_load_failed` and `model_warming` rows, per machine from "
                    "`admission_note`, and the next attempt on that machine and model",
        "note": (
            "The window skips a machine whose load attempt just failed, so a queue of waiters does "
            "not each pay for a doomed load. It is right when the retry that comes back after it "
            "succeeds and too long when that retry fails again — the outcome of the first attempt "
            "after the window is the only evidence that distinguishes the two."
        ),
    },
    {
        "id": "warm_busy_cooldown_s",
        "label": "Mid-swap re-check window (#181)",
        "evidence": "this process's counters: mid-swap verdicts, the admissions they passed over, "
                    "and the gap until that pair answered again",
        "note": (
            "A warm-up probe refused within `warm_instant_failure_ms` is treated as the engine being "
            "mid-swap rather than broken, and is re-probed after this shorter window. Nothing "
            "distinguishes that case in a ledger row, so it is counted in the process instead: "
            "`gap_p50_s` is how long a machine that said mid-swap took to serve that model again, "
            "`reprobes` is how many probes a window shorter than that paid for, and `skips` is the "
            "attempts it saved. All three reset at a restart, so they are this process's share and "
            "not the period's."
        ),
    },
    {
        "id": "notify_spike_cooldown_s",
        "label": "Notification spike window (#110)",
        "evidence": "this process's counters: alerts fired, and the surges the window suppressed",
        "note": (
            "Traffic-spike notifications are suppressed for this long after one is emitted. A "
            "suppressed alert is a notification that was not sent, so there is no row to query and "
            "the detector counts it in the process instead: `alerts_suppressed` is what the window "
            "prevented and `alerts_fired` what it let through. `running: false` means no detector "
            "was consulted at all, which is not the same as suppressing nothing."
        ),
    },
)


def _pct(values: list[float], fraction: float) -> float | None:
    """A percentile by rank, the same simple read `queue_guard` uses.

    None on an empty list: a window with no evidence is not a window whose percentile is zero.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
    return round(ordered[rank], 1)


def _blamed_machines(row: Any, reasons: tuple[str, ...]) -> tuple[list[int], bool]:
    """Which machines this refusal holds against this window, and whether its note was cut short.

    The note is the primary source because a cooldown refusal has no machine of its own (#133): the
    exclusions admission recorded are the only statement of who was kept out. A row that carries a
    `server_id` and no matching note pair is an in-queue refusal, and the machine it waited on is the
    answer. Returns `dropped` so a caller can count truncated notes rather than treating a cut list
    as a complete one.
    """
    pairs, dropped = parse_note(row.admission_note)
    named = sorted({sid for sid, code in pairs if code in reasons})
    if named:
        return named, dropped > 0
    if row.server_id is not None:
        return [row.server_id], dropped > 0
    return [], dropped > 0


def _peak_within(ts: list[datetime], window_s: float) -> int:
    """Most events inside any one sliding window — the read that says whether a cap was reachable.

    A count over the whole period says a machine was busy; the rate axis only ever counts within its
    own window, so the maximum over sliding windows is the figure comparable with `max_swaps`.
    """
    if not ts:
        return 0
    ordered = sorted(ts)
    best = 1
    start = 0
    for end in range(len(ordered)):
        while (ordered[end] - ordered[start]).total_seconds() > window_s:
            start += 1
        best = max(best, end - start + 1)
    return best


def _back_to_back(ts: list[datetime], window_s: float) -> tuple[int, int]:
    """Successive pairs, and how many of them fall inside one window.

    Two numbers rather than a ratio, so a caller can tell "2 of 2" from "2 of 200": a machine that was
    held back twice an hour apart is not the same case as one held back twenty times in a minute. A
    machine with one exclusion has no pair at all — `0, 0`, not `0, -1`, which would subtract from the
    fleet's pair count every time a quiet machine is in the window.
    """
    ordered = sorted(ts)
    if len(ordered) < 2:
        return 0, 0
    total = len(ordered) - 1
    inside = sum(
        1 for i in range(1, len(ordered))
        if (ordered[i] - ordered[i - 1]).total_seconds() <= window_s
    )
    return inside, total


async def cooldown_report(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
) -> dict[str, Any]:
    """What each cooldown window cost and bought in one period, per machine where it applies.

    Scoped and masked like every other analytics read (#133's scope, #206's identities): an admin
    sees every machine named, a non-admin sees the machines they own and one masked bucket that
    keeps the figures. The refusals themselves are the viewer's scope either way — a refusal is
    about a caller — so what masking protects is the *machine* a stranger was refused on, not the
    fact that they were refused.

    One refusal can blame several machines, because one admission can hold out a whole candidate list.
    Per-machine counts are therefore **exclusions**, not refusals, and they can sum above the refusal
    total; both figures are reported so a reader is not left to guess which one they are looking at.
    """
    settings = get_settings()
    conds = _window([], since, user_id, until)
    out: dict[str, Any] = {
        "window_start": since.isoformat(),
        "window_end": until.isoformat() if until is not None else None,
        "knobs": [],
    }

    # --- pin-flip window: the displacement shadow's verdicts (#352)
    flip_counts = dict((await db.exec(
        select(RequestLog.flip_verdict, func.count()).where(
            *conds, RequestLog.flip_verdict.is_not(None)
        ).group_by(RequestLog.flip_verdict)
    )).all())
    displaced = int(flip_counts.get("displaced", 0))
    held_back = int(flip_counts.get(FLIP_COOLDOWN, 0))
    evaluated = sum(int(v or 0) for v in flip_counts.values())
    # #864: the split that makes this section readable at all on a one-machine-per-model fleet. Such a
    # fleet writes `no_alt` for every pinned request it cannot start now and never writes `displaced` or
    # `cooldown`, so `suppressed_rate` below is `None` there by construction — and #673's outranking
    # count splits `no_alt` into the two cases that do differ: nobody outranked it (merely late), or
    # waiters were ahead of it on the pinned machine with nowhere else the model could run. A `NULL`
    # count means the count was never taken and is kept apart from both answers (#66).
    starved, late, uncounted = (await db.exec(
        select(
            func.sum(case((RequestLog.flip_outranking > 0, 1), else_=0)),
            func.sum(case((RequestLog.flip_outranking == 0, 1), else_=0)),
            func.sum(case((RequestLog.flip_outranking.is_(None), 1), else_=0)),
        ).where(*conds, RequestLog.flip_verdict == VERDICT_NO_ALT)
    )).one()
    starved, late, uncounted = int(starved or 0), int(late or 0), int(uncounted or 0)
    no_alt_rows = int(flip_counts.get(VERDICT_NO_ALT, 0))
    population = displaced + held_back
    out["pin_flip"] = {
        "value_s": settings.pin_flip_cooldown_s,
        "shadow_evaluated": evaluated,
        # The headline figure (#864): the two-way split of `no_alt`, which exists on every fleet shape.
        "no_alt": no_alt_rows,
        "no_alt_late": late,
        "no_alt_starved_nowhere_to_move": starved,
        "no_alt_starved_share": (round(starved / (late + starved), 3)
                                 if late + starved else None),
        "no_alt_uncounted": uncounted,
        "displaced": displaced,
        "held_back": held_back,
        "suppressed_rate": round(held_back / population, 3) if population else None,
        # A `None` rate means the window was never asked, not that it never limited anything, and a thin
        # population means the rate is one verdict's opinion. Both said outright (#864).
        "suppressed_rate_population": population,
        "suppressed_rate_quotable": (bool(population)
                                     and population >= SUPPRESSED_RATE_MIN_POPULATION),
    }

    # --- the swap and load-failure windows: rows first, then who each row blames
    swap_rows = (await db.exec(
        select(RequestLog.id, RequestLog.ts, RequestLog.server_id, RequestLog.model_resolved,
               RequestLog.admission_note)
        .where(*conds, RequestLog.error_class.in_(SWAP_CLASSES))
        .order_by(RequestLog.ts)
    )).all()
    warm_rows = (await db.exec(
        select(RequestLog.id, RequestLog.ts, RequestLog.server_id, RequestLog.model_resolved,
               RequestLog.admission_note)
        .where(*conds, RequestLog.error_class.in_(LOAD_CLASSES))
        .order_by(RequestLog.ts)
    )).all()

    # One entry per machine, holding both windows' evidence for it. `machines` below prints these,
    # masked by the machine's owner the way `evict_report` masks (#206).
    per_machine: dict[int, dict[str, Any]] = {}

    def machine(server_id: int) -> dict[str, Any]:
        return per_machine.setdefault(server_id, {
            "swap_ts": [], "ask_back_s": [], "warm_ts": [], "retry_served": 0, "retry_failed": 0,
            "retry_measured": 0,
        })

    # The ask-back needs, per (machine, model), the rows that *served* that model on that machine.
    # Loaded per pair rather than as one join: a quiet window asks nothing, and a busy one asks only
    # about the models its refusals actually named. Unbounded on purpose — the answer to "when did it
    # serve it again" can fall outside the report period, and cutting it off would report an ask-back
    # that never happened as no ask-back at all.
    served_cache: dict[tuple[int, str], list[datetime]] = {}

    async def served(server_id: int, model: str) -> list[datetime]:
        cached = served_cache.get((server_id, model))
        if cached is None:
            cached = list((await db.exec(
                select(RequestLog.ts).where(
                    RequestLog.server_id == server_id, RequestLog.model_resolved == model,
                    RequestLog.status == 200,
                ).order_by(RequestLog.ts)
            )).all())
            served_cache[(server_id, model)] = cached
        return cached

    async def next_attempt(server_id: int, model: str, after: datetime) -> int | None:
        """The status of the first later attempt on this machine and model — #312's follow-up."""
        return (await db.exec(
            select(RequestLog.status).where(
                RequestLog.server_id == server_id, RequestLog.model_resolved == model,
                RequestLog.ts > after,
            ).order_by(RequestLog.ts).limit(1)
        )).first()

    ask_back: list[float] = []
    swap_unattributed = 0
    swap_truncated = 0
    swap_exclusions = 0
    for row in swap_rows:
        named, truncated = _blamed_machines(row, SWAP_REASONS)
        swap_truncated += 1 if truncated else 0
        if not named:
            swap_unattributed += 1
            continue
        swap_exclusions += len(named)
        for server_id in named:
            entry = machine(server_id)
            entry["swap_ts"].append(row.ts)
            if row.model_resolved is None:
                continue
            later = [ts for ts in await served(server_id, row.model_resolved) if ts > row.ts]
            if later:
                gap_s = (later[0] - row.ts).total_seconds()
                entry["ask_back_s"].append(round(gap_s, 1))
                ask_back.append(gap_s)

    warm_unattributed = 0
    warm_truncated = 0
    warm_exclusions = 0
    for row in warm_rows:
        named, truncated = _blamed_machines(row, LOAD_REASONS)
        warm_truncated += 1 if truncated else 0
        if not named:
            warm_unattributed += 1
            continue
        warm_exclusions += len(named)
        for server_id in named:
            entry = machine(server_id)
            entry["warm_ts"].append(row.ts)
            if row.model_resolved is None:
                continue
            status = await next_attempt(server_id, row.model_resolved, row.ts)
            if status is not None:
                entry["retry_measured"] += 1
                if status == 200:
                    entry["retry_served"] += 1
                else:
                    entry["retry_failed"] += 1

    retry_measured = sum(e["retry_measured"] for e in per_machine.values())
    retry_served = sum(e["retry_served"] for e in per_machine.values())

    # The rate axis is read from the *shape* of one machine's exclusions, not their count: how many
    # fitted inside a single window (is the cap reachable at all), and how much of the traffic is
    # back-to-back (does the window bite continuously, or only around a burst).
    rate_window = settings.model_swap_cooldown_window_s
    peaks = [_peak_within(e["swap_ts"], rate_window) for e in per_machine.values()]
    inside_total = 0
    pairs_total = 0
    for entry in per_machine.values():
        inside, total = _back_to_back(entry["swap_ts"], rate_window)
        inside_total += inside
        pairs_total += total

    # An open-ended period is measured from its first refusal to now, because "per hour" over a
    # period with no end is the same question asked of a period nobody named.
    first_ts = min(
        (e["swap_ts"][0] for e in per_machine.values() if e["swap_ts"]), default=None)
    span_s = (until - since).total_seconds() if until is not None else (
        max(1.0, (utcnow() - first_ts).total_seconds()) if first_ts is not None else 1.0)
    out["swap"] = {
        "ping_pong_value_s": settings.model_swap_cooldown_s,
        "rate_window_s": rate_window,
        "max_swaps": settings.model_swap_cooldown_max_swaps,
        "refusals": len(swap_rows),
        # A refusal can hold out several machines; these are the machine-level counts (#341's note).
        "machine_exclusions": swap_exclusions,
        "refusals_attributed": len(swap_rows) - swap_unattributed,
        "refusals_unattributed": swap_unattributed,
        "notes_truncated": swap_truncated,
        "ask_back_measured": len(ask_back),
        "ask_back_p50_s": _pct(ask_back, 0.5),
        "ask_back_p90_s": _pct(ask_back, 0.9),
        "ask_back_max_s": round(max(ask_back), 1) if ask_back else None,
        # Gaps shorter than the hold: the guard released on its own test, or the model was resident
        # after all. Non-zero means the window is not always the binding wait.
        "ask_back_under_window": sum(1 for g in ask_back if g < settings.model_swap_cooldown_s),
        "refusals_per_hour": round(len(swap_rows) * 3600 / span_s, 1) if swap_rows else 0.0,
        "peak_exclusions_in_window": max(peaks, default=0),
        "machines_at_cap": sum(
            1 for peak in peaks if peak >= settings.model_swap_cooldown_max_swaps),
        "successive_pairs": pairs_total,
        "successive_within_window": inside_total,
        "within_rate_window_share": round(inside_total / pairs_total, 3) if pairs_total else None,
        # How many models the guard is holding this instant. In-process on purpose: the rows carry
        # the history, and "is anything held right now" is a question a query cannot answer.
        # `swap_counters` is cheap and returns zeroes for a machine it has never seen.
        "live_holds_now": sum(
            swap_counters(rt.server_id)["swap_holds"] for rt in metrics_registry.all()
        ),
    }

    out["warm"] = {
        "value_s": settings.warm_cooldown_s,
        "refusals": len(warm_rows),
        "machine_exclusions": warm_exclusions,
        "refusals_attributed": len(warm_rows) - warm_unattributed,
        "refusals_unattributed": warm_unattributed,
        "notes_truncated": warm_truncated,
        "retry_measured": retry_measured,
        "retry_served": retry_served,
        "retry_failed": retry_measured - retry_served,
        "retry_success_rate": round(retry_served / retry_measured, 3) if retry_measured else None,
    }

    # --- #181's mid-swap window: counted in this process, because nothing in the ledger says it
    out["warm_busy"] = _busy_section(settings, busy_swap_stats())

    # --- #110's spike window: the same in-process shape, and `None` when no detector has run
    out["notify_spike"] = _spike_section(settings, spike_cooldown_stats())

    # --- the two windows whose evidence a restart erases, stated so a quiet report cannot be read
    # as "these values are right" (#66). They are measured now, but only for the process that is
    # answering: a period spanning a restart sees that restart's share and nothing before it.
    out["process_scope"] = [
        {"id": "warm_busy_cooldown_s", "value_s": settings.warm_busy_cooldown_s,
         "why": "counted in this process only; a restart erases it with the cooldown itself"},
        {"id": "notify_spike_cooldown_s", "value_s": settings.notify_spike_cooldown_s,
         "why": "counted in this process only; a restart erases it with the throttle's own state"},
    ]
    for knob in KNOBS:
        entry = dict(knob)
        entry["value_s"] = getattr(settings, knob["id"])
        entry["measured"] = knob["evidence"] != "none in the ledger"
        entry["scope"] = "process" if knob["id"] in _PROCESS_SCOPED else "ledger"
        out["knobs"].append(entry)

    out["verdict"] = _verdict(out, span_s)
    out["machines"] = await _machines(db, per_machine, user_id)
    return out


def _verdict(report: dict[str, Any], span_s: float) -> str:
    """One sentence naming which case this window is, so a reader cannot misread a zero.

    The wording follows the rule every report in this file uses: an empty window says nothing was
    measured rather than that the setting is right, and a figure that says a window is unused is
    stated as a reading rather than an instruction to change it.
    """
    swap = report["swap"]
    warm = report["warm"]
    flip = report["pin_flip"]
    busy = report["warm_busy"]
    spike = report["notify_spike"]
    spike_activity = spike["running"] and bool(
        spike["alerts_fired"] or spike["alerts_suppressed"])
    if (swap["refusals"] == 0 and warm["refusals"] == 0 and flip["shadow_evaluated"] == 0
            and busy["verdicts"] == 0 and not spike_activity):
        return (
            "nothing was held back in this window: no swap refusal, no load-failure refusal, and "
            "the displacement shadow evaluated no row. That is 'not measured', not 'these values "
            "are right'."
        )
    parts: list[str] = []
    if swap["refusals"]:
        parts.append(
            f"the swap window refused {swap['refusals']} time(s) over {round(span_s / 3600, 1)} h "
            f"({swap['refusals_per_hour']}/h), holding {swap['machine_exclusions']} machine(s) out"
        )
        if swap["ask_back_p50_s"] is not None:
            parts.append(
                f"ask-back p50 {swap['ask_back_p50_s']} s against a "
                f"{swap['ping_pong_value_s']} s window"
            )
        parts.append(
            f"the most one machine was held back inside one {swap['rate_window_s']} s window was "
            f"{swap['peak_exclusions_in_window']} against a cap of {swap['max_swaps']}")
    if warm["refusals"]:
        parts.append(
            f"the load-failure window refused {warm['refusals']} time(s), and "
            f"{warm['retry_served']} of {warm['retry_measured']} measured follow-ups were served"
        )
    if flip["shadow_evaluated"]:
        parts.append(
            f"the flip window held back {flip['held_back']} of "
            f"{flip['displaced'] + flip['held_back']} displacement-shaped rows"
        )
    if busy["verdicts"]:
        parts.append(
            f"this process has seen {busy['verdicts']} mid-swap verdict(s), which passed over "
            f"{busy['skips']} attempt(s) and paid {busy['reprobes']} more while waiting them out"
            + (f", and {busy['gap_measured']} of them have answered ({busy['gap_p50_s']} s p50)"
               if busy["gap_measured"] else ", none of them answered yet")
        )
    if spike_activity:
        parts.append(
            f"the spike window let {spike['alerts_fired']} alert(s) through and suppressed "
            f"{spike['alerts_suppressed']}"
        )
    tail = ""
    if swap["refusals_unattributed"] or warm["refusals_unattributed"]:
        tail = (f" {swap['refusals_unattributed'] + warm['refusals_unattributed']} refusal(s) named "
                "no machine, so they are in the totals and in no bucket. ")
    return ("; ".join(parts) + ". " + tail
            + "The mid-swap and spike figures are this process's counters and reset at a restart "
            "— see `process_scope`.")


async def _machines(
    db: AsyncSession, per_machine: dict[int, dict[str, Any]], user_id: int | None,
) -> list[dict[str, Any]]:
    """Per-machine figures, masked the way `evict_report` masks (#206).

    A machine the viewer owns is named; a machine they do not becomes the shared masked bucket with
    its figures kept. A refusal whose note named no machine is not a machine and gets no row: it is
    counted in `swap.refusals_unattributed` / `warm.refusals_unattributed`, so the gap is stated in
    the totals rather than dressed up as a bucket.
    """
    if not per_machine:
        return []
    names = dict((await db.exec(
        select(Server.id, Server.name).where(Server.id.in_(list(per_machine)))
    )).all())
    mine: set[int] = set()
    if user_id is not None:
        mine = set((await db.exec(_owned_server_ids(user_id))).all())
    buckets: dict[int, dict[str, Any]] = {}
    for server_id, figures in per_machine.items():
        key = _MASKED_BUCKET if user_id is not None and server_id not in mine else server_id
        bucket = buckets.setdefault(key, {
            "server_id": None if key == _MASKED_BUCKET else key,
            "server_name": OTHER_SERVER if key == _MASKED_BUCKET else names.get(server_id, f"#{server_id}"),
            "machines": 0, "swap_exclusions": 0, "warm_exclusions": 0,
            "ask_back_s": [], "retry_measured": 0, "retry_served": 0, "swap_ts": [],
        })
        bucket["machines"] += 1
        bucket["swap_exclusions"] += len(figures["swap_ts"])
        bucket["warm_exclusions"] += len(figures["warm_ts"])
        bucket["ask_back_s"].extend(figures["ask_back_s"])
        bucket["retry_measured"] += figures["retry_measured"]
        bucket["retry_served"] += figures["retry_served"]
        bucket["swap_ts"].extend(figures["swap_ts"])
    rows = []
    rate_window = get_settings().model_swap_cooldown_window_s
    for bucket in buckets.values():
        gaps = bucket.pop("ask_back_s")
        ts = bucket.pop("swap_ts")
        bucket["ask_back_p50_s"] = _pct(gaps, 0.5)
        bucket["ask_back_max_s"] = round(max(gaps), 1) if gaps else None
        bucket["peak_exclusions_in_window"] = _peak_within(ts, rate_window)
        bucket["retry_failed"] = bucket["retry_measured"] - bucket["retry_served"]
        rows.append(bucket)
    rows.sort(key=lambda r: -(r["swap_exclusions"] + r["warm_exclusions"]))
    return rows


_MASKED_BUCKET = -1
