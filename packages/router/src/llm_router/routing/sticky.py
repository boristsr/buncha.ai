"""Sticky routing for the Responses API (§6.8).

A request carrying `previous_response_id` hard-routes to the server that produced that
response — a hard constraint that overrides virtual resolution, scoring, and load
balancing. State lives in `ResponseState`; lookups use the request's own session (the
write is a small async upsert, never a blocking call).

The chain is honored only when the follow-up names the same model as the recorded one; a
follow-up for a different model (or a different named server) respects the client's model
choice and drops the chain — that decision lives in `proxy.router._chain_matches`.
"""
from __future__ import annotations

from datetime import timedelta

from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import get_settings
from ..models import ResponseState, utcnow
from .conversation import ParentEvidence


async def lookup(db: AsyncSession, response_id: str) -> ResponseState | None:
    state = await db.get(ResponseState, response_id)
    if state is None:
        return None
    if state.expires_at <= utcnow():
        return None
    return state


async def forget(response_id: str) -> None:
    """Drop a response's routing record (DELETE /v1/responses/{id}): after the engine has
    discarded the response, keeping the record would only send follow-ups somewhere that
    can no longer resolve the chain."""
    from ..db import get_session_factory
    factory = get_session_factory()
    async with factory() as session:
        state = await session.get(ResponseState, response_id)
        if state is not None:
            await session.delete(state)
            await session.commit()


async def record(
    response_id: str, server_id: int, key_id: int | None, model: str,
    conversation_id: str | None = None, conv_turn_no: int | None = None,
) -> None:
    settings = get_settings()
    from ..db import get_session_factory
    factory = get_session_factory()
    async with factory() as session:
        expires_at = utcnow() + timedelta(seconds=settings.response_state_ttl_s)
        existing = await session.get(ResponseState, response_id)
        if existing is None:
            session.add(ResponseState(
                response_id=response_id, server_id=server_id, key_id=key_id,
                model=model, conversation_id=conversation_id, conv_turn_no=conv_turn_no,
                expires_at=expires_at,
            ))
        else:
            existing.server_id = server_id
            existing.model = model
            # A chain that is re-recorded on a later turn carries that turn's resolved identity, so a
            # turn counted from a parent (#514's `resolved`) keeps counting: the chain advances through
            # its own records even where the fingerprint never saw the messages.
            existing.conversation_id = conversation_id
            existing.conv_turn_no = conv_turn_no
            existing.expires_at = expires_at
            session.add(existing)
        await session.commit()


def parent_evidence(state: ResponseState | None, *, principal_key_id: int | None,
                    anonymous: bool) -> ParentEvidence | None:
    """#514: what the router's own record of a named parent says about the caller's conversation.

    This is the **evidence** read, deliberately separate from the **route** read above, and pure: the
    record is looked up by the request path (`proxy/router.py` looks it up once and the sticky branch
    reuses it) and what this decides is only whether it may speak about identity. Three things make a
    parent carry no evidence, and all three are the ownership rule (#141) rather than a lookup failure:
    a keyless caller (#208 — it never records a chain, so it cannot have a parent), a record belonging
    to another key, or a record with no identity on it (a chain written before #514, or a turn whose
    identity was never computed). Returning None means "this parent is a fact about this request and
    nothing about a conversation", which `resolve_identity` records on the row as `unseen`.

    Never a claim: the answer is read only when the row is written. It is not consulted by
    `_sticky_choices`, by a pin, by a lease, or by residency — `proxy/router.py` hands the residency
    planner the fingerprint's own id for that reason — so a parent that resolves here still routes, or
    does not route, exactly as §6.8 had already decided.
    """
    if anonymous or state is None:
        return None
    if state.conversation_id is None or state.conv_turn_no is None:
        return None
    if state.key_id != principal_key_id:
        return None
    return ParentEvidence(conversation_id=state.conversation_id, turn_no=state.conv_turn_no)
