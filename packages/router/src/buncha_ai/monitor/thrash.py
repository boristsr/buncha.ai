"""Conversation-thrash analytics (#165 Phase 2a): mining the instrument rows.

`speed_report` answers "how fast is this model?" — this module answers the #165 question:
"is interleaving conversations on this server *expensive*, and how expensive?" It turns
the Phase-1 conversation-identity columns (`conversation_id`, `conv_turn_no`,
`conv_prefix_blocks`, `conv_chain_chars`) into the cold-vs-warm turn economics the
residency scheduler needs, plus the residency-floor calibration the design insists must
be measured rather than guessed (#165 §6).

Methodology (all over served rows -- `analytics._is_served`, the one predicate #614 ruled, and not
`status < 400` on its own -- chronological per (server, model_resolved)):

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
  the re-prefill waste those protections would have prevented **plus the model-swap seconds**
  (#211): on a single-model server the returning conversation also waited for the engine to load
  its model back, and that wait is the observed `warm_gate_ms` of the returning row — never a
  guessed constant, split in the report as `reprefill_ms` / `swap_ms`. `added_wait_ms` is one
  drain-turn of the protected conversation per protected event (the hold the interrupter
  would have paid) — holding does not buy the interrupter's load, it defers it, so the swap is
  only ever counted on the avoided side. The recommended floor is the smallest candidate whose
  avoided cost beats the added wait by `_ENFORCE_RATIO` — exactly §3's cost-gating rule: only
  devastating-size conversations may hold the engine.
- **Regime gate**: per server, two evidence paths in a fixed order (#210). First the cached/prompt
  ratio per prompt-size band: a large-prompt band that stays mostly uncached is the collapse
  signature §3 names as the condition for windows to activate at all, and a server whose large
  prompts cache well is in the benign regime and would see zero benefit. Where no large band has
  rows to read — the engine reported no cached count on the door this traffic arrived on — the
  router falls back to its own conversation telemetry: residency-sized prefixes being re-paid for
  after an interruption, on conversations that keep growing. A return counts as a rebuild whether or
  not its chain grew — the set the report counts is the set it prices (#621). The answer is a state
  — `seen`, `not-seen`, `unmeasured` — and every server names which path decided it, so an empty
  evidence set can no longer read as a measured benign cache. TTFT per kilochars, split rebuild
  against continue, is printed beside it as a supporting number and never as a trigger.
- **Shadow replay** (Phase 2b): the `shadow_*` columns carry what the residency rule would
  have decided at each dispatch. Per server the report prices the holds it would have made
  (`saved_ms` of avoided re-prefill) against the *extra* delay they would have caused — the
  shadow hold minus the queue wait that request actually paid — and pairs that with the
  mined history into one `recommendation`. Enforcement needs both to agree; shadow alone or
  history alone is a reason to keep measuring.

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
from ..proxy.engines import prefill_clock_for
from ..routing.warm_wait import VERDICT_UNPRICED, VERDICT_WAIT_CHEAPER
from ..routing.warm_wait import VERDICTS as WARM_WAIT_VERDICTS
from .analytics import _is_served, _mean, _window

# Columns the report aggregates over, in a fixed tuple order.
_THRASH_COLS = (
    RequestLog.server_id, Server.name, RequestLog.model_resolved,
    RequestLog.conversation_id, RequestLog.conv_turn_no, RequestLog.conv_chain_chars,
    RequestLog.status, RequestLog.latency_ms, RequestLog.ttft_ms,
    RequestLog.prompt_tokens, RequestLog.cached_tokens, RequestLog.queue_wait_ms,
    RequestLog.shadow_conv_eligible, RequestLog.shadow_hold_ms,
    RequestLog.shadow_saved_ms, RequestLog.shadow_interrupt_id,
    RequestLog.warm_gate_ms, Server.single_model_mode, Server.engine_type,
    # #439: what enforcement actually spent on this machine, as opposed to what the shadow above
    # predicted. The A/B the acting path exists for is this against that, on the same server.
    # `residency_reask_wait_ms` (#532's split) travels beside it because this report's figure has always
    # been "what the caller really paid", which is now two columns; see `_wait_paid`.
    RequestLog.residency_wait_ms, RequestLog.residency_reask_wait_ms,
    RequestLog.residency_saved_ms, RequestLog.residency_declined_by,
    # #475: the other trade this machine's admission made — the warm box it was sent past, how long that
    # box was projected to free up, and what rebuilding this client's prompt here was priced at. Read
    # per machine because the question is per machine: a fleet where the order costs nothing on one box
    # and pays a rebuild on another is not one number, and #475's balance half has to be decided on the
    # split rather than the mean.
    RequestLog.warm_wait_verdict, RequestLog.warm_wait_spared_server_id,
    RequestLog.warm_wait_ms, RequestLog.warm_wait_cost_ms, RequestLog.warm_wait_drain_measured,
    # #614: this reader tests what *served* means, so it has to read the field that carries it. A
    # failed engine attempt is written with `status = 0`, and `0 < 400` is true -- which is how a
    # request no engine answered became a turn in this module's cold-vs-warm sequence.
    RequestLog.error_class,
)
(_SID, _SNAME, _MRES, _CONV, _TURN, _CHARS, _ST, _LAT, _TTFT, _PROMPT, _CACHED, _QUEUE,
 _SH_EL, _SH_HOLD, _SH_SAVED, _SH_INT, _GATE, _SINGLE, _ENGINE,
 _RS_WAIT, _RS_REASK, _RS_SAVED, _RS_DECL,
 _WW_VERDICT, _WW_SPARED, _WW_WAIT, _WW_COST, _WW_MEASURED, _ERRCLS) = range(29)

# Prompt-size bands (tokens) for the cached-ratio regime view. None = open-ended top band.
_SIZE_BANDS: tuple[tuple[int, int | None], ...] = (
    (0, 1_024), (1_024, 4_096), (4_096, 16_384), (16_384, 65_536), (65_536, None),
)
_BAND_LABELS = ("<1k", "1-4k", "4-16k", "16-64k", ">64k")
# The bands at or above index 2 are "large prompts" for the regime gate.
_REGIME_BAND_START = 2
_REGIME_MIN_ROWS = 5  # a ratio over fewer rows than this proves nothing
_REGIME_UNCACHED_SHARE = 0.5  # large-prompt rows more than half uncached = collapse
# #210: three states, not a boolean. An unevidenced band is not a benign measurement — on an engine
# that reports no cached count every band holds zero rows, and the old `False` printed as
# "regime seen: no", which an operator reads as "the cache is holding up here". That is the
# opposite of what an empty evidence set means, and it is the half of this ticket that is worth
# fixing even before any new signal exists.
REGIME_SEEN = "seen"
REGIME_NOT_SEEN = "not-seen"
REGIME_UNMEASURED = "unmeasured"
# Calibration: the avoided re-prefill must beat the added hold wait by this factor.
_ENFORCE_RATIO = 2.0
# Prefill-rate calibration only measures residency-sized chains: a short turn's TTFT is
# overhead-dominated, so including it would overstate the per-kchar rate the savings use.
_PREFILL_MIN_CHARS = 4_096
# #210's fallback evidence path, read only where the cached ratio has nothing to say: the router
# watches a conversation's own prefix grow (Phase-1 `conv_chain_chars`) and whether an interrupted
# turn had to rebuild it. Two sources, so the report must name which one decided the verdict.
EVIDENCE_CACHED = "cached-ratio"      # some row in the window carried an engine-reported cached count
EVIDENCE_PREFIX = "prefix-growth"     # inferred from the router's conversation telemetry
# Residency-sized chains only, for the same reason as the prefill rate below: rebuilding a
# 500-character prefix is cheap, so counting it would call every chat a collapse regime.
_PREFIX_MIN_CHARS = _PREFILL_MIN_CHARS
_PREFIX_MIN_REBUILTS = 2  # one rebuild is an anecdote; §3's regime is a repeated pattern
_PREFIX_GROWTH_SHARE = 0.5  # most continuations growing: the prefix is being built, not reused
_FLOOR_LADDER = (4_096, 8_192, 16_384, 32_768, 65_536, 131_072, 262_144)
# #475: the start-vs-wait share is drawn from two estimates, so a ratio over a handful of trades is an
# anecdote about two rows rather than a reading of a machine. Same discipline as `_REGIME_MIN_ROWS`:
# the counts are always printed, but the share — the number that would decide a policy — needs a
# population behind it, and below this floor the report says `too-few-trades` instead of a ratio.
_START_OR_WAIT_MIN_TRADES = 5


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
        if not _is_served(r[_ST], r[_ERRCLS]):
            # #614: a status-0 row is the ledger's word for "no engine answered", and a row with an
            # `error_class` says what went wrong. Neither is a turn this conversation took, so neither
            # belongs in the sequence that decides what was cold, what was warm, and what interrupted
            # what -- which this module's own docstring has always said it measured.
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
            # The other half of what an interruption cost (#211). On a single-model server the
            # returning conversation did not only rebuild its prefix — the engine had to load its
            # model back first, and that wait is measured on this very row as `warm_gate_ms`. It is
            # read from the row rather than estimated, because B13 showed a cost model built from
            # `queue_wait_ms + latency_ms` prices that swap at zero on exactly the engines where
            # swaps dominate. NULL means the gate never ran here (a multi-model server, or telemetry
            # from before #211), which is unknown rather than free (#66); 0 means the gate ran and the
            # model was still resident, so this interruption really cost no swap.
            #
            # Only this row's window is counted as avoided. The interrupter's own load would have
            # happened anyway had the conversation been held — it would just have happened later — so
            # claiming the whole span's load seconds would book a saving that enforcement cannot make.
            swap_ms = r[_GATE]
            interruptions.append({
                "interrupted_id": conv,
                "interrupted_chars": state["last_chars"],
                "caused_by": last_conv,
                "wasted_ms": wasted,
                "turn_cost_ms": round(drain) if drain is not None else None,
                "swap_ms": swap_ms,
            })
        lat, ttft, chars = r[_LAT], r[_TTFT], r[_CHARS]
        if lat is not None:
            (cold_lat if cold else warm_lat).append(float(lat))
        if (ttft is not None and chars and chars >= _PREFILL_MIN_CHARS
                and prefill_clock_for(r[_ENGINE])):
            # Observed prefill cost per 1k canonical characters — the `conv_prefill_ms_per_kchar`
            # calibration material (cold turns are full-prefill by construction). Measured only
            # on residency-sized chains: a short turn's TTFT is overhead-dominated, so mixing it
            # in would overstate the per-kchar rate the residency saving is estimated with.
            #
            # Skipped on a family with no prefill clock (#620's ruling 23071): this figure is TTFT per
            # 1k characters wearing a prefill unit, and on Strata the first token does not move with the
            # prompt at all, so the calibration would read as a machine that prefills 100k tokens in 3.4
            # s. An absent reading is the honest answer (#66), and the measured route is where a prefill
            # cost should come from on those engines: #417's benchmark reports `prefill_ms_per_kchar`
            # from a press that says the model was already resident, which is a prefill and not a
            # first-token time. `wasted_ms` above is untouched — it prices a lost cache in milliseconds,
            # and a first token is a real first token on every family.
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
        # Whether this pair can have a swap cost at all. A server not in single-model mode never runs
        # the warm gate, so its `swap_ms` is 0 by construction rather than by measurement — worth
        # saying in the report, because a zero here is not evidence that swaps are cheap.
        "single_model_mode": any(bool(r[_SINGLE]) for r in rows),
        "swap_ms": sum(ev["swap_ms"] or 0 for ev in interruptions),
        "interruptions": interruptions,
    }


def _size_bands(rows: list[tuple]) -> list[dict]:
    """Cached/prompt ratio per prompt-size band — the regime gate's evidence (§3)."""
    bands: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0])  # rows, prompt, cached
    for r in rows:
        if not _is_served(r[_ST], r[_ERRCLS]) or r[_PROMPT] is None or r[_PROMPT] <= 0:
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


def _prefix_evidence(rows: list[tuple]) -> dict:
    """Prefix growth the router can see for itself (#210) — the evidence path for engines that
    report no cached count.

    Whether a row carries a cached count is a fact about the engine *and the door it answered on*:
    LM Studio answers `cache_read_input_tokens` on the Messages door and
    `input_tokens_details.cached_tokens` on the Responses door, and nothing on Chat Completions —
    which is where nearly all of its traffic arrives (#210's measured table: 4 cached rows out of
    79,599 on `box-anon`). A verdict built only on that field is therefore blind per door, and the
    old boolean made that blindness look like a benign cache.

    The router does not need the engine to confess anything: Phase-1 telemetry records the canonical
    chain per turn (`conv_chain_chars`), so it can watch a conversation's own prefix get longer and
    know whether that turn had to *rebuild* it (the pair ran something else in between, so the KV
    prefix was almost certainly evicted) or merely *continued* it (nothing interrupted, so the prefix
    was still there). Repeatedly rebuilding a residency-sized prefix on a set of conversations that
    keeps growing is the churn §3 calls the collapse regime, and this measures it without any
    engine field at all.

    Only residency-sized chains count, for the same reason `_calibrate` and the prefill rate do: a
    500-character turn's prefix is cheap to rebuild, and counting it would make every chat look like
    thrash. Turn counts are per conversation, so a single-turn blast contributes nothing — that is
    the absence of evidence, not evidence of calm.

    A conversation that comes back after an interruption at the *same* chain size is the case a growth
    test cannot see: a client that trims history as it appends keeps its chain the same length turn after
    turn, and re-pays for a prefix exactly as large as the one it left. #621 ruled what this block calls a
    rebuild, and ruled for the priced population: **a residency-sized return that had an interrupter is a
    rebuilt prefix, grown or not**. So `rebuilt_turns` counts the same rows the TTFT rate below is drawn
    from, which is what stops the report printing a 1,721— rebuild price beside "0 rebuilt" — the live
    `lmstudio` single-model box's headline (#437's witness: 7 interrupted returns, every one of them at the
    chain size it left). `interrupted_turns` is published as that same set because #437 shipped this name
    as the rate's population, and `interrupted_same_size_turns` remains the part a growth test cannot see.

    Growth did not lose its job. `grown_turns` and `growth_share` stay, and the gate still asks both of its
    halves: the ruling moved *which rows* the rebuild half counts, not the test (#210 stands). A prefix
    that grows with nothing interleaved still means the cache held, and a steady prefix nobody ever leaves
    still means a chain the engine may well be reusing.

    The TTFT-per-kchar split is printed as a *supporting* number, never as a trigger (the maintainer's
    ordering): if a rebuilt prefix really costs more per character than a continued one, the two
    medians diverge and the reader can see the rebuild was a cold prefill.
    """
    last_chars: dict[str, int] = {}
    last_conv: str | None = None
    continuations = 0   # turns with a predecessor on the same conversation
    grown = 0           # of those, the ones whose chain got longer at residency size
    # #621's ruling in one line: a residency-sized return that had an interrupter is a rebuilt prefix,
    # whether or not its chain grew. Before it the count asked for growth *and* an interruption while the
    # rate below priced every interrupted return, and the live `box-anon` read showed what two populations
    # cost a reader — a 1,721x rebuild price printed beside `rebuilt_turns: 0`, on the one machine whose
    # whole regime verdict rests on that count.
    rebuilt = 0
    # Canonical characters those returns re-paid for: their *whole* prefix, not their growth. An evicted
    # chain is re-run in full, which is what the count is a count of, and is why #437's same-size returns
    # were never free. What the window grew is still here, as `grown_turns` and `growth_share`.
    rebuilt_chars = 0
    interrupted_same_size = 0  # of the rebuilds, the ones that came back at the size they left
    rebuild_per_kchar: list[float] = []
    continue_per_kchar: list[float] = []
    for r in rows:
        if not _is_served(r[_ST], r[_ERRCLS]) or r[_CONV] is None:
            continue
        conv = r[_CONV]
        chars = r[_CHARS]
        previous = last_chars.get(conv)
        if chars is not None and previous is not None:
            # A continuation: this conversation already had a turn on this server, so `previous` is
            # the prefix the engine had (or had, before something interrupted it).
            interrupted = last_conv is not None and last_conv != conv
            continuations += 1
            # Residency-sized only: `previous` is what the prefix already cost, so a chain under the
            # floor cannot be the devastating-size traffic §3 reserves protection windows for.
            if chars >= _PREFIX_MIN_CHARS and interrupted:
                rebuilt += 1
                rebuilt_chars += chars
                if chars == previous:
                    interrupted_same_size += 1
            if chars > previous and chars >= _PREFIX_MIN_CHARS:
                grown += 1
            if chars >= _PREFIX_MIN_CHARS and r[_TTFT] is not None:
                (rebuild_per_kchar if interrupted else continue_per_kchar).append(
                    r[_TTFT] * 1000.0 / chars
                )
            last_chars[conv] = chars
        elif chars is not None:
            last_chars.setdefault(conv, chars)
        last_conv = conv
    rebuild_rate = round(median(rebuild_per_kchar), 1) if rebuild_per_kchar else None
    continue_rate = round(median(continue_per_kchar), 1) if continue_per_kchar else None
    return {
        "continuations": continuations,
        "grown_turns": grown,
        "rebuilt_turns": rebuilt,
        # What those returns re-paid for, in canonical characters: the whole prefix the engine re-ran
        # without ever telling us it did. The same rows as the count since #621, so whole chains — what
        # the window *grew* is `grown_turns`, and that is what `growth_share` below is a share of.
        "rebuilt_chars": rebuilt_chars,
        "growth_share": round(grown / continuations, 3) if continuations else None,
        # The population the TTFT rate below is drawn from. Since #621's ruling that is the same set as
        # `rebuilt_turns`, and it stays published under both names because #437 shipped this one as the
        # rate's population: a reader holding `rebuild_ttft_ms_per_kchar` should still be able to ask how
        # many rows it rests on. `interrupted_same_size_turns` is the part of it a growth test can never
        # see -- a client that re-sends the same prompt after being interrupted re-paid for its prefix at
        # the size it already had. #210's gate keeps both of its halves: repeated rebuilds *and* a
        # majority of continuations growing.
        "interrupted_turns": rebuilt,
        "interrupted_same_size_turns": interrupted_same_size,
        # Supporting numbers only: what a residency-sized turn cost per 1k characters when something
        # had interrupted it, against one that had not. NULL on either side means no rows of that
        # shape, which is not a rate of zero.
        "rebuild_ttft_ms_per_kchar": rebuild_rate,
        "continue_ttft_ms_per_kchar": continue_rate,
        "rebuild_over_continue": (
            round(rebuild_rate / continue_rate, 2)
            if rebuild_rate and continue_rate else None
        ),
    }


def _regime_state(bands: list[dict], prefix: dict) -> tuple[str, str | None]:
    """(verdict, evidence source) — the cached ratio first, prefix growth as the fallback (#210).

    The answer is a state, not the boolean it shipped as: §3's condition is "a large-prompt band
    that stays mostly uncached", and a boolean could only say yes or no, so a server whose large
    bands hold no evidence printed the same `no` as a server whose large prompts cache well — a
    reading of "the cache here holds up" for a server where nothing was measured.

    The maintainer's ordering of the two sources: where an engine reports reuse, its number is the
    better evidence and prefix growth never overrides it. Where it reports nothing, the router's own
    conversation telemetry decides instead, and the report says which of the two produced the verdict
    so a reader can tell an engine-reported fact from a router-derived one.

    Under the fallback, collapse needs *both* halves. #621 moved which rows the first half counts, not
    the test: a rebuild is a residency-sized return that had an interrupter, grown or not, because a
    return that came back at the size it left re-pays for its whole prefix. The second half is unchanged
    — most continuations still have to be growing. A prefix that grows without interruption means the
    cache held, and interruptions on a prefix nobody grows are a chain the engine may well be reusing.
    Neither half alone is the churn §3 describes, so neither alone triggers.
    """
    measured = [b for b in bands[_REGIME_BAND_START:]
                if b["rows"] >= _REGIME_MIN_ROWS and b["uncached_share"] is not None]
    if measured:
        verdict = (REGIME_SEEN
                   if any(b["uncached_share"] >= _REGIME_UNCACHED_SHARE for b in measured)
                   else REGIME_NOT_SEEN)
        return verdict, EVIDENCE_CACHED
    if prefix["continuations"] >= _REGIME_MIN_ROWS:
        collapse = (prefix["rebuilt_turns"] >= _PREFIX_MIN_REBUILTS
                    and (prefix["growth_share"] or 0.0) >= _PREFIX_GROWTH_SHARE)
        return (REGIME_SEEN if collapse else REGIME_NOT_SEEN), EVIDENCE_PREFIX
    return REGIME_UNMEASURED, None


def _shadow_view(rows: list[tuple]) -> dict:
    """The Phase-2b counterfactual: what residency windows would have done on this traffic.

    `added_delay_ms` is the **extra** wait a window would have imposed — the shadow hold minus
    the queue wait that request actually paid, floored at zero: a request that really waited
    that long proves the hold would have cost it nothing extra. Weighing it against `saved_ms`
    on the same rows is the enforce/no-enforce arithmetic Phase 3 needs, measured on live
    traffic rather than asserted in advance (§8 Phase-2 acceptance).
    """
    evaluated = [r for r in rows if r[_SH_EL] is not None]
    holds = [r for r in evaluated if r[_SH_EL]]
    hold_ms = saved_ms = added_ms = observed_ms = 0
    per_conv: dict[str, dict] = {}
    for r in holds:
        hold = r[_SH_HOLD] or 0
        saved = r[_SH_SAVED] or 0
        waited = r[_QUEUE] or 0
        hold_ms += hold
        saved_ms += saved
        observed_ms += waited
        added_ms += max(0, hold - waited)
        if r[_SH_INT]:
            entry = per_conv.setdefault(
                r[_SH_INT], {"interrupt_id": r[_SH_INT], "holds": 0, "saved_ms": 0}
            )
            entry["holds"] += 1
            entry["saved_ms"] += saved
    if not evaluated:
        verdict = "not-evaluated"  # shadow off, or this scope has no chat dispatches
    elif not holds:
        verdict = "no-holds"  # evaluated every dispatch: no conversation was worth protecting
    elif added_ms == 0:
        verdict = "worth-enforcing" if saved_ms else "no-holds"  # protection would be free
    elif saved_ms >= added_ms * _ENFORCE_RATIO:
        verdict = "worth-enforcing"
    else:
        verdict = "not-worth-enforcing"
    return {
        "evaluated_dispatches": len(evaluated),
        "holds": len(holds),
        "hold_ms": hold_ms,
        "saved_ms": saved_ms,
        "added_delay_ms": added_ms,
        "observed_queue_ms": observed_ms,
        "saved_over_added": round(saved_ms / added_ms, 2) if added_ms else None,
        "enforce_ratio": _ENFORCE_RATIO,
        "verdict": verdict,
        "top_protected": sorted(per_conv.values(), key=lambda d: d["saved_ms"], reverse=True)[:5],
    }


def _enforcement_view(rows: list[tuple]) -> dict:
    """What enforcement actually did on this machine (#439), as opposed to what the shadow above
    only predicted.

    A hold's cost here is the wait the caller *really* paid — the residency waits are measured, not
    modelled — which is the whole reason the acting path writes them. Since #532 split them one per ask,
    this view sums both (`_wait_paid`), and that is the reading this report has always had: a dispatch the
    fleet award moved owes seconds to two machines, and what this machine's A/B needs is the cost the
    caller carried. It is also the reason the two columns cannot be read as one here — the split is what
    lets a reader attribute each term to the box that priced it (`residency_asked_server_id`,
    `residency_reask_server_id`), which is #541's measurement, not this one. `declines` is the interesting
    half for an operator who switched a machine on and sees nothing happen: it counts the arrivals
    that were asked and admitted, by the rule that refused the hold, so "residency is on and holding
    nothing" reads as *the resident below the floor*, *over the row's context window*, *the grace or
    the ownership window already spent* (#441), *the cap already paid* or *refused on price* rather
    than as a switch that does not work. #465 named the first of those for what it measures: the count
    is of pairs whose resident conversation was too small to defend, not of callers whose own chains
    were, and a build older than #465 wrote it as `below-floor`.

    `evaluated` counts rows where a hold was possible to make at all — the global switch on and this
    server flagged — so a machine with enforcement off reports zero rather than a misleading zero.
    The two savings figures are kept apart for the same reason the ratio gate exists: `saved_ms` is
    what the waiting actually bought, `saved_declined_ms` is what the rule looked at and refused to
    pay for, and adding them would report a saving that never happened.
    """
    def _wait_paid(r: tuple) -> int | None:
        """The seconds this row's caller was held, from the two per-ask columns (#532's split).

        NULL only where neither ask was made; a term being NULL means that box was never asked, not that
        it owed nothing, so an ordinary single-ask row keeps its shape exactly and a moved row reports
        what it waited rather than only the first half of it.
        """
        if r[_RS_WAIT] is None and r[_RS_REASK] is None:
            return None
        return (r[_RS_WAIT] or 0) + (r[_RS_REASK] or 0)

    evaluated = [r for r in rows if _wait_paid(r) is not None]
    held = [r for r in evaluated if _wait_paid(r)]
    waits = [_wait_paid(r) or 0 for r in held]
    declines: dict[str, int] = {}
    for r in evaluated:
        if r[_RS_DECL]:
            declines[r[_RS_DECL]] = declines.get(r[_RS_DECL], 0) + 1
    return {
        "evaluated_dispatches": len(evaluated),
        "holds": len(held),
        "wait_ms": int(sum(waits)),
        "wait_p50_ms": int(median(waits)) if waits else 0,
        "wait_max_ms": int(max(waits)) if waits else 0,
        # Only the holds that happened. A price-declined row still carries the figure the rule
        # weighed (`residency_saved_ms` is what the hold *would* have bought), and folding that into
        # the total would let the line claim waiting bought savings it refused to spend for.
        "saved_ms": int(sum(r[_RS_SAVED] or 0 for r in held)),
        "saved_declined_ms": int(sum(r[_RS_SAVED] or 0 for r in evaluated
                                     if r[_RS_DECL] and not _wait_paid(r))),
        "declines": declines,
    }


def _int_mean(values: list[float]) -> int | None:
    """`_mean` rounded to whole milliseconds.

    The thrash report prints integers everywhere else (`saved_ms`, `added_wait_ms`, `wait_ms`), and a
    CLI line carrying `2666.7 ms` reads as a different kind of figure from the `4700 ms` beside it. The
    rounding is done here rather than in the render so the JSON and the text cannot disagree.
    """
    mean = _mean(values)
    return int(mean) if mean is not None else None


def _start_or_wait_view(rows: list[tuple]) -> dict:
    """The #475 trade on this machine, from both sides: what it paid to start, and what it declined to wait for.

    SPEC-Q2 (#314) sends a request to a machine that can begin it now in preference to one that already
    holds the model but is mid-turn, and it never asks what that preference costs. `warm_wait_*` is the
    pair of estimates #475 writes at each such admission, and this is the per-machine rollup of them —
    per machine because the balance question is per machine: a fleet that loses nothing on one box and
    pays a rebuild on another is not one number, and averaging them would be the first way to hide the
    finding the ticket exists to produce.

    Three things are kept apart, because folding any of them into the others manufactures a reading:
    the verdict counts (including `unpriced`, a trade whose rebuild could not be priced at all); the
    share taken **only over priced rows**, which is the ratio #475 asks to be printed; and inside the
    wait figures, the projections against #362's one-second floor. A `wait-cheaper` majority drawn
    mostly from floors is a majority of comparisons against the shortest wait the estimate may claim,
    so `reading` refuses to name a majority until `min_trades` priced rows exist.

    Nothing here changes an admission: `reading` is a description of what was recorded, and #475's
    balance half is a separate ruling that needs #438 and #397 to stop being estimates first.
    """
    traded = [r for r in rows if r[_WW_VERDICT] is not None]
    counts: dict[str, int] = dict.fromkeys(WARM_WAIT_VERDICTS, 0)
    for r in traded:
        counts[r[_WW_VERDICT]] = counts.get(r[_WW_VERDICT], 0) + 1
    priced = [r for r in traded if r[_WW_COST] is not None]
    measured = [r for r in traded if r[_WW_MEASURED]]
    floored = [r for r in traded if r[_WW_MEASURED] is False]
    share = round(counts[VERDICT_WAIT_CHEAPER] / len(priced), 3) if priced else None
    if not traded:
        reading = "not-measured"  # switch off, a build before #475, or the shape never happened here
    elif not priced:
        reading = "no-priced-trade"  # every trade was `unpriced`: nothing to compare the wait against
    elif len(priced) < _START_OR_WAIT_MIN_TRADES:
        reading = "too-few-trades"
    elif share > 0.5:
        reading = "waiting-cheaper-on-most"
    elif share < 0.5:
        reading = "starting-cheaper-on-most"
    else:
        reading = "even"
    return {
        "trades": len(traded),
        "verdicts": counts,
        "priced": len(priced),
        "unpriced": counts[VERDICT_UNPRICED],
        "wait_cheaper_share": share,
        "reading": reading,
        "min_trades": _START_OR_WAIT_MIN_TRADES,
        "drain_measured": len(measured),
        "drain_floor": len(floored),
        "mean_wait_ms": _int_mean([float(r[_WW_WAIT]) for r in traded if r[_WW_WAIT] is not None]),
        "mean_wait_ms_measured_drain": _int_mean(
            [float(r[_WW_WAIT]) for r in measured if r[_WW_WAIT] is not None]),
        "mean_cost_ms": _int_mean([float(r[_WW_COST]) for r in priced if r[_WW_COST] is not None]),
    }


def _passed_over_view(rows: list[tuple]) -> dict:
    """How often this machine was the warm box an admission sent a request past (#475).

    The other half of the same columns, read from the spared machine's side instead of the chosen one:
    `warm_wait_spared_server_id` names the box that already had the model resident and was passed over,
    so a machine can be busy serving and still be the box the fleet keeps not using. That is the shape
    #475's balance half has to be argued about — a machine whose warmth goes unused is where waiting
    would have been the cheap side — and it cannot be read from the per-machine rollup above, which
    groups rows by the machine that was *chosen*.

    `mean_wait_ms` here is what this box was projected to free up in those trades, so a reader can tell
    "passed over while genuinely busy" (a long projection) from "passed over while idle" (the floor):
    the second is the order working as intended, the first is the case the rule was never priced for.
    """
    spared = [r for r in rows if r[_WW_SPARED] is not None]
    measured = [r for r in spared if r[_WW_MEASURED]]
    return {
        "times": len(spared),
        "drain_measured": len(measured),
        "drain_floor": len(spared) - len(measured),
        "mean_wait_ms": _int_mean([float(r[_WW_WAIT]) for r in spared if r[_WW_WAIT] is not None]),
        "mean_wait_ms_measured_drain": _int_mean(
            [float(r[_WW_WAIT]) for r in measured if r[_WW_WAIT] is not None]),
    }


def _calibrate(interruptions: list[dict], served_identity_rows: list[tuple]) -> tuple[list[dict], int | None]:
    """Residency-floor sweep over the size ladder (§6: calibrated, never preset blind).

    Only interruptions with observed evidence (a positive `wasted_ms` on the return)
    enter the arithmetic; a return that shows no spike proves nothing worth protecting.
    `avoided_ms` is the re-prefill plus the model-swap window (#211) that a hold would have
    prevented, reported split as `reprefill_ms` / `swap_ms` so a reader can see which of the two
    is carrying a floor's case. `added_wait_ms` stays the drain-turn hold alone: holding does not
    buy the interrupter's load, it defers it, so the swap belongs on the avoided side only.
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
        reprefill = sum(ev["wasted_ms"] for ev in protected)
        swaps = sum(ev["swap_ms"] or 0 for ev in protected)
        avoided = reprefill + swaps
        added = sum(ev["turn_cost_ms"] for ev in protected)
        eligible = sum(1 for c in chars if c >= floor)
        calib.append({
            "floor_chars": floor,
            "eligible_share": round(eligible / len(chars), 3) if chars else None,
            "protected_events": len(protected),
            "avoided_ms": int(avoided),
            "reprefill_ms": int(reprefill),
            "swap_ms": int(swaps),
            "added_wait_ms": int(added),
            "ratio": round(avoided / added, 2) if added else None,
        })
    recommended = next(
        (c["floor_chars"] for c in calib
         if c["protected_events"] >= 1 and c["ratio"] is not None and c["ratio"] >= _ENFORCE_RATIO),
        None,
    )
    return calib, recommended


def _new_server(server_id: int | None, name: str | None) -> dict:
    """One server's rollup accumulator (created whether or not it has analysed pairs)."""
    return {
        "server_id": server_id, "server_name": name, "identity_rows": 0,
        "conversations": 0, "pairs": 0, "interruptions": 0, "evidenced_events": 0,
        "avoided_ms": 0, "added_wait_ms": 0, "swap_ms": 0, "gate_ms": 0,
        "single_model_mode": False, "cold_lat": [], "warm_lat": [],
        "cold_per_kchar": [], "rows": [], "engine_type": None,
    }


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
    served_identity = [r for r in identity_rows if _is_served(r[_ST], r[_ERRCLS])]
    # This is the list `_calibrate` reads the size ladder off. Under the old `status < 400` it held
    # status-0 rows whose chain the router had fingerprinted (#437 read one at 419,409 characters), so
    # a failed attempt raised the ceiling to a size no served request on that server reached, and the
    # sweep priced a floor rung the traffic never exercised.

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
        srv = rollup.setdefault(sid, _new_server(sid, names.get(sid)))
        srv["identity_rows"] += a["served_identity"]
        srv["conversations"] = max(srv["conversations"], a["conversations"])
        srv["pairs"] += 1
        srv["interruptions"] += len(a["interruptions"])
        for ev in a["interruptions"]:
            if ev["wasted_ms"]:
                srv["evidenced_events"] += 1
                # The swap half (#211) rides the same evidence gate: an event with no observed
                # re-prefill spike is not evidence at all, so its load window is not booked either.
                srv["avoided_ms"] += ev["wasted_ms"] + (ev["swap_ms"] or 0)
                srv["swap_ms"] += ev["swap_ms"] or 0
                if ev["turn_cost_ms"]:
                    srv["added_wait_ms"] += ev["turn_cost_ms"]
        if a["cold_avg_latency_ms"] is not None:
            srv["cold_lat"].append(a["cold_avg_latency_ms"])
        if a["warm_avg_latency_ms"] is not None:
            srv["warm_lat"].append(a["warm_avg_latency_ms"])
        if a["cold_prefill_ms_per_kchar"] is not None:
            srv["cold_per_kchar"].append(a["cold_prefill_ms_per_kchar"])
    for r in rows:
        sid = r[_SID]
        if sid is not None:
            # A server can have rows with no model_resolved (capability endpoints), so the
            # rollup entry is created here too, not only from the pair analyses above.
            srv = rollup.setdefault(sid, _new_server(sid, names.get(sid)))
            srv["rows"].append(r)
            if r[_SINGLE]:
                srv["single_model_mode"] = True
            if r[_ENGINE]:
                # The engine family this server was fingerprinted as (#84/#85), printed as a label so
                # a fleet mixing oMLX and LM Studio reads as mixed rather than silently averaged
                # (#210). It explains *why* the evidence source is what it is: the cached count is an
                # engine-and-door fact, so a llama.cpp-family host answering Chat Completions is the
                # server where this label and `prefix-growth` appear together.
                srv["engine_type"] = r[_ENGINE]
            if r[_GATE] is not None:
                # Every load window this server paid in the window, conversation or no conversation
                # (#211). This is the number B13 could not reach from the ledger at all, and it is
                # deliberately wider than `swap_ms`: only the loads that interrupted a conversation
                # are attributed to thrash, while this is what the gate actually cost the server.
                srv["gate_ms"] += r[_GATE]
    # #475: the same rows grouped from the other side. A trade is recorded on the row of the machine the
    # admission *chose*, but it names a second machine — the warm one it passed over — and that machine
    # is a different server from the group its own rows fall in. Indexing by the spared id is what makes
    # "which boxes the fleet keeps not using" answerable per machine.
    spared_rows: dict[int, list[tuple]] = defaultdict(list)
    for r in rows:
        if r[_WW_SPARED] is not None:
            spared_rows[r[_WW_SPARED]].append(r)

    calibration, recommended_floor = _calibrate(
        [ev for a in analyses.values() for ev in a["interruptions"]], served_identity
    )

    servers: list[dict] = []
    for sid, srv in rollup.items():
        cold_avg = _mean(srv["cold_lat"]) if srv["cold_lat"] else None
        warm_avg = _mean(srv["warm_lat"]) if srv["warm_lat"] else None
        bands = _size_bands(srv["rows"])
        prefix = _prefix_evidence(srv["rows"])
        regime, evidence = _regime_state(bands, prefix)
        ratio = round(srv["avoided_ms"] / srv["added_wait_ms"], 2) if srv["added_wait_ms"] else None
        if srv["avoided_ms"] >= 1000 and ratio is not None and ratio >= _ENFORCE_RATIO:
            verdict = "enforce-candidate"
        elif srv["interruptions"]:
            verdict = "do-not-enforce"
        else:
            verdict = "no-contention"
        shadow = _shadow_view(srv["rows"])
        # The Phase-3 recommendation: the mined history says whether interleaving *has been*
        # expensive, the shadow says what enforcing *would have* cost and saved on this same
        # traffic. Enforcement is ready only where both agree — one alone is a reason to keep
        # measuring, not to change an admission decision (§8 Phase-2 acceptance).
        if shadow["verdict"] == "worth-enforcing" and verdict == "enforce-candidate":
            recommendation = "enforce-ready"
        elif shadow["verdict"] == "worth-enforcing":
            recommendation = "shadow-candidate-history-quiet"
        elif shadow["verdict"] == "not-worth-enforcing":
            recommendation = "do-not-enforce"
        elif shadow["verdict"] == "no-holds":
            recommendation = "no-eligible-conversations"
        else:
            recommendation = "shadow-not-evaluated"
        servers.append({
            "server_id": sid, "server_name": srv["server_name"],
            "identity_rows": srv["identity_rows"], "conversations": srv["conversations"],
            "pairs": srv["pairs"], "interruptions": srv["interruptions"],
            "evidenced_events": srv["evidenced_events"],
            "avoided_ms": int(srv["avoided_ms"]), "added_wait_ms": int(srv["added_wait_ms"]),
            # The avoided half split into what a hold would have saved (#211): the re-prefill it
            # would have prevented, and the load window the returning row measured. `gate_ms` is
            # wider still — every load this server paid, threaded or not.
            "reprefill_ms": int(srv["avoided_ms"] - srv["swap_ms"]),
            "swap_ms": int(srv["swap_ms"]), "gate_ms": int(srv["gate_ms"]),
            "single_model_mode": srv["single_model_mode"],
            "avoided_over_added": ratio,
            "cold_avg_latency_ms": cold_avg, "warm_avg_latency_ms": warm_avg,
            "thrash_multiplier": round(cold_avg / warm_avg, 2) if cold_avg and warm_avg else None,
            "cold_prefill_ms_per_kchar": round(median(srv["cold_per_kchar"]), 1) if srv["cold_per_kchar"] else None,
            "size_bands": bands,
            "thrash_regime": regime,
            # Which of the two evidence paths decided it (#210), so an engine-reported fact and a
            # router-derived one are not the same line to a reader. NULL when nothing decided.
            "thrash_regime_evidence": evidence,
            "prefix_growth": prefix,
            # A label, not a grouping: the verdict is still computed per server as Phase 3 intends.
            "engine_type": srv["engine_type"],
            "verdict": verdict,
            "shadow": shadow,
            # #439: the acting half on this machine — holds actually taken, the wait callers really
            # paid for them, and the rules that declined a hold where one was considered. Sits beside
            # `shadow` so an A/B on one server reads as one line: predicted against measured.
            "enforcement": _enforcement_view(srv["rows"]),
            # #475: the start-now / wait-for-warm trade, this machine on both sides of it. `start_or_wait`
            # is where it was the machine that got the request; `passed_over` is where it was the warm box
            # the fleet sent the request past. The two are separate keys because they are separate claims:
            # one says what this machine paid for a start, the other says how much of its warmth went
            # unused, and a reader has to be able to hold them against each other on the same card.
            "start_or_wait": _start_or_wait_view(srv["rows"]),
            "passed_over": _passed_over_view(spared_rows.get(sid, [])),
            "recommendation": recommendation,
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
            "Thrash with re-prefill and model-swap waste observed; residency becomes cost-justified "
            f"at a floor of {recommended_floor} canonical characters. Per-server verdicts below decide "
            "enforcement server by server (§3: only devastating-size conversations may hold the engine)."
        )
    else:
        verdict = (
            "Conversations contend, but no size floor makes re-prefill and model-swap waste beat the "
            "hold wait — the interruptions are not devastating. Do not enforce yet; keep measuring."
        )

    # The shadow layer is what turns "thrash looks expensive" into "enforcement would have paid
    # here": it replays the same traffic through the window rule and prices the hold against the
    # queue waits those requests really paid (§8 Phase-2 acceptance).
    shadow = _shadow_view(rows)
    # #439: and this is what enforcement *did* on the same traffic, which is the number a switch
    # decision should rest on rather than the counterfactual. Same rows, same window, so the two
    # lines differ only in whether the rule was consulted before dispatching or replayed after.
    enforcement = _enforcement_view(rows)
    # #475: SPEC-Q2's blind spot priced over the whole scope, so the fleet-level ratio the ticket asks
    # to be printed is reachable from this offline miner as well as from the panel and the guard. The
    # per-server keys above are where the split lives; this one is the headline.
    start_or_wait = _start_or_wait_view(rows)
    enforced_names = [str(s["server_name"] or s["server_id"]) for s in servers
                      if s["enforcement"]["evaluated_dispatches"]]
    ready = [str(s["server_name"] or s["server_id"]) for s in servers
             if s["recommendation"] == "enforce-ready"]
    if shadow["verdict"] == "not-evaluated":
        verdict += (
            " Shadow residency is off, so the counterfactual is unmeasured: turn"
            " `conv_shadow_enabled` on to see what enforcement would have cost and saved on live"
            " traffic before enabling it (§8 Phase 2)."
        )
    else:
        verdict += (
            f" Shadow mode evaluated {shadow['evaluated_dispatches']} dispatches and would have held"
            f" the engine {shadow['holds']} times: {shadow['saved_ms']} ms of re-prefill avoided"
            f" against {shadow['added_delay_ms']} ms of extra wait beyond what those requests"
            " already queued for. "
            + (f"Enforce-ready: {', '.join(ready)}." if ready
               else "No server is enforce-ready yet — enforcement needs history and shadow to agree.")
        )

    if enforcement["evaluated_dispatches"]:
        # The acting half stated in the same breath as the counterfactual, because that comparison is
        # the whole point of #439: what the rule predicted, against what it cost on this traffic.
        verdict += (
            f" Enforcement (#439) was consulted on {enforcement['evaluated_dispatches']} dispatches"
            f" on {', '.join(enforced_names)} and held {enforcement['holds']} times:"
            f" {enforcement['wait_ms']} ms of real waiting bought {enforcement['saved_ms']} ms of"
            " warm prefix. Compare that against the shadow above — predicted savings against paid"
            " waits on the same window is the A/B this was built to answer."
        )

    return {
        "window_start": since.isoformat(),
        "overview": {
            "rows": len(rows),
            "identity_rows": len(identity_rows),
            "served_identity_rows": len(served_identity),
            "conversations": len({r[_CONV] for r in identity_rows}),
            "servers": len([s for s in rollup if s is not None]),
            # What the ledger could not say at all before #211: the seconds this scope spent carrying
            # engines through model loads, and the part of that an interrupted conversation caused.
            # B13's `2080ti` p50 residual (5.8 s) is exactly this pair of numbers, read per request.
            "warm_gate_ms": sum(int(r[_GATE] or 0) for r in rows),
            "swap_ms_on_interruptions": sum(int(s["swap_ms"]) for s in servers),
        },
        "verdict": verdict,
        "recommended_floor_chars": recommended_floor,
        "enforce_ratio": _ENFORCE_RATIO,
        "floor_calibration": calibration,
        "shadow": shadow,
        # #475: SPEC-Q2's blind spot priced over this scope. Printed even when `trades` is 0, because a
        # fleet that never had to make the choice and a build predating the instrument are different
        # facts, and a missing key could not tell them apart (#66).
        "start_or_wait": start_or_wait,
        # #439: the acting half, alongside the counterfactual. Empty-ish (`evaluated_dispatches: 0`)
        # until a server has `residency_enabled` on and the fleet switch is on — which is the state
        # every deployment is in today, so this key costs nothing and answers the question "has
        # enforcement actually run anywhere yet?" without a separate query.
        "enforcement": {**enforcement, "servers": enforced_names},
        "servers": servers,
        "pairs": by_model,
    }
