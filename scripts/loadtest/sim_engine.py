"""Simulated inference engine: residency, switch cost, prefill, eviction, refusal (#370).

``fake_engine`` (#166) answers every advertised model instantly and holds them all at once. That is
the right shape for measuring throughput and priority, and the wrong shape for everything the
routing tickets need: #363's ~5 req/min ceiling on a single-model machine, #333's swap cooldown,
#344's eviction trade, #368's eviction counts and #312's drain hint all describe a machine that can
hold one thing at a time, pays seconds to change its mind, and refuses when it is full. The hardware
fleet is final at 5 slots, so those properties cannot be measured by asking the real boxes harder.

This fork adds these properties and nothing else, and it reuses ``fake_engine``'s own echo, token and
SSE helpers rather than reimplementing them — the difference between the two fixtures is timing, not
wire shape. What it models:

1. **Residency with a switch cost.** Each ``--models`` entry carries a load time
   (``llama-7b:load-ms=4000``). A request for a model that is not resident pays it; ``--resident 1``
   makes the engine drop its previous model to take the new one, which is `single_model_mode`'s
   shape. ``GET /engine/stats`` reports the resident set, the switch count and the eviction count, so
   a test asserts the churn rather than inferring it from wall clock.
2. **Prefill proportional to prompt size.** ``--prefill-ms-per-1k-tokens`` on top of ``--latency-ms``,
   so a 10 000-token prompt is slower than a 10-token one and the ledger's ``prompt_tokens`` becomes
   a variable instead of decoration.
3. **KV-cache warmth and eviction.** A second request on a resident model within ``--cache-ttl-s``
   pays ``--cache-hit-ms`` instead of its full prefill; the KV bytes served requests leave behind are
   counted against ``--cache-mb``, and going over that budget evicts models, so their next request
   pays the load time again.
4. **Capacity and refusals.** ``--max-concurrent`` refuses with the router's own 503 shape
   (``rate_limit_error`` / ``code: "queue_full"``) and a ``Retry-After`` drained from the holds the
   engine is already carrying — #362's reasoning, on the engine's side of the wire. The load client
   honours both headers (``--retry-after-max``, ``--failfast-after``), so a repro built on this engine
   behaves correctly by construction.
5. **A fleet in one process.** ``--fleet fleet.toml`` starts N engines with different profiles from
   one command, so a queue or priority scenario is a spec file rather than four shell lines.
6. **A load that fails.** ``--load-fail-rate`` makes an attempt to bring a non-resident model up
   spend its load window and then answer 500, leaving the model not resident — the only shape the
   router records as a load failure (#312's memory, #384's A4). The window is paid, not skipped: an
   *instant* 5xx is the signature of an engine mid-swap (#181), and #312 deliberately remembers
   nothing from one, so a fixture that refused at once would look like it tested the path while
   populating nothing.
7. **Numbers from a real box.** ``calibration = "calibration.json"`` in a fleet spec — or
   ``--calibration`` on one engine — replaces the authored cost of a *load*, of *generation* and of
   *prefill* with what the router's own ledger measured for that machine and model (#411). A quantity
   the window never measured stays at its authored constant and is **named** on stdout, because the
   failure this closes — answering a tuning question with an invented number — is only half-closed if
   the invented half stays silent. The machine's engine kind is named too (#899): these three quantities
   are the costs of a machine that brings weights into memory, and the ledger has rows for machines that
   are not one — a relay's time-to-first-token is not a prefill rate. Whether such a calibration may be
   applied at all is ruled: #900 option A (comment 29355) says yes, from any machine — the flagging below
   is the response, and there is no kind-based refusal to add.
8. **Three cost tiers (#898).** ``cost_tier = "plausible"`` in a fleet spec — or ``--cost-tier`` on one
   engine — scales the modelled *load*, *prefill* and *generation* costs of whatever the profile says,
   **after** calibration, so a calibrated box can be asked to be somebody else's silicon, or one where a
   swap costs nothing. #411 gave the simulator one fleet: the measured one; this is the axis that lets a
   routing answer be tested for surviving a fleet that is not ours. The tier is named in the start-up
   header and in ``GET /engine/stats``, so a report says which fleet it simulated.

Run it exactly like the echo fixture::

    python -m scripts.loadtest.sim_engine --port 8111 --models llama-7b:load-ms=4000 --resident 1
    python -m scripts.loadtest.sim_engine --fleet fleet.toml
    python -m scripts.loadtest.sim_engine --fleet fleet.toml --cost-tier impossible

Register each instance in direct mode, and set the router's ``max_concurrent`` *below* the engine's
own cap unless the point of the run is precisely the engine's refusal (#312's backoff): with the
router's cap lower, it is the router's scheduler that refuses, which is the normal case.
"""
from __future__ import annotations

import argparse
import asyncio
import math
import random
import time
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .fake_engine import (
    OpenAIError,
    _choices,
    _completion_text,
    _parse,
    _prompt_text,
    _stream,
    _tokens,
    _usage,
)

# A rough KV-cache footprint per prompt token. Only its order of magnitude matters: the byte budget
# is what decides when a model is pushed out, and a real 7B box holds a few hundred MB of cache for
# a resident conversation.
KV_BYTES_PER_TOKEN = 512

# Width of the vector `POST /v1/embeddings` answers with (#655). Fixed rather than configured on
# purpose: nothing a run measures depends on its value, and a knob here would invite someone to tune
# a number that only has to be stable and non-zero. What matters is that every vector this engine
# answers has the **same** length — `client._extract_embeddings` fails a payload whose dimensions are
# ragged, and it is right to, because that is what a broken engine looks like.
EMBEDDING_DIM = 64


def _vector(index: int) -> list[float]:
    """A stable, cheap stand-in embedding: every value in [-1, 1), the same for the same index.

    Deliberately not random. A fixture whose vectors changed run to run would make any future test
    that compares two embeddings measure the fixture instead of the thing under test, and there is
    nothing to gain from entropy here — no one scores these vectors.
    """
    return [
        math.sin((index + 1) * (k + 1) * 0.37) * 0.5 for k in range(EMBEDDING_DIM)
    ]

# Ceiling on a refusal's Retry-After, mirroring the router's own patience (#362: a hint longer than
# the queue wait timeout is an instruction to give up rather than a wait).
DEFAULT_RETRY_AFTER_CAP_S = 60

# Floor on what a failed load spends before refusing, above the router's `warm_instant_failure_ms`
# (150 ms default). #312 deliberately does not remember a fast 5xx as a load failure — it is the
# signature of an engine mid-swap (#181), and only a failure that spent real time is a struggling
# engine. A fixture that refused instantly would therefore populate nothing at all, so the knob
# cannot be allowed to: the floor is what makes `model_load_failed` reachable at any `--load-ms`.
MIN_LOAD_FAIL_MS = 200.0

# --------------------------------------------------------------------------- cost tiers (#898)
# #411 gave the simulator one fleet — the measured one — and the maintainer's 2026-12-11 feedback asked
# for three: "Real figures. Fake figures. Impossibly fast figures." The gap is not percentile
# granularity. Calibration deliberately overwrites the authored zeros with real seconds, so today two
# questions cannot be asked of a calibrated engine at all:
#
#   * *is this decision a rule, or a coincidence of the silicon we happen to own?* #490 measured a box
#     fifteen times slower ranking first, and #492 ruled that throughput outranks latency at any gap —
#     both readings are one machine's, and the only way to tell a rule from an accident of our hardware
#     is to move the costs and see which decisions move with them.
#   * *what does this rule say when the cost it prices disappears?* #466's hold price, #355's hand-over
#     yield, #381's lease ceiling and SPEC-M1's lease are all stated against a cost. A rule that still
#     holds when a swap is free is a rule about ordering; one that dissolves there was never about the
#     pair, it was about the cost. Saying which is which is a measurement, and today it cannot be made.
#
# One axis, applied to whatever the profile says *after* calibration, per engine, so a fleet spec can
# hold a measured box and a hypothetical one at the same time and the contrast is the measurement.
COST_TIER_MEASURED = "measured"      # what #411 produced: the figures, unscaled
COST_TIER_PLAUSIBLE = "plausible"    # a different vendor's box: every modelled cost bigger
COST_TIER_IMPOSSIBLE = "impossible"  # the boundary: every modelled cost gone
COST_TIERS = (COST_TIER_MEASURED, COST_TIER_PLAUSIBLE, COST_TIER_IMPOSSIBLE)

# A plausible box: swaps, prefill and generation all cost four times what ours do. The factor is not a
# measurement — nothing in this repo measures a hypothetical machine — so it is written down in one
# place for a maintainer who wants a different one. The ticket's value is the axis, not the constant;
# what matters is that the same factor moves all three costs, so a decision that survives it is not
# surviving a re-scaling of one quantity while the others stand still.
#
# `decode_ms_per_token` is a duration *per token*, so a factor of 4 here means four times slower, not
# four times faster.
PLAUSIBLE_FACTOR = 4.0
# A plausible box does not bring a weight it does not have into memory in a few hundred milliseconds.
# The floor is what makes the tier mean "seconds-scale swap" rather than "same box, slightly worse".
PLAUSIBLE_LOAD_FLOOR_MS = 4000.0


class LoadFailed(Exception):
    """A cold load this machine could not complete (#384's A4).

    Internal to the fixture: `Engine.plan` raises it, and `_prepare` is the only handler, turning it
    into the engine's 500 *after* the load window has actually been paid. It does not carry an HTTP
    shape because the machine's answer is an OpenAI envelope the router's probe reads as a failure,
    and the wall clock it spent is what decides whether #312 remembers it at all.
    """

    def __init__(self, spent_ms: float) -> None:
        self.spent_ms = spent_ms


@dataclass(frozen=True)
class Profile:
    """One engine's behaviour. Frozen so a fleet's engines are fixed at start and comparable after."""

    name: str
    models: dict[str, float]
    resident: int = 0  # 0 = unlimited; 1 = single_model_mode's shape
    latency_ms: float = 0.0
    jitter_ms: float = 0.0
    prefill_ms_per_1k: float = 0.0
    cache_ttl_s: float = 0.0  # 0 = a resident model's KV never goes cold
    cache_mb: float = 0.0  # 0 = no byte budget, so no pressure eviction
    cache_hit_ms: float = 0.0
    max_concurrent: int = 0  # 0 = unlimited capacity
    retry_after_cap_s: int = DEFAULT_RETRY_AFTER_CAP_S
    stream_chunk_ms: float = 0.0
    streaming: bool = True
    max_echo_tokens: int = 2048
    kv_bytes_per_token: int = KV_BYTES_PER_TOKEN
    load_fail_rate: float = 0.0  # probability a cold load fails (#384's A4)
    # #411: what a real machine measured, overriding the authored figures above. The two by-model
    # maps exist because a box's load time, prefill rate and generation rate are all per (machine,
    # model); an engine-level override would let one calibrated weight set the price of every other.
    # A model absent from a map answers with the engine-level figure, which is what an authored fleet
    # spec means for all its models. `calibration_source` names where the numbers came from so a
    # report can say "measured on box-anon over 7d" instead of "the numbers in the file".
    decode_ms_per_token: float = 0.0
    prefill_ms_per_1k_by_model: dict[str, float] = field(default_factory=dict)
    decode_ms_per_token_by_model: dict[str, float] = field(default_factory=dict)
    calibration_source: str = ""
    # #899: the engine family of the machine `calibration_source` names, from that machine's own record.
    # It is not decoration. A sidecar's three quantities are the costs of a machine that brings weights
    # into memory, and a relay (kind `openai`, or `llm_router` — another buncha.ai instance) has rows that are
    # honest and mean something else: its `prefill_ms` is the endpoint's time-to-first-token, and dividing
    # that by a token count is not a prefill rate. The field is where a run says whose figures it is
    # reasoning over; #900 ruled such an engine may be built (option A, 29355) — the field informs the
    # reader, it blocks nothing. None means the
    # calibration said nothing — an unfingerprinted machine, or an in-process fixture with no kind.
    calibration_engine_type: str | None = None
    # #930: whether that machine's warm gate can run at all, in one phrase. `warm_gate_ms` is stamped only
    # under `if ch.server.single_model_mode …` (proxy/router.py:4963), so on a machine without the flag a
    # load window cannot exist there — and a model load has no column of its own, so it arrives inside
    # `ttft_ms` → `prefill_ms` and the prefill figure is a load wearing a prefill unit (#928). Said beside
    # the kind, or "UNMEASURED load on this machine" reads as "its loads are cheap" when it means "this
    # ledger cannot see loads". The phrase also names the flag's provenance (#255): an on-by-inference
    # flag is an earlier verdict standing, because inference never turns it off.
    calibration_gate: str = ""
    # What calibration did and did not do, in lines a run prints. A figure that stayed authored is not
    # a failure — a machine nobody has watched loading has no measured load time (#411) — but it has to
    # be visible, or a tuning answer rests on an invented number that looks like a measured one.
    calibration_notes: tuple[str, ...] = ()
    # #898: which cost tier these figures were scaled to, always one of `COST_TIERS`. `measured` is not a
    # claim that anything was measured — it is the absence of the axis; whether the numbers came from the
    # ledger or from a keyboard is `calibration_source` beside it. The two together are what a run report
    # has to name, or "the sim says X" stops being comparable with another run.
    cost_tier: str = COST_TIER_MEASURED


def parse_models(spec: str, default_load_ms: float = 0.0) -> dict[str, float]:
    """``"a,b:load-ms=4000"`` -> ``{"a": 0.0, "b": 4000.0}``.

    A bare name pays `default_load_ms` (``--load-ms``), which makes a fleet of equally-sized models
    one short flag instead of a list; the per-entry form is for a machine whose models really do cost
    different amounts to load. An attribute nobody recognises is an error rather than a typo that
    silently loads instantly.
    """
    out: dict[str, float] = {}
    for entry in spec.split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, _, rest = entry.partition(":")
        load_ms = default_load_ms
        if rest:
            for pair in rest.split(":"):
                key, _, value = pair.partition("=")
                if key.strip() == "load-ms":
                    load_ms = float(value)
                elif key.strip():
                    raise ValueError(f"unknown model attribute {key.strip()!r} in {entry!r}")
        out[name.strip()] = load_ms
    if not out:
        raise ValueError("--models must name at least one model")
    return out


@dataclass
class _Model:
    """One advertised model on this machine: resident or not, warm or cold, and what it costs."""

    load_ms: float
    resident: bool = False
    loaded_at: float | None = None
    last_use: float | None = None
    cache_bytes: int = 0
    uses: int = 0
    loads: int = 0


@dataclass
class Engine:
    """The machine's state: one instance per engine, one engine per port.

    Everything here is a counter a test or a report can read. The router's decisions about warming,
    swapping and evicting are only verifiable against the *engine's* side of the churn, and wall
    clock alone cannot tell a 4 s load from a queue wait — which is the whole reason this fixture
    exists (#370) rather than a smaller `--latency-ms`.
    """

    profile: Profile
    models: dict[str, _Model] = field(default_factory=dict)
    in_flight: int = 0
    holds: dict[int, tuple[float, float]] = field(default_factory=dict)  # token -> (admitted, est ms)
    requests: int = 0
    refusals: int = 0
    loads: int = 0  # every time a model had to be brought in — the switch count #363 measures
    swaps: int = 0  # models pushed out to make room for one (#333's cooldown counts these)
    evictions: int = 0  # models pushed out by KV byte pressure (#344's trade)
    load_failures: int = 0  # cold loads that never came up (#312's memory, #384's A4)
    expiries: int = 0
    mean_hold_ms: float | None = None
    _next_token: int = 0

    def __post_init__(self) -> None:
        self.models = {name: _Model(load_ms=ms) for name, ms in self.profile.models.items()}

    # ---------------------------------------------------------------- residency
    @property
    def resident_models(self) -> list[str]:
        return [name for name, m in self.models.items() if m.resident]

    @property
    def cache_enabled(self) -> bool:
        """Warmth is a feature you opt into: with neither a TTL nor a byte budget this engine is the
        plain echo fixture again, and every request pays its full prefill (#370 keeps #166's shape
        available rather than making warmth the default)."""
        return self.profile.cache_ttl_s > 0 or self.profile.cache_mb > 0

    def cache_bytes(self) -> int:
        return sum(m.cache_bytes for m in self.models.values() if m.resident)

    def _expire_caches(self, now: float) -> None:
        """Drop KV bytes older than the TTL. Cold KV and cold weights are different things: expiring
        a cache costs the next request its prefill, while an eviction costs it the load time."""
        ttl = self.profile.cache_ttl_s
        if ttl <= 0:
            return
        for m in self.models.values():
            if m.cache_bytes and m.last_use is not None and now - m.last_use > ttl:
                m.cache_bytes = 0
                self.expiries += 1

    def _push_out(self, now: float, keep: str, *, for_capacity: bool) -> int:
        """Push resident models out, least-recently-used first; return how many.

        Two reasons, counted apart because the router prices them apart (#370): making room for a
        model being loaded is a **swap** (#333's cooldown, #363's churn), while KV byte pressure
        pushing one out is an **eviction** (#344's trade, #368's report). A run that conflated them
        could not tell #368 a true eviction count.

        `keep` is the model this request is answering: a machine does not spend the cache of the
        conversation it is serving to make room for it. When that model alone exceeds the byte
        budget the budget is simply not satisfiable and it is kept anyway — a box configured too
        small is the measurement, not a bug to hide from.
        """
        budget = int(self.profile.cache_mb * 1_048_576) if not for_capacity else 0
        room_for = self.profile.resident if for_capacity else 0
        pushed = 0
        while True:
            over_bytes = budget > 0 and self.cache_bytes() > budget
            over_slots = room_for > 0 and len(self.resident_models) >= room_for
            if not (over_bytes or over_slots):
                return pushed
            candidates = sorted(
                ((name, m) for name, m in self.models.items()
                 if m.resident and name != keep),
                key=lambda pair: pair[1].last_use or pair[1].loaded_at or 0.0,
            )
            if not candidates:
                return pushed
            _, victim = candidates[0]
            victim.resident = False
            victim.cache_bytes = 0
            victim.loaded_at = None
            pushed += 1
            if for_capacity:
                self.swaps += 1
            else:
                self.evictions += 1

    def plan(self, model: str, prompt_tokens: int, now: float) -> tuple[float, bool]:
        """What this request costs the machine, mutating the residency it changes.

        Returns ``(cost_ms, warm)``. Loading a non-resident model costs its ``load-ms`` and, when the
        resident set is at its cap, pushes out the least-recently-used model to make room: that pair
        is the switch #333 counts and #344 prices. A warm model pays ``cache_hit_ms`` instead of its
        prefill — the reduced prefill #165 reads off a row's `cached_tokens`.

        A load may fail instead (`load_fail_rate`), which raises before anything is mutated: an
        attempt that never brought a model up did not load it, and did not make room for it either.
        """
        self._expire_caches(now)
        state = self.models[model]
        cost_ms = 0.0
        if not state.resident:
            if self.profile.load_fail_rate > 0 and random.random() < self.profile.load_fail_rate:
                self.load_failures += 1
                raise LoadFailed(max(state.load_ms, MIN_LOAD_FAIL_MS))
            if self.profile.resident:
                self._push_out(now, keep=model, for_capacity=True)
            cost_ms += state.load_ms
            state.resident = True
            state.loaded_at = now
            state.cache_bytes = 0
            state.loads += 1
            self.loads += 1
        warm = (
            self.cache_enabled
            and state.cache_bytes > 0
            and state.last_use is not None
            and (self.profile.cache_ttl_s <= 0 or now - state.last_use <= self.profile.cache_ttl_s)
        )
        cost_ms += (
            self.profile.cache_hit_ms if warm
            else prompt_tokens / 1000.0 * self.profile.prefill_ms_per_1k_by_model.get(
                model, self.profile.prefill_ms_per_1k)
        )
        self._push_out(now, keep=model, for_capacity=False)
        return cost_ms, warm

    # ---------------------------------------------------------------- capacity
    def admit(self, now: float) -> int:
        """Take a slot and return its token, or refuse in the router's own shape.

        The refusal is the router's ``queue_full`` envelope rather than an engine-family error
        because the point is what the *caller* does with it: the load client reads `code` and
        `Retry-After` exactly as it does against real hardware (--retry-after-max, --failfast-after),
        so #312's backoff and #32's failure window can be exercised without a fleet (#370).

        The hint is the soonest a slot may open, from the holds this engine already carries — the
        same two facts `queue_full_retry_after` reads (#362), on the engine's side instead of the
        router's. A machine carrying nothing has nothing to say, so it keeps the 1-second floor
        rather than guessing (#66).
        """
        cap = self.profile.max_concurrent
        if cap and self.in_flight >= cap:
            self.refusals += 1
            raise OpenAIError(
                503,
                f"{self.profile.name} is at its {cap}-request cap; retry shortly",
                "rate_limit_error",
                code="queue_full",
                headers={"retry-after": str(self.retry_after_s(now))},
            )
        self._next_token += 1
        self.holds[self._next_token] = (now, 0.0)
        self.in_flight += 1
        self.requests += 1
        return self._next_token

    def price(self, token: int, total_ms: float) -> None:
        """Record how long this request will hold the slot, which is what a later hint drains from."""
        started, _ = self.holds[token]
        self.holds[token] = (started, total_ms)

    def release(self, token: int, now: float) -> None:
        """End this request's slot and fold its real duration into the engine's mean hold."""
        started, _ = self.holds.pop(token, (now, 0.0))
        held_ms = max(0.0, (now - started) * 1000.0)
        self.in_flight = max(0, self.in_flight - 1)
        # An EWMA, so one slow model does not permanently inflate the hint after it has drained.
        self.mean_hold_ms = held_ms if self.mean_hold_ms is None else 0.7 * self.mean_hold_ms + 0.3 * held_ms

    def retry_after_s(self, now: float) -> int:
        """Seconds until the earliest hold on this engine may end, floored at 1 and capped."""
        if not self.holds:
            return 1
        remaining = [max(0.0, est - (now - started) * 1000.0) for started, est in self.holds.values()]
        if not any(remaining):  # every estimate already spent: the next drain is the honest answer
            return 1
        seconds = max(1, math.ceil(min(remaining) / 1000.0))
        return min(seconds, max(1, self.profile.retry_after_cap_s))

    # ---------------------------------------------------------------- accounting
    def finish(self, model: str, prompt_tokens: int, warm: bool, now: float) -> None:
        """Record the KV this served request leaves behind, and let it press on the budget.

        With neither a TTL nor a byte budget this engine models no cache at all, so it records none:
        bytes nobody can hit and nothing can evict would only make `cache_mb_used` claim a cache the
        machine does not have (#66's absent-is-not-a-value, applied to the fixture's own counters).
        """
        state = self.models[model]
        state.uses += 1
        state.last_use = now
        if not self.cache_enabled:
            state.cache_bytes = 0
            return
        grown = prompt_tokens * self.profile.kv_bytes_per_token
        # A warm turn reuses its prefix and adds this turn's KV on top; a cold one rebuilds from
        # nothing, which is exactly the bytes the next request can hit.
        state.cache_bytes = state.cache_bytes + grown if warm else grown
        self._push_out(now, keep=model, for_capacity=False)

    def stats(self, now: float) -> dict[str, Any]:
        """What this machine is doing now, in figures a test can assert on."""
        return {
            "name": self.profile.name,
            # #898: which fleet this machine is pretending to be. A `/engine/stats` reader that cannot see
            # the tier cannot tell a measured box from a hypothetical one, and the two are not comparable.
            "cost_tier": self.profile.cost_tier,
            "calibration_source": self.profile.calibration_source,
            # #899: and what kind of machine that was. `openai` or `llm_router` says the load window and
            # prefill rate below are not what their names say, which a reader has to be able to see without
            # re-reading the sidecar.
            "calibration_engine_type": self.profile.calibration_engine_type,
            # #930: and whether that machine's warm gate can run. An empty load column on such a machine
            # is not "its loads are cheap" — the ledger cannot see loads there at all.
            "calibration_gate": self.profile.calibration_gate,
            "resident": self.resident_models,
            "resident_limit": self.profile.resident,
            "models": {
                name: {
                    "resident": m.resident,
                    "load_ms": m.load_ms,
                    "loads": m.loads,
                    "uses": m.uses,
                    "cache_bytes": m.cache_bytes,
                }
                for name, m in self.models.items()
            },
            "loads": self.loads,
            "swaps": self.swaps,
            "evictions": self.evictions,
            "load_failures": self.load_failures,
            "cache_expiries": self.expiries,
            "cache_mb_used": round(self.cache_bytes() / 1_048_576, 3),
            "cache_mb_limit": self.profile.cache_mb,
            "requests": self.requests,
            "refusals": self.refusals,
            "in_flight": self.in_flight,
            "max_concurrent": self.profile.max_concurrent,
            "mean_hold_ms": round(self.mean_hold_ms, 1) if self.mean_hold_ms is not None else None,
            "retry_after_s": self.retry_after_s(now),
        }


def build_app(profile: Profile) -> FastAPI:
    """One engine's ASGI app. A fresh app and a fresh `Engine` per profile, so a fleet shares nothing."""
    app = FastAPI(title=f"sim-engine-{profile.name}", docs_url=None, redoc_url=None)
    engine = Engine(profile=profile)
    app.state.engine = engine

    @app.exception_handler(OpenAIError)
    async def _error(_: Request, exc: OpenAIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"message": exc.message, "type": exc.type_, "param": None, "code": exc.code}},
            headers=exc.headers,
        )

    async def _prepare(request: Request, *, completion_style: bool) -> tuple[str, str, int, int, float, int]:
        """Validate, take a slot, pay this machine's cost, and return the echo with its counts.

        The slot's token comes back with it: a stream must release it when the *stream* ends, not
        when the handler returns, or the engine's capacity would lie about what is on it.
        """
        body = await _parse(request)
        model = str(body.get("model") or "")
        if model not in engine.models:
            raise OpenAIError(404, f"model {model!r} is not served by this engine", "model_not_found")
        if body.get("stream") and not profile.streaming:
            raise OpenAIError(400, "streaming is disabled on this engine (--no-stream)",
                              "invalid_request_error")
        prompt = _prompt_text(body, completion_style=completion_style)
        prompt_tokens = _tokens(prompt)
        requested_max = body.get("max_completion_tokens", body.get("max_tokens"))
        requested_max = int(requested_max) if isinstance(requested_max, (int, float)) else None
        content = _completion_text(model, prompt, requested_max, profile.max_echo_tokens)

        token = engine.admit(time.monotonic())
        try:
            cost_ms, warm = engine.plan(model, prompt_tokens, time.monotonic())
        except LoadFailed as exc:
            # The machine spent the window trying and then said no, so the window is paid here
            # rather than answered instantly: #312 reads an instant 5xx as an engine mid-swap (#181)
            # and remembers nothing, which would make this knob silently useless. The slot is held
            # across it — a load that fails occupies the machine exactly as one that succeeds does.
            await asyncio.sleep(exc.spent_ms / 1000.0)
            engine.release(token, time.monotonic())
            raise OpenAIError(500, f"{profile.name} failed to load model {model!r}",
                              "server_error") from exc
        ctok = _tokens(content)
        # Generation is per output token, not per request, whenever a real box's ledger has said so
        # (#411): `latency_ms` alone makes a 20-token reply and a 2 000-token reply occupy the machine
        # for the same window, which is precisely the quantity #363's ceiling and #381's lease are
        # measured against. It defaults to 0, so an authored fleet behaves exactly as before.
        decode_ms = profile.latency_ms + ctok * profile.decode_ms_per_token_by_model.get(
            model, profile.decode_ms_per_token
        ) + (random.uniform(0, profile.jitter_ms) if profile.jitter_ms else 0.0)
        # A stream holds its slot for the whole turn, so the chunk pace is part of the hold a later
        # refusal drains from — the same reason --stream-chunk-ms exists in the echo fixture.
        total_ms = cost_ms + decode_ms + ctok * profile.stream_chunk_ms
        engine.price(token, total_ms)
        if cost_ms + decode_ms > 0:
            await asyncio.sleep((cost_ms + decode_ms) / 1000.0)
        engine.finish(model, prompt_tokens, warm, time.monotonic())
        return model, content, prompt_tokens, ctok, profile.stream_chunk_ms, token

    @app.get("/v1/models")
    async def models() -> dict:  # the router's health + discovery shape (§11)
        now = int(time.time())
        return {
            "object": "list",
            "data": [
                {"id": name, "object": "model", "created": now, "owned_by": f"loadtest-{profile.name}"}
                for name in engine.models
            ],
        }

    @app.get("/engine/stats")
    async def stats() -> dict:
        """The engine's side of the churn: resident models, switches, evictions, capacity."""
        return engine.stats(time.monotonic())

    def _streaming(model: str, content: str, ptok: int, ctok: int, *, completion_style: bool,
                   body: dict, chunk_ms: float, token: int) -> StreamingResponse:
        """Reuse the echo's SSE generator, and release the slot only when the stream ends."""
        inner = _stream(model, content, ptok, ctok, completion_style=completion_style, body=body,
                        chunk_ms=chunk_ms)

        async def with_release():
            try:
                async for chunk in inner.body_iterator:
                    yield chunk
            finally:
                engine.release(token, time.monotonic())

        return StreamingResponse(with_release(), media_type="text/event-stream")

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await _parse(request)  # parsed again in _prepare — cheap, keeps validation order identical
        if body.get("stream"):
            model, content, ptok, ctok, chunk_ms, token = await _prepare(request, completion_style=False)
            return _streaming(model, content, ptok, ctok, completion_style=False, body=body,
                              chunk_ms=chunk_ms, token=token)
        model, content, ptok, ctok, _, token = await _prepare(request, completion_style=False)
        engine.release(token, time.monotonic())
        choices = _choices(body, lambda i: {
            "index": i, "logprobs": None, "finish_reason": "stop",
            "message": {"role": "assistant", "content": content},
        })
        return {"id": f"chatcmpl-{profile.name}", "object": "chat.completion",
                "created": int(time.time()), "model": model, "choices": choices,
                "usage": _usage(ptok, ctok)}

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        """The embedding door (#655), whose only real job is to give a fleet a **second family**.

        Why a route nobody measures is worth having: `proxy._model_family` labels a turn from its
        request path, and the scheduler's drain-point preference (#154) only arms when the head of
        the queue is a *different* family from the one the machine just served. A fixture with only
        chat doors therefore has one family in every fleet, at every seed, in every shape — and the
        shadow verdict that reports that preference (`affinity`) is not measuring zero, it is
        reporting a branch that cannot be entered. Three passes of #384's Part A produced every other
        verdict and never this one for exactly this reason.

        The cost is a prefill and nothing else. `plan` runs so residency, swapping, the load-failure
        window and KV pressure all behave as they do for chat — a model that must be brought up to
        embed costs the same 4 s it costs to answer, and that is the point — but there are no output
        tokens, so `decode_ms_per_token` is deliberately not applied: an engine charged per token it
        never generated would make embedding picks look like slow chat and corrupt the latency EWMA a
        later run measures against. `latency_ms` still applies as the fixed cost of the turn.

        One vector per input item (`input` may be a string or a list), all the same width. The
        request's own token count comes back as `prompt_tokens` with completion tokens zero, so a
        ledger row for an embedding attempt cannot be mistaken for a generated reply.
        """
        body = await _parse(request)
        model = str(body.get("model") or "")
        if model not in engine.models:
            raise OpenAIError(404, f"model {model!r} is not served by this engine", "model_not_found")
        if body.get("stream"):
            # The load client never asks (#113's embeddings stream guard), and an engine that
            # silently accepted it would answer 200 with no SSE form to answer in.
            raise OpenAIError(400, "embeddings have no streamed form", "invalid_request_error")
        raw = body.get("input")
        items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, list) else []
        items = [str(i) for i in items if str(i)]
        if not items:
            raise OpenAIError(400, "`input` must be a non-empty string or list", "invalid_request_error")

        counts = [_tokens(item) for item in items]
        prompt_tokens = sum(counts)
        token = engine.admit(time.monotonic())  # the same slot, so max_concurrent refuses here too
        try:
            cost_ms, warm = engine.plan(model, prompt_tokens, time.monotonic())
        except LoadFailed as exc:
            # Identical to the chat path's handling, and it has to be: #312's memory is populated
            # from a refusal that *spent* its load window, so an embedding that refused instantly
            # would exercise a door the router then remembers nothing about.
            await asyncio.sleep(exc.spent_ms / 1000.0)
            engine.release(token, time.monotonic())
            raise OpenAIError(500, f"{profile.name} failed to load model {model!r}",
                              "server_error") from exc
        hold_ms = cost_ms + profile.latency_ms + (
            random.uniform(0, profile.jitter_ms) if profile.jitter_ms else 0.0)
        engine.price(token, hold_ms)
        if hold_ms > 0:
            await asyncio.sleep(hold_ms / 1000.0)
        engine.finish(model, prompt_tokens, warm, time.monotonic())
        engine.release(token, time.monotonic())
        return {
            "object": "list",
            "data": [
                {"object": "embedding", "index": i, "embedding": _vector(i), "dimensions": EMBEDDING_DIM}
                for i in range(len(items))
            ],
            "model": model,
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 0, "total_tokens": prompt_tokens},
        }

    @app.post("/v1/completions")
    async def completions(request: Request):
        body = await _parse(request)
        if body.get("stream"):
            model, content, ptok, ctok, chunk_ms, token = await _prepare(request, completion_style=True)
            return _streaming(model, content, ptok, ctok, completion_style=True, body=body,
                              chunk_ms=chunk_ms, token=token)
        model, content, ptok, ctok, _, token = await _prepare(request, completion_style=True)
        engine.release(token, time.monotonic())
        choices = _choices(body, lambda i: {
            "index": i, "logprobs": None, "finish_reason": "stop", "text": content})
        return {"id": f"cmpl-{profile.name}", "object": "text_completion",
                "created": int(time.time()), "model": model, "choices": choices,
                "usage": _usage(ptok, ctok)}

    return app


# --------------------------------------------------------------------------- the fleet spec
_SPEC_KEYS = frozenset({
    "name", "models", "resident", "latency_ms", "jitter_ms", "prefill_ms_per_1k", "cache_ttl_s",
    "cache_mb", "cache_hit_ms", "max_concurrent", "retry_after_cap_s", "stream_chunk_ms",
    "streaming", "max_echo_tokens", "kv_bytes_per_token", "load_fail_rate",
    # #411: a sidecar written by `scripts.loadtest.calibration`, the ledger machine it describes when
    # that differs from the engine's own name, and which percentile of the load window to pay.
    "calibration", "calibration_machine", "calibration_percentile",
    # #898: `measured` (the figures as they stand), `plausible` (a different vendor's box) or
    # `impossible` (costs removed). Applied after calibration, and named in the start-up header.
    "cost_tier",
})


def apply_calibration(
    profile: Profile, measured: dict[str, dict[str, Any]], *,
    machine: str | None = None, percentile: str = "p50",
) -> tuple[Profile, tuple[str, ...]]:
    """Copy a real box's measured timings onto an authored Profile (#411).

    `measured` is what `scripts.loadtest.calibration.load` returns: ``{machine: {model:
    MeasuredModel}}``. Each figure is applied where it exists and left authored where it does not,
    with the decision recorded line by line in the returned notes — a simulation that silently
    swapped an invented number back in for a missing measurement is the failure this ticket exists
    to close, so the notes are printed, not logged.

    Only the three quantities #411 names move: the load window (which is the whole subject of #381's
    ceiling and #355's hand-over price), the prefill rate, and the generation rate. Cache behaviour,
    capacity and failure rates stay authored, because no ledger column measures them.
    """
    machine = machine or profile.name
    models = measured.get(machine)
    if not models:
        known = ", ".join(sorted(measured)) or "(none)"
        raise ValueError(
            f"calibration has no machine {machine!r}; it has {known}. Name it with "
            f"`calibration_machine`, or re-read the ledger with `--server {machine}`."
        )

    loads: dict[str, float] = {}
    prefill: dict[str, float] = {}
    decode: dict[str, float] = {}
    notes: list[str] = []
    for name, authored_load in profile.models.items():
        entry = models.get(name)
        if entry is None:
            notes.append(f"{name}: no measured rows on {machine} — load {authored_load:.0f} ms, "
                         f"prefill and decode authored")
            continue
        swap = entry.swap_ms(percentile)
        if swap is None:
            notes.append(f"{name}: UNMEASURED load on {machine} — keeping authored "
                         f"{authored_load:.0f} ms")
        else:
            loads[name] = swap
            notes.append(f"{name}: load {swap:.0f} ms from {machine} {percentile} "
                         f"(n={entry.swap_samples})")
        if entry.prefill_ms_per_1k_p50 is not None:
            prefill[name] = entry.prefill_ms_per_1k_p50
            if entry.prefill_prompt_token_samples:
                # #928 E: the denominator was the whole prompt because this engine reports no cached count,
                # so a silent cache hit is charged as work. The figure is usable and it reads slow, and a
                # run that prices a hand-over should know which of the two it is holding.
                notes.append(f"{name}: prefill {entry.prefill_ms_per_1k_p50:.0f} ms/1k on {machine} over "
                             f"the **whole prompt** ({entry.prefill_prompt_token_samples} of "
                             f"{entry.prefill_samples} rows), because that engine reports no cached count "
                             f"(#486) — a silent cache hit reads as work")
        else:
            if entry.prefill_gateless_rows:
                # #928 D: rows existed and were refused, so this is not a window too short.
                notes.append(f"{name}: UNMEASURED prefill on {machine} — {entry.prefill_gateless_rows} "
                             f"row(s) refused: this machine has no warm gate, so its time-to-first-token "
                             f"may be a model load with nowhere else to be recorded (#928 D). Keeping "
                             f"authored {profile.prefill_ms_per_1k:.0f} ms/1k")
            else:
                notes.append(f"{name}: UNMEASURED prefill on {machine} — keeping authored "
                             f"{profile.prefill_ms_per_1k:.0f} ms/1k")
        if entry.decode_ms_per_token_p50 is not None:
            decode[name] = entry.decode_ms_per_token_p50
        else:
            notes.append(f"{name}: UNMEASURED generation on {machine} — keeping authored "
                         f"{profile.latency_ms:.0f} ms flat")

    source = f"{machine} via {percentile}"
    # Whose figures these are (#899). Three quantities describe a machine that brings weights into memory,
    # and the ledger has rows for machines that are not one, so the kind is said here rather than assumed:
    # a relay's `prefill_ms` divided by its tokens is not a prefill rate, and its `warm_gate_ms` is not a
    # load. This is the whole response: #900 ruled warn, not refuse (option A, 29355).
    engine_type = _machine_engine_type(models)
    single_model_mode, single_model_inferred = _machine_gate(models)
    from .calibration import (  # one source for the fact, restated nowhere
        NON_LOADING_ENGINE_KINDS,
        ServerFact,
    )
    if engine_type in NON_LOADING_ENGINE_KINDS:
        notes.append(f"engine kind {engine_type} on {machine}: that is not a box the router watches "
                     f"loading weights — a load window or a prefill rate read from its rows prices a "
                     f"cost this machine never pays")
    elif engine_type is None:
        notes.append(f"engine kind unknown on {machine}: nothing in the calibration says this machine "
                     f"loads weights, so its load window and prefill rate are unverified")
    # #930: the kind says what the machine is; this says what its ledger can contain. `warm_gate_ms` is
    # stamped only under `if ch.server.single_model_mode …` (proxy/router.py:4963), so the flag decides
    # whether an UNMEASURED load here is "the window held no load" (read longer), "this ledger cannot see
    # loads" (read a different machine), or "the server was not in the read" (read with a token that can).
    if single_model_mode is False:
        notes.append(f"warm gate off on {machine}: no load window can exist in its rows, so an "
                     f"UNMEASURED load here is not its loads being cheap, and a model load has no column "
                     f"of its own — it sits inside `ttft_ms`, so #928 D refuses its prefill rows rather "
                     f"than pricing a load as a prefill rate")
    elif single_model_mode is None:
        notes.append(f"warm gate state unknown on {machine}: nothing in the calibration says a model load "
                     f"is visible in its rows, so its load window is unverified and #928 D refused its "
                     f"prefill rows rather than assume one (#930)")
    elif single_model_inferred:
        notes.append(f"warm gate on {machine} by inference rather than by anybody's word (#255): "
                     f"inference never turns it off, so this is an earlier verdict standing")
    return replace(
        profile,
        models={**profile.models, **loads},
        prefill_ms_per_1k_by_model={**profile.prefill_ms_per_1k_by_model, **prefill},
        decode_ms_per_token_by_model={**profile.decode_ms_per_token_by_model, **decode},
        calibration_source=source,
        calibration_engine_type=engine_type,
        calibration_gate=ServerFact(engine_type=engine_type, single_model_mode=single_model_mode,
                                    single_model_inferred=single_model_inferred).gate(),
    ), tuple(notes)


def _machine_gate(models: dict[str, Any]) -> tuple[bool | None, bool | None]:
    """The warm-gate flag and its provenance #930's sidecar recorded for this machine.

    `sidecar_doc` stamps both onto every pair on a machine, so the first pair answers, and a machine absent
    from the servers read carries None for both — which this reports as unknown and never as off (#66).
    Same `getattr` reason as `_machine_engine_type`: in-process fixtures here name neither field.
    """
    for entry in models.values():
        flag = getattr(entry, "single_model_mode", None)
        if flag is not None:
            return flag, getattr(entry, "single_model_inferred", None)
    return None, None


def _machine_engine_type(models: dict[str, Any]) -> str | None:
    """The engine kind #899's sidecar recorded for this machine, or None when it recorded nothing.

    Every pair on a machine carries the same kind — `sidecar_doc` stamps it onto all of them — so the
    first one answers. Read with `getattr` because `apply_calibration` also takes in-process fixtures in
    these tests, and a fixture that names no kind is not a claim that a real machine was fingerprinted as
    nothing.
    """
    for entry in models.values():
        kind = getattr(entry, "engine_type", None)
        if kind is not None:
            return kind
    return None


def _scale_cost(value: float, factor: float, floor_ms: float = 0.0) -> float:
    """Scale one modelled cost, and leave an unmodelled one unmodelled.

    The zero rule is what keeps the tiers evidence rather than dials. A cost of 0 here means "this
    engine does not model that cost at all", and the tier must not hand it a value of its own:
    `impossible`'s zero in particular would otherwise make "nobody has ever watched this box load" and
    "this box loads instantly" the same number, which is the confusion #66 and #411 exist to prevent.
    """
    if value <= 0:
        return value
    scaled = value * factor
    return max(scaled, floor_ms) if floor_ms > 0 else scaled


def apply_cost_tier(profile: Profile, tier: str | None) -> tuple[Profile, tuple[str, ...]]:
    """Scale one engine's modelled costs to a tier (#898), and say what was applied.

    Applied to whatever the profile holds, and *after* #411's calibration, which is the only order that
    reaches the two shapes the tiers exist for: a plausible box is the **measured** box moved rather
    than a hand-written stand-in for it, and an impossible box is the measured box with its costs taken
    out — `--load-ms 0 --latency-ms 0` cannot produce that shape on its own, because calibration writes
    real seconds over both of them.

    What moves, together: each model's load window, the prefill rate (engine-level and per model), a
    warm turn's reduced prefill, the fixed per-turn latency, the per-token generation rate (engine-level
    and per model), and the per-chunk stream pacing, since that occupies the slot like any other cost.

    What does not move: capacity, cache TTL and byte budget, and load-failure rates. `max_concurrent` is
    something the router is *told* about rather than a cost the engine pays, and a tier that resized it
    would be answering a cost question on a machine with different capacity — a different box entirely,
    which is the fleet spec's job to say.
    """
    name = (tier or COST_TIER_MEASURED).strip().lower()
    if name not in COST_TIERS:
        raise ValueError(f"unknown cost tier {tier!r}; want one of {', '.join(COST_TIERS)}")
    if name == COST_TIER_MEASURED:
        return profile, ()

    factor = 0.0 if name == COST_TIER_IMPOSSIBLE else PLAUSIBLE_FACTOR
    floor = PLAUSIBLE_LOAD_FLOOR_MS if name == COST_TIER_PLAUSIBLE else 0.0
    scaled = replace(
        profile,
        cost_tier=name,
        models={model: _scale_cost(ms, factor, floor) for model, ms in profile.models.items()},
        prefill_ms_per_1k=_scale_cost(profile.prefill_ms_per_1k, factor),
        prefill_ms_per_1k_by_model={
            model: _scale_cost(rate, factor)
            for model, rate in profile.prefill_ms_per_1k_by_model.items()
        },
        cache_hit_ms=_scale_cost(profile.cache_hit_ms, factor),
        latency_ms=_scale_cost(profile.latency_ms, factor),
        decode_ms_per_token=_scale_cost(profile.decode_ms_per_token, factor),
        decode_ms_per_token_by_model={
            model: _scale_cost(rate, factor)
            for model, rate in profile.decode_ms_per_token_by_model.items()
        },
        stream_chunk_ms=_scale_cost(profile.stream_chunk_ms, factor),
    )
    if name == COST_TIER_IMPOSSIBLE:
        note = ("cost tier impossible: every modelled load, prefill, generation and chunk-pacing cost "
                "set to zero; capacity, cache budget and load-failure rates untouched")
    else:
        note = (f"cost tier plausible: load ×{factor:g} (floor {floor:.0f} ms), prefill "
                f"×{factor:g}, generation ×{factor:g} — more milliseconds per token, so slower, not "
                "faster; capacity and cache budget untouched")
    return scaled, (note,)


def _profile_from(spec: dict[str, Any], defaults: dict[str, Any], index: int) -> tuple[Profile, int]:
    """One ``[[engine]]`` table, over ``[defaults]``, into a Profile and the port it listens on."""
    merged = {**defaults, **spec}
    unknown = set(merged) - _SPEC_KEYS - {"port"}
    if unknown:
        raise ValueError(f"unknown engine keys in fleet spec: {', '.join(sorted(unknown))}")
    models = merged.get("models", "")
    profile_models = parse_models(models) if isinstance(models, str) else _models_from_list(models)
    port = int(merged.get("port") or 0)
    if not port:
        raise ValueError(f"fleet spec engine {index} needs a `port`")
    profile = Profile(
        name=str(merged.get("name") or f"engine-{index}"),
        models=profile_models,
        resident=int(merged.get("resident", 0)),
        latency_ms=float(merged.get("latency_ms", 0.0)),
        jitter_ms=float(merged.get("jitter_ms", 0.0)),
        prefill_ms_per_1k=float(merged.get("prefill_ms_per_1k", 0.0)),
        cache_ttl_s=float(merged.get("cache_ttl_s", 0.0)),
        cache_mb=float(merged.get("cache_mb", 0.0)),
        cache_hit_ms=float(merged.get("cache_hit_ms", 0.0)),
        max_concurrent=int(merged.get("max_concurrent", 0)),
        retry_after_cap_s=int(merged.get("retry_after_cap_s", DEFAULT_RETRY_AFTER_CAP_S)),
        stream_chunk_ms=float(merged.get("stream_chunk_ms", 0.0)),
        streaming=bool(merged.get("streaming", True)),
        max_echo_tokens=int(merged.get("max_echo_tokens", 2048)),
        kv_bytes_per_token=int(merged.get("kv_bytes_per_token", KV_BYTES_PER_TOKEN)),
        load_fail_rate=float(merged.get("load_fail_rate", 0.0)),
    )
    notes: list[str] = []
    if merged.get("calibration"):
        profile, calibration_notes = apply_calibration(
            profile, _sidecar(str(merged["calibration"])),
            machine=str(merged.get("calibration_machine") or "") or None,
            percentile=str(merged.get("calibration_percentile", "p50")),
        )
        notes.extend(calibration_notes)
    # #898 after #411, never before: a tier scaled onto authored constants would answer a question
    # about a hypothetical box with a stand-in, while the header still said the figures were measured.
    profile, tier_notes = apply_cost_tier(profile, str(merged.get("cost_tier", "")))
    return replace(profile, calibration_notes=(*notes, *tier_notes)), port


def _sidecar(path: str) -> dict[str, dict[str, Any]]:
    """Read a #411 calibration sidecar once per process, so a fleet of engines shares the figures."""
    from .calibration import load

    if path not in _SIDECAR_CACHE:
        _SIDECAR_CACHE[path] = load(Path(path))
    return _SIDECAR_CACHE[path]


_SIDECAR_CACHE: dict[str, dict[str, dict[str, Any]]] = {}


def _models_from_list(models: list[Any]) -> dict[str, float]:
    """A spec list of ``"name"`` or ``"name:load-ms=4000"`` entries, merged so nothing is lost."""
    out: dict[str, float] = {}
    for entry in models:
        out.update(parse_models(str(entry)))
    if not out:
        raise ValueError("fleet spec needs at least one model")
    return out


def parse_fleet(path: Path, default_tier: str = "") -> list[tuple[Profile, int]]:
    """Read a fleet spec: ``[defaults]`` plus one ``[[engine]]`` per simulated machine.

    `default_tier` is the command line's ``--cost-tier``, folded in *below* the spec: an engine that
    names its own tier keeps it, because a fleet holding one measured box and one hypothetical box at the
    same time is the contrast the tiers are for, and a flag that overwrote that would answer a different
    question than the spec file asked.
    """
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    defaults = dict(data.get("defaults") or {})
    if default_tier and not defaults.get("cost_tier"):
        defaults["cost_tier"] = default_tier
    engines = data.get("engine") or []
    if not engines:
        raise ValueError(f"{path} has no [[engine]] entries")
    return [_profile_from(dict(engine), defaults, i + 1) for i, engine in enumerate(engines)]


def provenance_line(profile: Profile) -> str:
    """The one line a start-up print says about where an engine's numbers came from.

    An engine that says nothing about provenance was written by hand end to end; one that names a
    calibration and then lists UNMEASURED quantities is priced from the ledger for some of its behaviour
    and from a constant for the rest; a tier name (#898) tells a reader the figures they are about to
    reason over are not this fleet's at all; and the engine kind (#899) says whether the machine the
    figures came from loads weights at all, and the warm-gate phrase (#930) says whether that machine's
    ledger can show a model load or whether its loads are hiding inside `ttft_ms` and its prefill rate may
    be one of them. All five are things a report has to say, so they are said together, in one function a
    test can reach without starting a server.
    """
    origin = (f"calibrated from {profile.calibration_source}" if profile.calibration_source
              else "authored constants throughout (no `calibration` in the fleet spec)")
    if profile.calibration_source:
        origin += f" (engine kind {profile.calibration_engine_type or 'unknown'}, " \
                  f"{profile.calibration_gate or 'warm gate unknown'})"
    return f"{profile.name}: {origin}, cost tier {profile.cost_tier}"


async def _serve_all(fleet: list[tuple[Profile, int]], host: str) -> None:
    """Every engine on its own port, in one process and one event loop (#370's fifth property)."""
    import uvicorn

    servers = [
        uvicorn.Server(uvicorn.Config(build_app(profile), host=host, port=port, log_level="warning"))
        for profile, port in fleet
    ]
    shapes = ", ".join(
        f"{profile.name}:{port} ({len(profile.models)} models, resident={profile.resident or 'all'})"
        for profile, port in fleet
    )
    print(f"sim-engine fleet on {len(fleet)} ports: {shapes}", flush=True)
    for profile, _port in fleet:
        print(f"  {provenance_line(profile)}", flush=True)
        for note in profile.calibration_notes:
            print(f"    {note}", flush=True)
    await asyncio.gather(*(server.serve() for server in servers))


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Simulated inference engine with residency, prefill, eviction and refusal (#370)."
    )
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=None, help="required unless --fleet is given")
    ap.add_argument("--fleet", help="TOML spec: [defaults] plus one [[engine]] per machine")
    ap.add_argument("--name", default="sim")
    ap.add_argument("--models", default="sim-echo",
                    help="ids, each optionally with a load time: a:load-ms=4000,b")
    ap.add_argument("--load-ms", type=float, default=0.0, help="load time for a model without load-ms")
    ap.add_argument("--resident", type=int, default=0,
                    help="how many models stay loaded (1 = single_model_mode, 0 = unlimited)")
    ap.add_argument("--latency-ms", type=float, default=0.0, help="decode time per request")
    ap.add_argument("--jitter-ms", type=float, default=0.0)
    ap.add_argument("--prefill-ms-per-1k-tokens", type=float, default=0.0)
    ap.add_argument("--cache-ttl-s", type=float, default=0.0,
                    help="0 = a resident model's KV never goes cold")
    ap.add_argument("--cache-mb", type=float, default=0.0,
                    help="KV byte budget; exceeding it evicts the least-recently-used model")
    ap.add_argument("--cache-hit-ms", type=float, default=0.0, help="what a warm turn pays")
    ap.add_argument("--max-concurrent", type=int, default=0,
                    help="0 = unlimited; at the cap the engine refuses 503 queue_full")
    ap.add_argument("--retry-after-cap-s", type=int, default=DEFAULT_RETRY_AFTER_CAP_S)
    ap.add_argument("--stream-chunk-ms", type=float, default=0.0)
    ap.add_argument("--max-echo-tokens", type=int, default=2048)
    ap.add_argument("--load-fail-rate", type=float, default=0.0,
                    help="probability a cold load fails with a slow 5xx (0.0-1.0); "
                         "reaches warmth's #312 load-failure memory and model_load_failed")
    ap.add_argument("--no-stream", action="store_true", help="refuse stream:true with a 400")
    # #411: measured load window, generation rate and prefill rate, read from a running router's own
    # ledger by `python -m scripts.loadtest.calibration`. What the window never measured stays at the
    # authored flag above it, and the run prints which is which.
    ap.add_argument("--calibration", help="calibration sidecar from scripts.loadtest.calibration")
    ap.add_argument("--calibration-machine",
                    help="which machine in the sidecar this engine imitates (default: --name)")
    ap.add_argument("--calibration-percentile", default="p50", choices=("p50", "p90"),
                    help="which load window to pay: p50 is the box's median, p90 the tail a lease "
                         "has to survive (#381)")
    # #898: the same axis a fleet spec carries, so a one-off run can ask "what if this were somebody
    # else's silicon", or "what if a swap cost nothing", without editing a file. On a `--fleet` run it is
    # only what an engine left unsaid: a spec that names its own tiers keeps them.
    ap.add_argument("--cost-tier", default="", choices=COST_TIERS,
                    help="measured (the figures as they stand), plausible (load, prefill and generation "
                         "×4 with a 4 s swap floor) or impossible (those costs removed)")
    args = ap.parse_args()

    if args.fleet:
        asyncio.run(_serve_all(parse_fleet(Path(args.fleet), args.cost_tier), args.host))
        return
    if args.port is None:
        ap.error("--port is required unless --fleet is given")
    profile = Profile(
        name=args.name,
        models=parse_models(args.models, args.load_ms),
        resident=args.resident,
        latency_ms=args.latency_ms,
        jitter_ms=args.jitter_ms,
        prefill_ms_per_1k=args.prefill_ms_per_1k_tokens,
        cache_ttl_s=args.cache_ttl_s,
        cache_mb=args.cache_mb,
        cache_hit_ms=args.cache_hit_ms,
        max_concurrent=args.max_concurrent,
        retry_after_cap_s=args.retry_after_cap_s,
        stream_chunk_ms=args.stream_chunk_ms,
        streaming=not args.no_stream,
        max_echo_tokens=args.max_echo_tokens,
        load_fail_rate=args.load_fail_rate,
    )
    notes: list[str] = []
    if args.calibration:
        profile, calibration_notes = apply_calibration(
            profile, _sidecar(args.calibration),
            machine=args.calibration_machine or None,
            percentile=args.calibration_percentile,
        )
        notes.extend(calibration_notes)
    profile, tier_notes = apply_cost_tier(profile, args.cost_tier)
    notes.extend(tier_notes)
    if profile.calibration_source or profile.cost_tier != COST_TIER_MEASURED:
        # The same sentence a fleet run prints (see `_serve_all`). One engine started on its own is how
        # most calibration files get used, so it gets the same provenance, kind and gate included
        # (#899, #930).
        print(provenance_line(profile), flush=True)
        for note in notes:
            print(f"  {note}", flush=True)
    import uvicorn

    uvicorn.run(build_app(profile), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
