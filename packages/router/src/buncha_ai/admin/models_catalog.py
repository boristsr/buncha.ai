"""Discovered-model catalog for the admin API (#62).

The concrete models a caller can route to, scoped exactly like the server CRUD surface:
an admin sees every server's models, a normal user sees only models on servers they own.
This is the data behind the MCP ``list_models`` tool and gives agents the exact
``<server>/<model_id>`` ids to send to ``/v1``.

Each row also carries a speed profile (#86) — prefill / decode / output tokens-per-second over a
recent window for that model on that server, plus the server's live EWMA — so an agent ranking
models by speed can do it from the same call it already uses to discover them. Rates are gated on a
minimum sample count; the sample counts and window ride along so the agent knows the confidence.

`capabilities=` searches that intelligence for a capability (#64 step 4), and `protocol=` evaluates
the search against one wire (#192): both the door's observation and the server's own door membership
then apply, so an agent looking for a Messages-door model is not pointed at an OpenAI-only engine.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_user
from ..capabilities import parse_flags, parse_overlay, stored_capabilities
from ..db import session_scope
from ..models import Server, ServerModel, User
from ..monitor import analytics
from ..names import public_id
from ..proxy.eligibility import model_is_available
from ..proxy.engines import CAP_KEYS
from ..proxy.protocols import KNOWN_PROTOCOLS, parse_protocols
from ..routing.metrics import metrics_registry
from ..schemas.admin import ModelCatalogOut
from .analytics import _since

router = APIRouter(prefix="/admin/api/v1/model-catalog", tags=["admin-models"])

def _capabilities(sm: ServerModel) -> dict[str, bool]:
    """The engine-reported floor (#85). The overlay is reported separately, one field below, so a
    reader can tell what the engine said from what the operator declared (#64)."""
    return parse_flags(sm.capabilities_json)


def _capability_filter(raw: str | None) -> list[str]:
    """Parse `capabilities=` (comma or space separated) into vocabulary flags (#64 step 4).

    A flag outside the vocabulary is refused rather than quietly ignored: a misspelled search would
    otherwise answer with an empty list that reads like an honest "no model here does that", when it
    really means "no row has a key spelled like that".
    """
    if not raw or not raw.strip():
        return []
    flags: list[str] = []
    for piece in raw.replace(",", " ").split():
        flag = piece.strip().lower()
        if flag not in flags:
            flags.append(flag)
    unknown = sorted(f for f in flags if f not in CAP_KEYS)
    if unknown:
        raise HTTPException(
            400,
            f"Unknown capability {', '.join(unknown)}; "
            f"known capabilities: {', '.join(CAP_KEYS)}",
        )
    return flags


def _protocol_filter(raw: str | None) -> str | None:
    """Parse `protocol=` into a door name (#192's vocabulary); None means the door-independent view."""
    if not raw or not raw.strip():
        return None
    name = raw.strip().lower()
    if name not in KNOWN_PROTOCOLS:
        raise HTTPException(
            400, f"Unknown protocol {name}; known protocols: {', '.join(KNOWN_PROTOCOLS)}"
        )
    return name


def _searchable(caps: dict[str, bool], required: list[str]) -> bool:
    """Whether a row's view reports every requested flag as **true** (#64 step 4's search rule).

    Deliberately stricter than the routing rule it mirrors: routing reads an absent key as *unknown*
    and still tries that candidate, last (#64 comment 5206's decision 2). A catalog search answers
    "which models *say* they can do this", and returning every silent engine would make that answer
    meaningless — oMLX publishes no capability data for anything, so all of its models would look
    able. A model nobody has reported is not findable until its owner declares the tag on
    `PATCH /admin/api/v1/model-capabilities/{row}`, which is what that surface exists for.
    """
    return all(caps.get(flag) is True for flag in required)


@router.get("", response_model=list[ModelCatalogOut])
async def list_models(
    window: str = Query("24h", description="Speed look-back: 1h/24h/7d/30d or a number of hours from "
                                           "1 to 720. Anything else is a 422 naming the value (#463)."),
    capabilities: str | None = Query(
        None,
        description="Keep only rows whose effective view reports every listed capability as true "
                    f"({', '.join(CAP_KEYS)}). Comma or space separated. An unreported capability "
                    "is not true, so a silent engine's models appear once their owner declares it.",
    ),
    protocol: str | None = Query(
        None,
        description=f"Evaluate on one door ({', '.join(KNOWN_PROTOCOLS)}): that door's observation "
                    "outranks the engine floor, and only servers speaking that door are returned.",
    ),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[ModelCatalogOut]:
    """The whole routable model table, each row carrying capabilities and measured speed.

    Any logged-in caller: an admin sees every active server, a normal account only its own — a server
    shared to it is routable for it but not catalogued here, because this is the administrative view of
    what hardware is available, not what a key may send. Rows are what routing can actually pick, so a
    model its server's availability mode blocks (#99) and a model the engine stopped advertising (#88)
    are absent, exactly as on `/v1/models`. Each row gives the concrete `model_id`, the
    `<server>/<model>` public id a client sends, the row's warm `status` and context length, the engine
    family, and four capability views: the engine's own reported floor, the operator's `declared` overlay
    (#64), per-door observations, and the `effective` view routing would use — kept apart so a reader can
    tell what the engine said from what somebody asserted about it.

    `window` (1h/24h/7d/30d, or a number of hours) picks the look-back for the measured prefill, decode
    and output throughput over real traffic (#86), with per-metric sample counts so a number from three
    requests reads differently from one from three hundred; `ewma_tps` is the live smoothed rate.
    `capabilities=` keeps rows whose effective view says **true** for every flag listed — stricter than
    routing, which treats an unreported capability as unknown and still tries the candidate, because a
    search that returned every silent engine would not be answering "which models say they can do this";
    a model whose engine reports nothing becomes findable only when its owner declares the tag (#64). An
    unknown flag is a 400 naming the vocabulary rather than an empty list that reads like an honest no.
    `protocol=` evaluates on one wire (#192) and drops servers that do not speak it, so a door-scoped
    search cannot offer a model reachable only on another protocol.
    """
    required = _capability_filter(capabilities)
    door = _protocol_filter(protocol)
    stmt = select(Server).where(Server.deleted_at.is_(None))
    if not admin_authority_holds(user):
        stmt = stmt.where(Server.owner_id == user.id)
    servers = (await db.exec(stmt)).all()
    names = {s.id: s.name for s in servers}
    engines = {s.id: s.engine_type for s in servers}
    server_by_id = {s.id: s for s in servers}
    if not names:
        return []
    rows = (
        await db.exec(
            select(ServerModel).where(
                ServerModel.server_id.in_(list(names)),
                ServerModel.deleted_at.is_(None),  # tombstoned models are not routable (#88)
            )
        )
    ).all()

    # Speed per (server, model_resolved) over the window, scoped to the caller (#86). model_resolved
    # is the concrete engine id, which is exactly the catalog's model_id. limit=None: the catalog is
    # a full table — the top-N cut belongs on the speed board, not here.
    speed = await analytics.speed_report(
        db, since=_since(window), user_id=(None if admin_authority_holds(user) else user.id), limit=None
    )
    speed_map = {(sm["server_id"], sm["model"]): sm for sm in speed["server_models"]}

    out = []
    for sm in rows:
        # #99: a model blocked by its server's availability mode is not routable — exclude
        # it from the catalog exactly as /v1/models and the resolver do.
        if not model_is_available(server_by_id[sm.server_id], sm.model_id):
            continue
        # #192 Seam B, from the catalog side: a door the server does not speak is not a route to
        # that model, so searching on a door must not offer a model only reachable on another.
        if door is not None and door not in parse_protocols(server_by_id[sm.server_id].protocols_json):
            continue
        overlay = parse_overlay(sm.capability_overlay_json)
        effective = stored_capabilities(sm, door)
        if not _searchable(effective, required):
            continue
        sp = speed_map.get((sm.server_id, sm.model_id))
        m = metrics_registry.peek(sm.server_id)
        out.append(
            ModelCatalogOut(
                public_id=public_id(names[sm.server_id], sm.model_id),
                server_id=sm.server_id,
                server=names[sm.server_id],
                model_id=sm.model_id,
                status=sm.status.value,
                context_length=sm.effective_context_length(),
                declared_context_length=sm.declared_context_length,
                capabilities=_capabilities(sm),
                declared_capabilities=overlay.declared,
                protocol_capabilities=overlay.protocols,
                effective_capabilities=effective,
                protocol=door,
                engine_type=engines.get(sm.server_id),
                prefill_tps=sp["prefill_tps"] if sp else None,
                decode_tps=sp["decode_tps"] if sp else None,
                output_tps=sp["output_tps"] if sp else None,
                ewma_tps=round(m.ewma_tps, 1) if m and m.ewma_tps is not None else None,
                samples=sp["samples"] if sp else 0,
                prefill_samples=sp["prefill_samples"] if sp else 0,
                decode_samples=sp["decode_samples"] if sp else 0,
                output_samples=sp["output_samples"] if sp else 0,
                window=window,
                # An admin's catalog spans the whole fleet, so this is the only place a normal account
                # cannot be the owner of a row it is shown — and the flag is what lets a write on such a
                # row be described honestly before it is made, not after (#435).
                owned_by_caller=server_by_id[sm.server_id].owner_id == user.id,
            )
        )
    out.sort(key=lambda c: c.public_id)
    return out
