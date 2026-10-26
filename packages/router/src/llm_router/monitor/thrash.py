"""Conversation-thrash analytics (#165 Phase 2a): mining the instrument rows.

`speed_report` answers "how fast is this model?" — this module answers the #165 question:
"is interleaving conversations on this server *expensive*, and how expensive?" It turns
the Phase-1 conversation-identity columns (`conversation_id`, `conv_turn_no`,
`conv_prefix_blocks`, `conv_chain_chars`) into the cold-vs-warm turn economics the
residency scheduler needs, plus the residency-floor calibration the design insists must
be measured rather than guessed (#165 §6).

Methodology (all over served rows, chronological per (server, model_resolved)):

- **Cold vs warm turn**: a row is *cold* when it is the conversation's first row on that
  pair, or when the previously served row on the pair belonged to a different
  conversation (the conversation resumed after an interruption, so its KV prefix was
  almost certainly evicted). Everything else is *warm*. The cold/warm latency ratio is
  the thrash multiplier for that pair.
- **Interruption events**: each conversation switch A→B followed by A's return pays a
  re-prefill. The wasted time is estimated as the returning row's TTFT minus the median
  TTFT of A's own warm turns (what it would have cost had the cache survived). Events
  whose return shows no spike (`wasted_ms` 0 or unknown) carry no evidence either way
  and are excluded from the calibration arithmetic — enforcement cannot claim a saving
  the data never showed.
- **Residency-floor calibration**: over a size ladder, each candidate floor protects the
  interruptions whose interrupted conversation was at least that large. `avoided_ms` is
  the re-prefill waste those protections would have prevented; `added_wait_ms` is one
  drain-turn of the protected conversation per protected event (the hold the interrupter
  would have paid). The recommended floor is the smallest candidate whose avoided cost
  beats the added wait by `_ENFORCE_RATIO` — exactly §3's cost-gating rule: only
  devastating-size conversations may hold the engine.
- **Regime gate**: cached/prompt ratio per prompt-size band, per server. A large-prompt
  band that stays mostly uncached is the collapse signature §3 names as the condition
  for windows to activate at all; a server whose large prompts cache well is in the
  benign regime and would see zero benefit.

Rows without conversation identity (instrument off, non-chat bodies) still feed the
size-band view — the §5 failure mode 1 fallback ("drop the tree, keep raw mining") stands
on this same query. Null-server refusal rows are excluded here: they carry identity but
no pair to contend on (the per-server views own the refusal story, #133).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from statistics import median

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import RequestLog, Server
from .analytics import _mean, _window

# Columns the report aggregates over, in a fixed tuple order.
_THRASH_COLS = (
    RequestLog.server_id, Server.name, RequestLog.model_resolved,
    RequestLog.conversation_id, RequestLog.conv_turn_no, RequestLog.conv_chain_chars,
    RequestLog.status, RequestLog.latency_ms, RequestLog.ttft_ms,
    RequestLog.prompt_tokens, RequestLog.cached_tokens,
)
(_SID, _SNAME, _MRES, _CONV, _TURN, _CHARS, _ST, _LAT, _TTFT, _PROMPT, _CACHED) = range(11)

# Prompt-size bands (tokens) for the cached-ratio regime view. None = open-ended top band.
_SIZE_BANDS: tuple[tuple[int, int | None], ...] = (
    (0, 1_024), (1_024, 4_096), (4_096, 16_384), (16_384, 65_536), (65_536, None),
)
_BAND_LABELS = ("<1k", "1-4k", "4-16k", "16-64k", ">64k")
# The bands at or above index 2 are "large prompts" for the regime gate.
_REGIME_BAND_START = 2
_REGIME_MIN_ROWS = 5  # a ratio over fewer rows than this proves nothing
_REGIME_UNCACHED_SHARE = 0.5  # large-prompt rows more than half uncached = collapse
# Calibration: the avoided re-prefill must beat the added hold wait by this factor.
_ENFORCE_RATIO = 2.0
# Prefill-rate calibration only measures residency-sized chains: a short turn's TTFT is
# overhead-dominated, so including it would overstate the per-kchar rate the savings use.
_PREFILL_MIN_CHARS = 4_096
_FLOOR_LADDER = (4_096, 8_192, 16_384, 32_768, 65_536, 131_072, 262_144)


def _band(size_tokens: int) -> int:
    for i, (_lo, hi) in enumerate(_SIZE_BANDS):
        if hi is None or size_tokens < hi:
            return i
    return len(_SIZE_BANDS) - 1


def _analyze_pair(rows: list[tuple]) -> dict:
    """Cold/warm economics and interruption events for one (server, model) sequence.

    `rows` must be chronological. Only served rows with conversation identity count;
    the classification mirrors engine-cache reality, not turn numbers: a conversation's
    second turn is warm only when nothing else ran on the pair in between.
    """
    conv_state: dict[str, dict] = {}
    last_conv: str | None = None
    served_identity = 0
    cold_lat: list[float] = []
    warm_lat: list[float] = []
    cold_per_kchar: list[float] = []
    warm_per_kchar: list[float] = []
    interruptions: list[dict] = []
    for r in rows:
        if r[_ST] >= 400:
            continue
        conv = r[_CONV]
        if conv is None:
            continue
        served_identity += 1
        state = conv_state.get(conv)
        known = state is not None
        cold = not known or last_conv != conv
        if state is None:
            state = conv_state[conv] = {
                "warm_ttft": [], "warm_lat": [], "lat": [], "last_ttft": None, "last_chars": None,
            }
        if known and last_conv is not None and last_conv != conv:
            # `conv` is *resuming*: something else ran on this pair since its last turn, so its
            # KV prefix was almost certainly evicted and this turn pays a full re-prefill. The
            # waste is attributed to the resuming conversation (the one that lost its cache),
            # against its own warm baseline — what its prefill costs when the cache survives.
            # `turn_cost_ms` is the drain cost of keeping it resident: one of its warm turns.
            baseline = median(state["warm_ttft"]) if state["warm_ttft"] else state["last_ttft"]
            drain = median(state["warm_lat"]) if state["warm_lat"] else (
                median(state["lat"]) if state["lat"] else None
            )
            ttft = r[_TTFT]
            wasted = int(max(0.0, ttft - baseline)) if ttft is not None and baseline is not None else None
            interruptions.append({
                "interrupted_id": conv,
                "interrupted_chars": state["last_chars"],
                "caused_by": last_conv,
                "wasted_ms": wasted,
                "turn_cost_ms": round(drain) if drain is not None else None,
            })
        lat, ttft, chars = r[_LAT], r[_TTFT], r[_CHARS]
        if lat is not None:
            (cold_lat if cold else warm_lat).append(float(lat))
        if ttft is not None and chars and chars >= _PREFILL_MIN_CHARS:
            # Observed prefill cost per 1k canonical characters — the `conv_prefill_ms_per_kchar`
            # calibration material (cold turns are full-prefill by construction). Measured only
            # on residency-sized chains: a short turn's TTFT is overhead-dominated, so mixing it
            # in would overstate the per-kchar rate the residency saving is estimated with.
            (cold_per_kchar if cold else warm_per_kchar).append(ttft * 1000.0 / chars)
        if not cold:
            if ttft is not None:
                state["warm_ttft"].append(float(ttft))
            if lat is not None:
                state["warm_lat"].append(float(lat))
        if lat is not None:
            state["lat"].append(float(lat))
        if ttft is not None:
            state["last_ttft"] = ttft
        if chars is not None:
            state["last_chars"] = chars
        last_conv = conv
    cold_avg = _mean(cold_lat)
    warm_avg = _mean(warm_lat)
    return {
        "served_identity": served_identity,
        "conversations": len(conv_state),
        "cold_rows": len(cold_lat),
        "warm_rows": len(warm_lat),
        "cold_avg_latency_ms": cold_avg,
        "warm_avg_latency_ms": warm_avg,
        "thrash_multiplier": round(cold_avg / warm_avg, 2) if cold_avg and warm_avg else None,
        "cold_prefill_ms_per_kchar": round(median(cold_per_kchar), 1) if cold_per_kchar else None,
        "warm_prefill_ms_per_kchar": round(median(warm_per_kchar), 1) if warm_per_kchar else None,
        "interruptions": interruptions,
    }


def _size_bands(rows: list[tuple]) -> list[dict]:
    """Cached/prompt ratio per prompt-size band — the regime gate's evidence (§3)."""
    bands: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0])  # rows, prompt, cached
    for r in rows:
        if r[_ST] >= 400 or r[_PROMPT] is None or r[_PROMPT] <= 0:
            continue
        size = r[_PROMPT] if r[_CACHED] is not None else None
        if size is None:
            continue  # a row that reports no cached count cannot evidence the ratio
        b = _band(size)
        bands[b][0] += 1
        bands[b][1] += r[_PROMPT]
        bands[b][2] += r[_CACHED]
    out: list[dict] = []
    for i, label in enumerate(_BAND_LABELS):
        rows_n, prompt, cached = bands.get(i, [0, 0, 0])
        ratio = round(cached / prompt, 3) if prompt else None
        out.append({
            "band": label, "rows": rows_n, "cached_ratio": ratio,
            "uncached_share": round(1.0 - ratio, 3) if ratio is not None else None,
        })
    return out


def _regime_seen(bands: list[dict]) -> bool:
    """True when a large-prompt band is mostly uncached — the thrash regime signature."""
    for band in bands[_REGIME_BAND_START:]:
        if band["rows"] >= _REGIME_MIN_ROWS and band["uncached_share"] is not None \
                and band["uncached_share"] >= _REGIME_UNCACHED_SHARE:
            return True
    return False


def _calibrate(interruptions: list[dict], served_identity_rows: list[tuple]) -> tuple[list[dict], int | None]:
    """Residency-floor sweep over the size ladder (§6: calibrated, never preset blind).

    Only interruptions with observed evidence (a positive `wasted_ms` on the return)
    enter the arithmetic; a return that shows no spike proves nothing worth protecting.
    """
    evid = [ev for ev in interruptions if ev["wasted_ms"] and ev["interrupted_chars"] and ev["turn_cost_ms"]]
    chars = [r[_CHARS] for r in served_identity_rows if r[_CHARS]]
    max_chars = max(chars, default=0)
    ladder = [f for f in _FLOOR_LADDER if f <= max_chars]
    if not ladder and max_chars:
        ladder = [max_chars]
    calib: list[dict] = []
    for floor in ladder:
        protected = [ev for ev in evid if ev["interrupted_chars"] >= floor]
        avoided = sum(ev["wasted_ms"] for ev in protected)
        added = sum(ev["turn_cost_ms"] for ev in protected)
        eligible = sum(1 for c in chars if c >= floor)
        calib.append({
            "floor_chars": floor,
            "eligible_share": round(eligible / len(chars), 3) if chars else None,
            "protected_events": len(protected),
            "avoided_ms": int(avoided),
            "added_wait_ms": int(added),
            "ratio": round(avoided / added, 2) if added else None,
        })
    recommended = next(
        (c["floor_chars"] for c in calib
         if c["protected_events"] >= 1 and c["ratio"] is not None and c["ratio"] >= _ENFORCE_RATIO),
        None,
    )
    return calib, recommended


async def thrash_report(
    db: AsyncSession,
    *,
    since: datetime,
    user_id: int | None = None,
    server_ids: list[int] | None = None,
) -> dict:
    """Thrash economics over the window: cold/warm turns, interruption waste, floor
    calibration, per-server regime and enforce/do-not-enforce verdicts.

    Scoped exactly like the other analytics views (`_window`): admins see everything,
    a non-admin sees their own requests plus traffic on servers they own.
    """
    conds = _window([], since, user_id)
    if server_ids is not None:
        conds.append(RequestLog.server_id.in_(server_ids))
    stmt = (
        select(*_THRASH_COLS)
        .outerjoin(Server, RequestLog.server_id == Server.id)
        .where(*conds)
        .order_by(RequestLog.id)  # insertion order == completion order (ts is stamped at completion, #155)
    )
    rows = list((await db.exec(stmt)).all())
    identity_rows = [r for r in rows if r[_CONV] is not None]
    served_identity = [r for r in identity_rows if r[_ST] < 400]

    pairs: dict[tuple[int | None, str], list[tuple]] = defaultdict(list)
    names: dict[int | None, str | None] = {}
    for r in rows:
        names[r[_SID]] = r[_SNAME]
        if r[_SID] is not None and r[_MRES] is not None:
            pairs[(r[_SID], r[_MRES])].append(r)
    analyses = {key: _analyze_pair(v) for key, v in pairs.items()}

    # Per-server rollup over that server's (server, model) pairs.
    rollup: dict[int | None, dict] = {}
    for (sid, _mres), a in analyses.items():
        srv = rollup.setdefault(sid, {
            "server_id": sid, "server_name": names.get(sid), "identity_rows": 0,
            "conversations": 0, "pairs": 0, "interruptions": 0, "evidenced_events": 0,
            "avoided_ms": 0, "added_wait_ms": 0, "cold_lat": [], "warm_lat": [],
            "cold_per_kchar": [], "rows": [],
        })
        srv["identity_rows"] += a["served_identity"]
        srv["conversations"] = max(srv["conversations"], a["conversations"])
        srv["pairs"] += 1
        srv["interruptions"] += len(a["interruptions"])
        for ev in a["interruptions"]:
            if ev["wasted_ms"]:
                srv["evidenced_events"] += 1
                srv["avoided_ms"] += ev["wasted_ms"]
                if ev["turn_cost_ms"]:
                    srv["added_wait_ms"] += ev["turn_cost_ms"]
        if a["cold_avg_latency_ms"] is not None:
            srv["cold_lat"].append(a["cold_avg_latency_ms"])
        if a["warm_avg_latency_ms"] is not None:
            srv["warm_lat"].append(a["warm_avg_latency_ms"])
        if a["cold_prefill_ms_per_kchar"] is not None:
            srv["cold_per_kchar"].append(a["cold_prefill_ms_per_kchar"])
    for r in rows:
        if r[_SID] is not None:
            rollup[r[_SID]]["rows"].append(r)

    calibration, recommended_floor = _calibrate(
        [ev for a in analyses.values() for ev in a["interruptions"]], served_identity
    )

    servers: list[dict] = []
    for sid, srv in rollup.items():
        cold_avg = _mean(srv["cold_lat"]) if srv["cold_lat"] else None
        warm_avg = _mean(srv["warm_lat"]) if srv["warm_lat"] else None
        bands = _size_bands(srv["rows"])
        ratio = round(srv["avoided_ms"] / srv["added_wait_ms"], 2) if srv["added_wait_ms"] else None
        if srv["avoided_ms"] >= 1000 and ratio is not None and ratio >= _ENFORCE_RATIO:
            verdict = "enforce-candidate"
        elif srv["interruptions"]:
            verdict = "do-not-enforce"
        else:
            verdict = "no-contention"
        servers.append({
            "server_id": sid, "server_name": srv["server_name"],
            "identity_rows": srv["identity_rows"], "conversations": srv["conversations"],
            "pairs": srv["pairs"], "interruptions": srv["interruptions"],
            "evidenced_events": srv["evidenced_events"],
            "avoided_ms": int(srv["avoided_ms"]), "added_wait_ms": int(srv["added_wait_ms"]),
            "avoided_over_added": ratio,
            "cold_avg_latency_ms": cold_avg, "warm_avg_latency_ms": warm_avg,
            "thrash_multiplier": round(cold_avg / warm_avg, 2) if cold_avg and warm_avg else None,
            "cold_prefill_ms_per_kchar": round(median(srv["cold_per_kchar"]), 1) if srv["cold_per_kchar"] else None,
            "size_bands": bands,
            "thrash_regime_seen": _regime_seen(bands),
            "verdict": verdict,
        })
    servers.sort(key=lambda d: d["avoided_ms"], reverse=True)

    by_model = [
        {"server_id": sid, "server_name": names.get(sid), "model": mres, **a}
        for (sid, mres), a in analyses.items()
    ]
    by_model.sort(key=lambda d: d["served_identity"], reverse=True)

    if not identity_rows:
        verdict = (
            "No conversation-identity rows in the window: the instrument is off, no chat traffic "
            "ran, or the rows predate Phase 1. Nothing to decide."
        )
    elif not any(a["interruptions"] for a in analyses.values()):
        verdict = (
            "Conversations never contended on a server: residency scheduling has nothing to "
            "protect — do not enforce (the instrument proved the negative, §5 failure mode 2)."
        )
    elif recommended_floor is not None:
        verdict = (
            f"Thrash with re-prefill waste observed; residency becomes cost-justified at a floor of "
            f"{recommended_floor} canonical characters. Per-server verdicts below decide enforcement "
            "server by server (§3: only devastating-size conversations may hold the engine)."
        )
    else:
        verdict = (
            "Conversations contend, but no size floor makes re-prefill waste beat the hold wait — "
            "the interruptions are not devastating. Do not enforce yet; keep measuring."
        )

    return {
        "window_start": since.isoformat(),
        "overview": {
            "rows": len(rows),
            "identity_rows": len(identity_rows),
            "served_identity_rows": len(served_identity),
            "conversations": len({r[_CONV] for r in identity_rows}),
            "servers": len([s for s in rollup if s is not None]),
        },
        "verdict": verdict,
        "recommended_floor_chars": recommended_floor,
        "enforce_ratio": _ENFORCE_RATIO,
        "floor_calibration": calibration,
        "servers": servers,
        "pairs": by_model,
    }
