"""Active-scoped name uniqueness (§6.5).

Server names and usernames must be unique among *active* entries: a new or renamed entry
cannot reuse the name of one that is still live. Tombstoned rows keep their friendly name
for analytics but are excluded here, so a name becomes reusable once every copy of it has
been deleted. Disabled-but-not-deleted accounts still reserve their username.

Enforced at the application layer (web forms + REST API) rather than a hard DB index, so
existing tombstoned duplicates (which legitimately share a name with an active row) do not
violate it.

The two tables share ONE prefix namespace, because a public model id is split on its first
slash: ``<server-name>/<model>`` and ``<username>/<profile>``. So a server name is unavailable
when an active server *or* a live account already owns it (#207) — otherwise a server named
``alice`` would shadow alice's virtual profiles in ``proxy.eligibility``, which resolves a
prefix as a server first and a profile owner second.
"""
from __future__ import annotations

import random
from collections.abc import Iterator

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import Server, User
from ..names import countered, suggested_server_name


async def active_server_name_taken(
    db: AsyncSession, name: str, *, exclude_id: int | None = None
) -> bool:
    """True when an active (non-tombstoned) server already uses ``name``.

    Global across all owners: the ``server/model`` namespace prefix must be unambiguous for
    any key's authorized server set. ``exclude_id`` lets a rename ignore the row itself.
    """
    stmt = select(Server.id).where(Server.name == name, Server.deleted_at.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(Server.id != exclude_id)
    return (await db.exec(stmt)).first() is not None


async def server_name_taken(
    db: AsyncSession, name: str, *, exclude_id: int | None = None
) -> str | None:
    """The reason ``name`` cannot be a server name, or ``None`` when it is free (#207).

    Checks both halves of the shared prefix namespace: an active server's name and a live
    account's username. Returns the message to surface to the operator (409 / form error), so
    the two causes read differently instead of both saying "already exists".
    """
    if await active_server_name_taken(db, name, exclude_id=exclude_id):
        return f"A server named {name!r} already exists"
    if await username_taken(db, name):
        return (
            f"The name {name!r} is an account's username. <username>/<profile> model ids share "
            "this prefix namespace, so a server cannot take it."
        )
    return None


# The word list is ~1,500 pairs, so a taken pair is retried with a counter and then a fresh pair.
# Exhausting both loops means the fleet owns every name in the list, which is not a real state;
# `free_server_name` raises rather than inventing a name nobody asked for.
MAX_BASE_ATTEMPTS = 24
MAX_COUNTER_DEPTH = 30


def _candidate_bases(base: str | None, rng: random.Random | None) -> Iterator[str]:
    """Names to try, in order: the caller's pair first, then fresh suggestions (#207)."""
    if base is not None:
        yield base
    for _ in range(MAX_BASE_ATTEMPTS):
        yield suggested_server_name(rng)


async def free_server_name(
    db: AsyncSession, *, base: str | None = None, rng: random.Random | None = None
) -> str:
    """A generated server name that no active server and no live account owns (#207).

    The uniqueness check is global, so two operators registering at the same moment can be handed
    the same suggestion: a collision appends a counter (``Galloping-Goliath-2``) rather than
    failing, and the counter only walks a pair that is genuinely taken.

    ``base`` is the pair to try first — the name the operator just submitted — so a taken
    suggestion becomes ``Galloping-Goliath-2`` and reads as *their* name with a counter, not an
    unrelated pair nobody was offered. Its counter walk runs before any fresh suggestion.
    """
    for candidate_base in _candidate_bases(base, rng):
        for depth in range(1, MAX_COUNTER_DEPTH + 1):
            candidate = candidate_base if depth == 1 else countered(candidate_base, depth)
            if await server_name_taken(db, candidate) is None:
                return candidate
    raise RuntimeError(
        "every generated server name is taken; register the server with an explicit name"
    )


async def username_taken(
    db: AsyncSession, username: str, *, exclude_id: int | None = None
) -> bool:
    """True when a live account (active or disabled, not tombstoned) already uses ``username``.

    Tombstoned users are renamed on delete, so they never match; the ``deleted_at`` filter
    makes the active-scope explicit and future-proof.
    """
    stmt = select(User.id).where(User.username == username, User.deleted_at.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(User.id != exclude_id)
    return (await db.exec(stmt)).first() is not None


async def email_taken(
    db: AsyncSession, email: str, *, exclude_id: int | None = None
) -> bool:
    """True when a live account already registered ``email`` (active-scoped, mirrors username).

    Empty/None emails are never considered taken — many accounts legitimately have no email.
    Tombstoned accounts are excluded, so a deleted account frees its email for reuse.
    """
    if not email:
        return False
    stmt = select(User.id).where(User.email == email, User.deleted_at.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(User.id != exclude_id)
    return (await db.exec(stmt)).first() is not None
