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
    response_id: str, server_id: int, key_id: int | None, model: str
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
                model=model, expires_at=expires_at,
            ))
        else:
            existing.server_id = server_id
            existing.model = model
            existing.expires_at = expires_at
            session.add(existing)
        await session.commit()
