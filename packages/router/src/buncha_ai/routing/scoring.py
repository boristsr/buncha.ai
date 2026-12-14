"""Candidate scoring / load balancing (§6.3).

score = w_tps·norm(ewma_tps) + w_lat·(1−norm(ewma_latency)) + w_err·(1−error_rate)
      + w_load·headroom + w_node·node_affinity

Two sort tiers precede the score (§6.9). The capability penalty is the outer one — a host
whose engine answered a required flag true outranks one that stayed silent, whatever their
numbers — and warmth is the next (ready before loading before unloaded). The score orders
candidates within the same tier.

Both tiers have to be here, and not only in `eligibility`. Eligibility sorts the candidate
list by `(capability penalty, warm, server id)` and then hands it to this function, which
sorts it again: the last sort is the order the walk dispatches in, so a tier scoring does not
mention is a tier that was never applied (#519, measured by flipping only the order two
servers were created in).
"""
from __future__ import annotations

from dataclasses import dataclass

from ..config import get_settings
from ..models import KeyPriority, ModelStatus, NodeType, Server, ServerModel
from ..proxy.eligibility import capability_penalty
from ..proxy.protocols import OPENAI
from ..proxy.requirements import Requirements
from .metrics import metrics_registry
from .reachability import unreachable
from .scheduler import scheduler_registry

# Lower tier = warmer. Used as a sort key below the capability tier (§6.9).
_WARM_TIER = {ModelStatus.ready: 0, ModelStatus.loading: 1, ModelStatus.unloaded: 2}


@dataclass
class Scored:
    server: Server
    model: ServerModel
    score: float
    warm_tier: int
    active: int
    cap_tier: int = 0  # 0 when the engine answered every required flag, 1 when nobody said


def _headroom(server: Server, model: str = "") -> tuple[float, int]:
    """Usable free slots for this request, and the machine's active count.

    An unreachable machine is credited **none** (#556 option B), whatever its scheduler says. A dead
    engine's slot frees itself in a tenth of a second, so `max_concurrent - active` on the machine
    #556 measured read full-to-empty on every request while the healthy boxes were genuinely busy —
    and here, unlike in `virtual.py`'s sorted key, load is a weighted term rather than a tier, so the
    measurement alone decides. Same fact, same reading, so the physical-id path and the profile path
    cannot disagree about whether a machine has room.
    """
    sched = scheduler_registry.peek(server.id)
    if unreachable(server):
        return 0.0, sched.active if sched is not None else 0
    if sched is None:
        return 1.0, 0  # no scheduler yet → assume fully free
    # #98: a single-model server busy on another model has no usable headroom for this
    # request — it can only queue until the served model drains — so scoring ranks it
    # behind servers that can actually take it.
    gated = sched.single_model_mode and sched.active_by_model and model not in sched.active_by_model
    # #697: no ceiling means always-room, which reads as the *emptiest* machine; #98's gate still
    # applies, because unlimited is about the count and not about which model can start.
    if sched.unlimited:
        return (0.0 if gated else 1.0), sched.active
    free = max(0, sched.max_concurrent - sched.active)
    if gated:
        free = 0
    return free / sched.max_concurrent, sched.active


def _node_affinity(
    server: Server, ewma_tps: float | None, request_priority: KeyPriority,
    headroom: float, threshold: float,
) -> float:
    node: NodeType | None = server.node_type
    if node == NodeType.auto:
        # unknown ewma → neutral (None); otherwise classify fast/slow by throughput.
        node = None if ewma_tps is None else (NodeType.fast if ewma_tps >= threshold else NodeType.slow)
    if request_priority == KeyPriority.high:
        if node == NodeType.fast:
            return 1.0
        if node == NodeType.slow:
            return 0.0
        return 0.5
    if request_priority == KeyPriority.low:
        # Prefer slow nodes only when they have headroom, preserving fast capacity.
        if node == NodeType.slow:
            return 1.0 if headroom > 0 else 0.0
        if node == NodeType.fast:
            return 0.0
        return 0.5
    return 0.5  # medium: neutral


def _normalize(values: list[float], value: float | None, invert: bool) -> float:
    if value is None or len(values) < 2:
        return 0.5  # neutral when unmeasured or a single candidate
    lo, hi = min(values), max(values)
    if hi <= lo:
        return 0.5
    n = (value - lo) / (hi - lo)
    return 1.0 - n if invert else n


def rank_candidates(
    candidates: list[tuple[Server, ServerModel]], request_priority: KeyPriority,
    requirements: Requirements | None = None, protocol: str = OPENAI,
) -> list[Scored]:
    if not candidates:
        return []
    s = get_settings()
    feats = []
    for server, sm in candidates:
        rt = metrics_registry.peek(server.id)
        headroom, active = _headroom(server, sm.model_id)
        feats.append({
            "server": server, "sm": sm,
            "tps": rt.ewma_tps if rt else None,
            "lat": rt.ewma_latency_ms if rt else None,
            "err": rt.error_rate_1h() if rt else 0.0,
            "headroom": headroom, "active": active,
            "warm": _WARM_TIER.get(sm.status, 2),
            "cap": capability_penalty(sm, protocol, requirements),
        })
    tps_vals = [f["tps"] for f in feats if f["tps"] is not None]
    lat_vals = [f["lat"] for f in feats if f["lat"] is not None]

    scored: list[Scored] = []
    for f in feats:
        n_tps = _normalize(tps_vals, f["tps"], invert=False)      # higher tps → higher
        n_lat = _normalize(lat_vals, f["lat"], invert=True)       # lower latency → higher
        affinity = _node_affinity(
            f["server"], f["tps"], request_priority, f["headroom"], s.node_fast_tps_threshold
        )
        score = (
            s.score_w_tps * n_tps
            + s.score_w_lat * n_lat
            + s.score_w_err * (1.0 - f["err"])
            + s.score_w_load * f["headroom"]
            + s.score_w_node * affinity
        )
        scored.append(Scored(
            server=f["server"], model=f["sm"], score=score,
            warm_tier=f["warm"], active=f["active"], cap_tier=f["cap"],
        ))

    # Capability tier first, then warm tier, then score desc, then fewest active, then server
    # id (a stable stand-in for the plan's "then random" so routing is deterministic and
    # testable). §6.9's order, in the one sort that decides what the walk tries (#519).
    scored.sort(key=lambda x: (x.cap_tier, x.warm_tier, -x.score, x.active, x.server.id or 0))
    return scored
