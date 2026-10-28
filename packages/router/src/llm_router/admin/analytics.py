"""Analytics REST API (§10.2): JSON mirrors of the dashboard/analytics page queries.

Scoping matches the SSR pages — admins see everything; a non-admin sees their own requests plus
every request that landed on a server they own. A ``window`` query parameter selects the
look-back (1h/24h/7d/30d or a raw number of hours, clamped to 1 hour .. 30 days).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_user
from ..db import session_scope
from ..models import User, utcnow
from ..monitor import analytics, thrash

router = APIRouter(prefix="/admin/api/v1/analytics", tags=["admin-analytics"])

_WINDOW_HOURS = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}


def _since(window: str) -> datetime:
    hours = _WINDOW_HOURS.get(window)
    if hours is None:
        try:
            hours = int(window)
        except (TypeError, ValueError):
            hours = 24
    hours = max(1, min(hours, 720))
    return utcnow() - timedelta(hours=hours)


def _scope(user: User) -> int | None:
    return None if user.is_admin else user.id


@router.get("/summary")
async def get_summary(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    return await analytics.summary(db, since=_since(window), user_id=_scope(user))


@router.get("/timeseries")
async def get_timeseries(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    return await analytics.usage_over_time(db, since=_since(window), user_id=_scope(user))


@router.get("/servers")
async def get_servers(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    return await analytics.usage_by_server(db, since=_since(window), user_id=_scope(user))


@router.get("/models")
async def get_models(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    return await analytics.usage_by_model(db, since=_since(window), user_id=_scope(user))


@router.get("/refusals")
async def get_refusals(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Out-of-queue refusals per model/profile (#133): refusal count per class and when a
    model was last refused. These rows carry no server — the router refused before
    selecting one — so this is the queryable record of capacity loss (#133)."""
    return await analytics.refusals_by_model(db, since=_since(window), user_id=_scope(user))


@router.get("/users")
async def get_users(
    window: str = Query(default="24h"),
    limit: int = Query(default=20, ge=1, le=200),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Requests + tokens grouped by account (admins see all users, others only their own)."""
    return await analytics.usage_by_user(db, since=_since(window), user_id=_scope(user), limit=limit)


@router.get("/keys")
async def get_keys(
    window: str = Query(default="24h"),
    limit: int = Query(default=20, ge=1, le=200),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Requests + tokens grouped by API key (admins see all keys, others only their own)."""
    return await analytics.usage_by_key(db, since=_since(window), user_id=_scope(user), limit=limit)


@router.get("/live")
async def get_live(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    return await analytics.server_status(db, user_id=user.id, is_admin=user.is_admin)


@router.get("/dashboard")
async def get_dashboard(
    minutes: int = Query(default=60, ge=10, le=360),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """One poll payload for the live dashboard (#120): live per-server state, the in-flight and
    queued totals, and the per-minute graph series for the last `minutes` minutes.

    The SSR page renders the same numbers on first paint; ``static/dashboard.js`` polls this
    endpoint every few seconds so the page updates without a manual refresh. Totals are summed
    over the servers this viewer can see — the same scope as the server table — so the tiles
    never describe traffic the page cannot account for. A server shared with the viewer reports
    no live state at all (#206), so it contributes nothing to the totals: the tiles count the
    servers the viewer owns, which is what they can act on.
    """
    servers = await analytics.server_status(db, user_id=user.id, is_admin=user.is_admin)
    series = await analytics.minute_series(db, minutes=minutes, user_id=_scope(user))
    return {
        "servers": servers,
        "totals": {
            # `is not None` rather than `or 0`: a withheld figure must not become a load number.
            "active": sum(s["active"] for s in servers if s["active"] is not None),
            "queued": sum(s["queued"] for s in servers if s["queued"] is not None),
        },
        "series": [
            {
                "minute": b["minute"].isoformat(),
                "count": b["count"],
                "errors": b["errors"],
                "avg_latency_ms": b["avg_latency_ms"],
            }
            for b in series
        ],
    }


# --------------------------------------------------------------------------- routing analytics (§11)
@router.get("/routing")
async def get_routing(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Pinning effectiveness, warm-model effectiveness, latency/throughput breakdown."""
    return await analytics.routing_report(db, since=_since(window), user_id=_scope(user))


@router.get("/routing/servers")
async def get_routing_servers(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    return await analytics.routing_by_server(db, since=_since(window), user_id=_scope(user))


@router.get("/routing/models")
async def get_routing_models(
    window: str = Query(default="24h"),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    return await analytics.routing_by_model(db, since=_since(window), user_id=_scope(user))


@router.get("/speed")
async def get_speed(
    window: str = Query(default="24h"),
    min_samples: int = Query(default=3, ge=1, le=100),
    min_text_tokens: int = Query(default=analytics.SPEED_MIN_TEXT_TOKENS, ge=1, le=1000),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Tokens/sec per model, per server, and per (server, model) — prefill + decode + output (#86).

    Each rate is gated on at least `min_samples` served requests that produced one, so a lone sample
    never ranks a model; every entry carries its sample counts and the window so an agent can judge
    confidence. Per-model-on-server groups by the concrete model actually served (`model_resolved`).

    `min_text_tokens` (#216) is the completion-token floor a request must clear to count towards the
    decode or output rate at all: a probe reply of one token measures scheduling, not generation.
    Prefill is unaffected — it is measured on the prompt, which even a probe sends in full. Every
    response reports both gates plus `decode_samples`/`output_samples` per group, so a caller can
    tell "too little traffic" apart from "traffic that generated nothing measurable".
    """
    return await analytics.speed_report(
        db, since=_since(window), user_id=_scope(user), min_samples=min_samples,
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
    the cached-ratio regime view per server, and a per-server enforce/do-not-enforce verdict.

    The numbers are mined from the Phase-1 conversation-identity columns, so the instrument
    must be on (and chat traffic must have run) for the window to say anything; an empty
    window reports that explicitly rather than inventing a verdict.
    """
    return await thrash.thrash_report(db, since=_since(window), user_id=_scope(user))


@router.get("/requests")
async def get_requests(
    window: str = Query(default="24h"),
    limit: int = Query(default=50, ge=1, le=500),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[dict]:
    """Per-request detail: IP, key name, user, model, server, queue wait, total, rates."""
    return await analytics.recent_requests(db, since=_since(window), user_id=_scope(user), limit=limit)
