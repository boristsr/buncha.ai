"""Virtual-model resolution (§6.5).

A profile is an ordered pool of concrete models; the strategy picks which candidate
to try first:
  any             → least-loaded (server, model) in the pool
  preferred_order → first available entry in pool order (the owner's ranking; renamed from
                    `best` in #988)
  fastest         → highest EWMA tokens/sec in the pool
  custom          → pool order (custom ranking is a future extension — §15)

An optional per-model cost acts as a tie-breaker for `any`/`fastest`. The capability tier and
warmth come first inside `any`/`fastest` (§6.9, #519); `preferred_order` preserves the owner's
explicit order, which eligibility has already put in capability order.

`any` and `fastest` rank a machine the router is currently avoiding behind every candidate it is not
(#556): one inside #32's offline-backoff window, opened by the health cycle, or tripped by its own
run of engine-side failures, which the health cycle does not always see. `preferred_order` and
`custom` step over the same machines (#557) — an owner orders the machines that can answer, and does not volunteer an
attempt to one the router has stopped believing in — and otherwise return the pool untouched.
"""
from __future__ import annotations

from ..models import ModelStatus, Server, ServerModel, VirtualStrategy
from ..proxy.eligibility import capability_penalty
from ..proxy.protocols import OPENAI
from ..proxy.requirements import Requirements
from .metrics import metrics_registry
from .reachability import unreachable
from .scheduler import scheduler_registry

_WARM_TIER = {ModelStatus.ready: 0, ModelStatus.loading: 1, ModelStatus.unloaded: 2}


def _cost(sm: ServerModel) -> float:
    return (sm.cost_in_per_mtok or 0.0) + (sm.cost_out_per_mtok or 0.0)


def _reachable(server: Server) -> int:
    """0 for a machine the router is still willing to rank normally, 1 for one it is avoiding.

    #556 is the case this settles: a tunnel machine whose engine stopped answering kept its cached
    `ready` verdict and kept freeing its slot in a tenth of a second, so `any` — "least-loaded
    first" — ranked it *first* on every request, and each request spent one of its two dispatch
    attempts learning what the health cycle already knew. Nothing in the rest of the key can say
    "not answering": headroom measures slots, warmth measures a stored verdict, throughput measures
    a pre-outage EWMA. This is the one term that reads a reachability fact, and it reads the facts the
    router wrote itself — `routing/reachability.py` for what the two are and why they are not
    startability's `refused`.

    Ahead of the warm tier on purpose. A warm claim about a machine that is not answering is a claim
    about a machine that cannot honour it, and #556's 150 failures all carried
    `model_status=ready`: the tier that was supposed to separate the corpse from the healthy boxes
    did not, because the corpse's row still said resident. The capability tier stays ahead of this
    one — that is a hard fact about the endpoint surface, and eligibility has already ordered the
    pool by it. Every strategy reads this term: #557 ruled that `preferred_order`/`custom` step over an avoided
    machine too, and it is the only term they add, so the owner's ranking decides everywhere else.
    """
    return 1 if unreachable(server) else 0


def _headroom_ratio(server: Server, model: str = "") -> float:
    """Free slots as a ratio, with nothing credited to a machine the router is avoiding (#556 option B).

    The gating half of the same fact as `_reachable`. A dead engine frees its slot in a tenth of a
    second, so headroom on the corpse read 1.0 — *the emptiest machine in the pool* — while the healthy
    boxes were saturated behind a one-slot engine. `any` never notices, because `_reachable` already
    sorted it last; `scoring.py`'s weighted load term does, and so does any future reader of this
    function. Crediting free slots to a machine that is failing attempts is the measurement error the
    ordering would only paper over, so the measurement stops agreeing with the ordering here too.
    """
    if unreachable(server):
        return 0.0
    sched = scheduler_registry.peek(server.id)
    if sched is None:
        return 1.0
    # #98: same gate as scoring — busy on another model, no headroom for this candidate.
    gated = sched.single_model_mode and sched.active_by_model and model not in sched.active_by_model
    # #697: no ceiling reads as always-room (1.0); the gate above still answers for it.
    if sched.unlimited:
        return 0.0 if gated else 1.0
    free = max(0, sched.max_concurrent - sched.active)
    if gated:
        free = 0
    return free / sched.max_concurrent


def _tps(server: Server) -> float:
    rt = metrics_registry.peek(server.id)
    return rt.ewma_tps if rt is not None and rt.ewma_tps is not None else -1.0


def order_pool(
    candidates: list[tuple[Server, ServerModel]], strategy: VirtualStrategy,
    requirements: Requirements | None = None, protocol: str = OPENAI,
) -> list[tuple[Server, ServerModel]]:
    """Order a pool of concrete candidates by the profile's resolution strategy.

    `requirements` and `protocol` (#519) carry §6.9's capability tier through the strategies
    that re-sort. Eligibility has already put a pool in capability order, and `preferred_order`/`custom`
    return it as it arrived, so the tier survives there on its own; `any` and `fastest` build a
    new order out of warmth, load and throughput, and would otherwise drop the tier exactly as
    `rank_candidates` did before #519.

    All four strategies rank a candidate the router is currently avoiding behind the ones it is not
    (#556, and #557 for `preferred_order`/`custom`): one inside #32's offline-backoff window, or tripped by its own
    consecutive engine-side failures (`routing/reachability.py`). For `any`/`fastest` that sits below the
    capability tier and above warmth. For `preferred_order`/`custom` it is the only term, and the sort is **stable**,
    which is what makes the owner's order survive it: every candidate the router still believes in keeps
    the place eligibility handed it, and the stepped-over ones keep their own relative order behind them.
    A pool that is unreachable all the way down therefore comes back exactly as it arrived — when every
    machine looks bad, the owner's ranking is all the router has left, and dropping candidates would
    strand traffic that the least-bad machine could still have served.
    """
    if strategy in (VirtualStrategy.preferred_order, VirtualStrategy.custom):
        # #557: an owner's ranking chooses who is tried first **among the machines that can answer**.
        # The measured shape this closes is #556's: a profile whose first entry was unreachable spent one
        # of its two attempts (`_MAX_ATTEMPTS`) learning what the router already knew, on every request,
        # for the whole outage — and the outage outlasted the ordering. Capability stays the first key so
        # stepping over a machine can never put a host that cannot meet the request's demand ahead of one
        # that can; among candidates the tier treats alike, the owner's order is untouched.
        return sorted(
            candidates,
            key=lambda t: (capability_penalty(t[1], protocol, requirements), _reachable(t[0])),
        )

    if strategy == VirtualStrategy.any:
        return sorted(
            candidates,
            key=lambda t: (capability_penalty(t[1], protocol, requirements), _reachable(t[0]),
                           _WARM_TIER.get(t[1].status, 2), -_headroom_ratio(t[0], t[1].model_id),
                           _cost(t[1]), t[0].id or 0),
        )

    # fastest: reachable and warm first, then highest throughput, then cost tie-breaker.
    return sorted(
        candidates,
        key=lambda t: (capability_penalty(t[1], protocol, requirements), _reachable(t[0]),
                       _WARM_TIER.get(t[1].status, 2), -_tps(t[0]), _cost(t[1]), t[0].id or 0),
    )
