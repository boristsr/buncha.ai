"""Virtual-model resolution (§6.5).

A profile is an ordered pool of concrete models; the strategy picks which candidate
to try first:
  any     → least-loaded (server, model) in the pool
  best    → first available entry in pool order (admin-curated ranking)
  fastest → highest EWMA tokens/sec in the pool
  custom  → pool order (custom ranking is a future extension — §15)

An optional per-model cost acts as a tie-breaker for `any`/`fastest`. The capability tier and
warmth come first inside `any`/`fastest` (§6.9, #519); `best` preserves the admin's explicit
order, which eligibility has already put in capability order.
"""
from __future__ import annotations

from ..models import ModelStatus, Server, ServerModel, VirtualStrategy
from ..proxy.eligibility import capability_penalty
from ..proxy.protocols import OPENAI
from ..proxy.requirements import Requirements
from .metrics import metrics_registry
from .scheduler import scheduler_registry

_WARM_TIER = {ModelStatus.ready: 0, ModelStatus.loading: 1, ModelStatus.unloaded: 2}


def _cost(sm: ServerModel) -> float:
    return (sm.cost_in_per_mtok or 0.0) + (sm.cost_out_per_mtok or 0.0)


def _headroom_ratio(server: Server, model: str = "") -> float:
    sched = scheduler_registry.peek(server.id)
    if sched is None or not sched.max_concurrent:
        return 1.0
    free = max(0, sched.max_concurrent - sched.active)
    # #98: same gate as scoring — busy on another model, no headroom for this candidate.
    if sched.single_model_mode and sched.active_by_model and model not in sched.active_by_model:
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
    that re-sort. Eligibility has already put a pool in capability order, and `best`/`custom`
    return it as it arrived, so the tier survives there on its own; `any` and `fastest` build a
    new order out of warmth, load and throughput, and would otherwise drop the tier exactly as
    `rank_candidates` did before #519.
    """
    if strategy in (VirtualStrategy.best, VirtualStrategy.custom):
        return list(candidates)  # admin pool order is the ranking

    if strategy == VirtualStrategy.any:
        return sorted(
            candidates,
            key=lambda t: (capability_penalty(t[1], protocol, requirements),
                           _WARM_TIER.get(t[1].status, 2), -_headroom_ratio(t[0], t[1].model_id),
                           _cost(t[1]), t[0].id or 0),
        )

    # fastest: warm first, then highest throughput, then cost tie-breaker.
    return sorted(
        candidates,
        key=lambda t: (capability_penalty(t[1], protocol, requirements),
                       _WARM_TIER.get(t[1].status, 2), -_tps(t[0]), _cost(t[1]), t[0].id or 0),
    )
