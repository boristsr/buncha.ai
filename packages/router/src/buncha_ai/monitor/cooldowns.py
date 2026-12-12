"""What the router's cooldown windows are actually worth in a window (#718).

Six settings hold something back for a while: the pin-flip window (#352), the model-swap
ping-pong window and its rate axis (#333), the load-failure window (#312), the mid-swap re-check
window (#181), and the notification spike window (#110). Each is a number an operator picks, and
until now the only honest answer to "what should it be" was the default. This module reads the
ledger and says what each window cost and what it bought over a period, in the same shape as
`flip_report` and `evict_report`: measured figures, a rate that is the window's own utilisation,
and — where the evidence exists — the interval a value would have to beat.

Two of the six have no durable record at all, and this module says so as a `gap` rather than
inventing a number (#66: an unmeasured thing reads as unmeasured). Those two are the ticket's
instrumentation debt, listed in `docs/routing.md` §11 so the next read of this report cannot
mistake silence for health.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlmodel import func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import get_settings
from ..models import RequestLog, Server, utcnow
from ..routing.metrics import metrics_registry
from ..routing.warmth import swap_counters
from .analytics import OTHER_SERVER, _owned_server_ids, _window

# The ledger classes each window leaves behind. Named here, not inline, because a class list is the
# only place a reader can check that a window's evidence is what this report claims it is.
SWAP_CLASSES = ("model_swap_cooldown",)
LOAD_CLASSES = ("model_load_failed", "model_warming")
FLIP_COOLDOWN = "cooldown"

KNOBS: tuple[dict[str, str], ...] = (
    {
        "id": "pin_flip_cooldown_s",
        "label": "Pin-flip window (#352)",
        "evidence": "the displacement shadow's own `cooldown` verdicts",
        "note": (
            "A pinned caller that was outranked inside the window is recorded as `cooldown` rather "
            "than moved, so the window's utilisation is `suppressed_rate` — cooldown over "
            "displaced-plus-cooldown. It is the only knob of the six whose evidence names the "
            "decision and nothing else: the flip never happens, so there is no later cost to read."
        ),
    },
    {
        "id": "model_swap_cooldown_s",
        "label": "Model-swap ping-pong window (#333)",
        "evidence": "503 `model_swap_cooldown` refusal rows, and what each machine served next",
        "note": (
            "The window refuses a machine that is being asked back for the model its last swap "
            "dropped. What chooses its length is the ask-back: the gap from a refusal to the moment "
            "that same machine served that same model. A gap that ends just past the window says the "
            "window was the whole wait; a gap far past it says something else was the limit and the "
            "window is only adding a floor."
        ),
    },
    {
        "id": "model_swap_cooldown_window_s",
        "label": "Model-swap rate window (#333's rate axis)",
        "evidence": "refusal rows per machine, bucketed across the period",
        "note": (
            "The rate axis refuses once a machine has made `max_swaps` router-caused swaps inside "
            "this window. Refusals spread evenly across the window mean the cap is binding "
            "continuously; refusals clustered right after a burst mean it only bites while the burst "
            "is inside the window, which is the case a shorter window would remove."
        ),
    },
    {
        "id": "warm_cooldown_s",
        "label": "Load-failure window (#312)",
        "evidence": "503 `model_load_failed` and `model_warming` rows, and the next attempt on the "
                    "same machine and model",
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
        "evidence": "none in the ledger",
        "note": (
            "A warm-up probe refused within `warm_instant_failure_ms` is treated as the engine being "
            "mid-swap rather than broken, and is re-probed after this shorter window. Nothing "
            "distinguishes that case in a ledger row: the skip leaves no row of its own and the "
            "failure is recorded under the same class as a real probe failure. Tuning it needs an "
            "instrument, not a query."
        ),
    },
    {
        "id": "notify_spike_cooldown_s",
        "label": "Notification spike window (#110)",
        "evidence": "none in the ledger",
        "note": (
            "Traffic-spike notifications are suppressed for this long after one is emitted. The "
            "suppression state lives in the process only (`notify/detector.py`), so a restart erases "
            "it and a report cannot say how many alerts the window prevented — which is the whole "
            "question an operator would ask about a notification throttle."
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


async def cooldown_report(
    db: AsyncSession, *, since: datetime, until: datetime | None = None, user_id: int | None = None,
) -> dict[str, Any]:
    """What each cooldown window cost and bought in one period, per machine where it applies.

    Scoped and masked like every other analytics read (#133's scope, #206's identities): an admin
    sees every machine named, a non-admin sees the machines they own and one masked bucket that
    keeps the figures. The refusals themselves are the viewer's scope either way — a refusal is
    about a caller — so what masking protects is the *machine* a stranger was refused on, not the
    fact that they were refused.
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
    out["pin_flip"] = {
        "value_s": settings.pin_flip_cooldown_s,
        "shadow_evaluated": evaluated,
        "displaced": displaced,
        "held_back": held_back,
        "suppressed_rate": round(held_back / (displaced + held_back), 3)
        if displaced + held_back else None,
    }

    # --- the two swap axes (#333): refusal rows, per machine, and where they land in the period
    swap_rows = (await db.exec(
        select(RequestLog.id, RequestLog.ts, RequestLog.server_id, RequestLog.model_resolved)
        .where(*conds, RequestLog.error_class.in_(SWAP_CLASSES))
        .order_by(RequestLog.ts)
    )).all()
    warm_rows = (await db.exec(
        select(RequestLog.id, RequestLog.ts, RequestLog.server_id, RequestLog.model_resolved,
               RequestLog.status)
        .where(*conds, RequestLog.error_class.in_(LOAD_CLASSES))
        .order_by(RequestLog.ts)
    )).all()

    # The machine each refusal needs to be read against: the first row that *served* that model on
    # that machine afterwards. Loaded as one query per model that was refused, because a window with
    # no swap refusals costs nothing here and a window with thousands still only asks for the models
    # named in them.
    served_by_pair: dict[tuple[int | None, str], list[datetime]] = {}
    wanted = {(r.server_id, r.model_resolved) for r in swap_rows if r.model_resolved}
    for server_id, model in wanted:
        rows = (await db.exec(
            select(RequestLog.ts).where(
                RequestLog.server_id == server_id, RequestLog.model_resolved == model,
                RequestLog.status == 200,
            ).order_by(RequestLog.ts)
        )).all()
        served_by_pair[(server_id, model)] = list(rows)

    ask_back: list[float] = []
    per_server: dict[int | None, dict[str, Any]] = {}
    for row in swap_rows:
        entry = per_server.setdefault(row.server_id, {"refusals": 0, "ask_back_s": []})
        entry["refusals"] += 1
        served = served_by_pair.get((row.server_id, row.model_resolved), [])
        later = [ts for ts in served if ts > row.ts]
        if later:
            gap_s = (later[0] - row.ts).total_seconds()
            entry["ask_back_s"].append(round(gap_s, 1))
            ask_back.append(gap_s)

    # The rate axis reads the shape of the refusals over the period, not their count alone: how far
    # apart successive refusals on one machine are tells an operator whether the cap is holding
    # continuously or only while a burst is inside the window. An open-ended period is measured from
    # its first refusal to now, because "per hour" over a period with no end is the same question
    # asked of a period nobody named.
    span_s = (until - since).total_seconds() if until is not None else (
        max(1.0, (utcnow() - swap_rows[0].ts).total_seconds()) if swap_rows else 1.0)
    out["swap"] = {
        "ping_pong_value_s": settings.model_swap_cooldown_s,
        "rate_window_s": settings.model_swap_cooldown_window_s,
        "max_swaps": settings.model_swap_cooldown_max_swaps,
        "refusals": len(swap_rows),
        "ask_back_measured": len(ask_back),
        "ask_back_p50_s": _pct(ask_back, 0.5),
        "ask_back_p90_s": _pct(ask_back, 0.9),
        "ask_back_max_s": round(max(ask_back), 1) if ask_back else None,
        "refusals_per_hour": round(len(swap_rows) * 3600 / span_s, 1) if swap_rows else 0.0,
        # How many models the guard is holding this instant. In-process on purpose: the rows carry
        # the history, and "is anything held right now" is a question a query cannot answer.
        # `swap_counters` is cheap and returns zeroes for a machine it has never seen.
        "live_holds_now": sum(
            swap_counters(rt.server_id)["swap_holds"] for rt in metrics_registry.all()
        ),
    }

    # --- the load-failure window (#312): what a refusal was followed by on the same machine
    retry_outcomes: list[str] = []
    for row in warm_rows:
        if row.server_id is None or row.model_resolved is None:
            continue
        nxt = (await db.exec(
            select(RequestLog.status).where(
                RequestLog.server_id == row.server_id,
                RequestLog.model_resolved == row.model_resolved,
                RequestLog.ts > row.ts,
            ).order_by(RequestLog.ts).limit(1)
        )).first()
        if nxt is not None:
            retry_outcomes.append("served" if nxt == 200 else "failed")
    out["warm"] = {
        "value_s": settings.warm_cooldown_s,
        "refusals": len(warm_rows),
        "retry_measured": len(retry_outcomes),
        "retry_served": retry_outcomes.count("served"),
        "retry_failed": retry_outcomes.count("failed"),
        "retry_success_rate": round(retry_outcomes.count("served") / len(retry_outcomes), 3)
        if retry_outcomes else None,
    }

    # --- the two windows with no evidence, stated as gaps so the report cannot be read as "fine"
    out["gaps"] = [
        {"id": "warm_busy_cooldown_s", "value_s": settings.warm_busy_cooldown_s,
         "why": "the mid-swap skip leaves no ledger row of its own"},
        {"id": "notify_spike_cooldown_s", "value_s": settings.notify_spike_cooldown_s,
         "why": "suppression state is in-process only and a restart erases it"},
    ]
    for knob in KNOBS:
        entry = dict(knob)
        entry["value_s"] = getattr(settings, knob["id"])
        entry["measured"] = knob["evidence"] != "none in the ledger"
        out["knobs"].append(entry)

    out["verdict"] = _verdict(out, span_s)
    out["machines"] = await _machines(db, per_server, user_id)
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
    if swap["refusals"] == 0 and warm["refusals"] == 0 and flip["shadow_evaluated"] == 0:
        return (
            "nothing was held back in this window: no swap refusal, no load-failure refusal, and "
            "the displacement shadow evaluated no row. That is 'not measured', not 'these values "
            "are right'."
        )
    parts: list[str] = []
    if swap["refusals"]:
        parts.append(
            f"the swap window refused {swap['refusals']} time(s) over {round(span_s / 3600, 1)} h "
            f"({swap['refusals_per_hour']}/h)"
        )
        if swap["ask_back_p50_s"] is not None:
            parts.append(
                f"ask-back p50 {swap['ask_back_p50_s']} s against a "
                f"{swap['ping_pong_value_s']} s window"
            )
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
    return "; ".join(parts) + ". Two windows have no ledger evidence at all — see `gaps`."


async def _machines(
    db: AsyncSession, per_server: dict[int | None, dict[str, Any]], user_id: int | None,
) -> list[dict[str, Any]]:
    """Per-machine swap figures, masked the way `evict_report` masks (#206).

    A machine the viewer owns is named; a machine they do not becomes the shared masked bucket with
    its figures kept. Refusals with no machine (the out-of-queue rows, #133) stay in the totals and
    are reported as `unattributed`.
    """
    if not per_server:
        return []
    names = dict((await db.exec(
            select(Server.id, Server.name).where(Server.id.in_(
                [sid for sid in per_server if sid is not None]
            ))
        )).all())
    mine: set[int] = set()
    if user_id is not None:
        mine = set((await db.exec(_owned_server_ids(user_id))).all())
    buckets: dict[int, dict[str, Any]] = {}
    unattributed = 0
    for server_id, figures in per_server.items():
        if server_id is None:
            unattributed += figures["refusals"]
            continue
        key = _MASKED_BUCKET if user_id is not None and server_id not in mine else server_id
        bucket = buckets.setdefault(key, {
            "server_id": None if key == _MASKED_BUCKET else key,
            "server_name": OTHER_SERVER if key == _MASKED_BUCKET else names.get(key, f"#{key}"),
            "machines": 0, "refusals": 0, "ask_back_s": [],
        })
        bucket["machines"] += 1
        bucket["refusals"] += figures["refusals"]
        bucket["ask_back_s"].extend(figures["ask_back_s"])
    rows = []
    for bucket in buckets.values():
        gaps = bucket.pop("ask_back_s")
        bucket["ask_back_p50_s"] = _pct(gaps, 0.5)
        bucket["ask_back_max_s"] = round(max(gaps), 1) if gaps else None
        rows.append(bucket)
    rows.sort(key=lambda r: -r["refusals"])
    if unattributed:
        rows.append({"server_id": None, "server_name": "no machine named",
                     "machines": 0, "refusals": unattributed,
                     "ask_back_p50_s": None, "ask_back_max_s": None})
    return rows


_MASKED_BUCKET = -1
