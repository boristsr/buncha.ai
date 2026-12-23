"""Active-scoped, case-insensitive name uniqueness (§6.5, #677).

Server names and usernames must be unique among *active* entries: a new or renamed entry
cannot reuse the name of one that is still live. Tombstoned rows keep their friendly name
for analytics but are excluded here, so a name becomes reusable once every copy of it has
been deleted. Disabled-but-not-deleted accounts still reserve their username.

**Case is not a difference** (#677): ``GPU1`` and ``gpu1`` are the same name. The maintainer's
reason is shadowing rather than convenience — a second account that registers ``Alice`` sits
beside ``alice`` in the shared prefix namespace, and every list that shows both reads as one
account until someone clicks the wrong row. The rule therefore covers the three names an
operator types: a server's, a username, and a virtual pool's (unique inside its owner).

The *stored* spelling is whatever the operator typed: names appear in public model ids
(``box-anon/llama-3``), and rewriting them would break every client that has them in a config.
Only matching folds. The slug rule (`names.py`) keeps every name in ``[A-Za-z0-9_.-]``, so SQL
``lower()`` and Python ``str.lower()`` agree exactly — there is no non-ASCII case mapping to
disagree about.

Enforced at the application layer (web forms + REST API) rather than a hard DB index, so
existing tombstoned duplicates (which legitimately share a name with an active row) do not
violate it. The partial unique indexes behind these checks still compare bytes, so they backstop
exact duplicates; the case-insensitive invariant is this module's, and a concurrent create of two
case variants is why it stays a check rather than an index.

The two tables share ONE prefix namespace, because a public model id is split on its first
slash: ``<server-name>/<model>`` and ``<username>/<profile>``. So a server name is unavailable
when an active server *or* a live account already owns it (#207) — otherwise a server named
``alice`` would shadow alice's virtual profiles in ``proxy.eligibility``, which resolves a
prefix as a server first and a profile owner second.
"""
from __future__ import annotations

import random
from collections.abc import Iterator

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import PendingSignup, Server, User, VirtualProfile
from ..names import countered, fold_name, suggested_server_name

# `fold_name` is re-exported from here rather than defined: it is the rule this module owns (#677), and
# four modules compare names through it. It moved to `names.py` with #797 because the proxy's model
# resolution folds the same way on the wire and must not reach into `admin` to learn the rule. Callers
# importing `name_checks.fold_name` are unchanged.


async def active_server_by_name(db: AsyncSession, name: str) -> Server | None:
    """The active server called ``name`` in any case, or ``None`` (#677).

    A name an operator typed — in a config document, on a form — resolves the same row however
    they spelled it. The stored name is untouched, because it is the prefix of every public model
    id on that server.
    """
    return (
        await db.exec(
            select(Server).where(
                func.lower(Server.name) == fold_name(name), Server.deleted_at.is_(None)
            )
        )
    ).first()


async def active_server_name_taken(
    db: AsyncSession, name: str, *, exclude_id: int | None = None
) -> bool:
    """True when an active (non-tombstoned) server already uses ``name`` in any case (#677).

    Global across all owners: the ``server/model`` namespace prefix must be unambiguous for
    any key's authorized server set. ``exclude_id`` lets a rename ignore the row itself.
    """
    found = await active_server_by_name(db, name)
    return found is not None and (exclude_id is None or found.id != exclude_id)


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

    Case-insensitive (#677): ``Alice`` and ``alice`` are one name, so neither can be taken while
    the other is live. Tombstoned users are renamed on delete, so they never match; the
    ``deleted_at`` filter makes the active-scope explicit and future-proof.
    """
    stmt = select(User.id).where(
        func.lower(User.username) == fold_name(username), User.deleted_at.is_(None)
    )
    if exclude_id is not None:
        stmt = stmt.where(User.id != exclude_id)
    return (await db.exec(stmt)).first() is not None


async def pending_signup_by_name(db: AsyncSession, username: str) -> PendingSignup | None:
    """The queued sign-up request called ``username`` in any case, or ``None`` (#968).

    The same fold as every name this module checks (#677): a request parked as ``Alice`` reserves
    ``alice`` too. The queue was compared byte-for-byte, so a case variant queued beside the request it
    collides with — two rows on the Users page that read as one account, and the second could never be
    approved because the approval door asks :func:`account_name_taken`, which is folded. Leaving such a
    row parked costs its author nothing, so a name could be squatted in two spellings at no price. How
    long any request may sit is a ruling of its own (#1023); this only stops another spelling joining
    it.
    """
    return (
        await db.exec(
            select(PendingSignup).where(
                func.lower(PendingSignup.username) == fold_name(username)
            )
        )
    ).first()


# The two refusals an account name can earn, in one place so the page and the REST API tell the
# same story (#60). They carry no trailing punctuation: a page adds its own period, an API detail does
# not, and the words — which are the part that has to match — cannot drift between them.
NAME_TAKEN_ACCOUNT = "That username is already taken"
NAME_TAKEN_SERVER = (
    "That name belongs to a server. <username>/<profile> and <server>/<model> share one namespace "
    "(#207), so an account cannot take it"
)


async def account_name_taken(db: AsyncSession, username: str) -> str | None:
    """Why ``username`` cannot be a new account's name, or None when it is free (#958).

    The mirror of :func:`server_name_taken`, which has asked both halves of the prefix namespace on
    every server create and rename since #207. The account paths asked only the user table, so a
    public signup could take a live server's name and the collision was settled at routing time —
    `proxy/eligibility.py` resolves a public-id prefix as a server first — rather than at the door
    that created it. Both directions are now checked on both sides of the namespace.

    The two causes are returned as different sentences because they need different fixes: an
    applicant whose name is another account's picks another name, and an applicant whose name is a
    machine's has to understand the id format before they can. #452 ruled that sign-up names the field
    that collided, so a flat "taken" is not the answer either surface should give.
    """
    if await username_taken(db, username):
        return NAME_TAKEN_ACCOUNT
    if await active_server_name_taken(db, username):
        return NAME_TAKEN_SERVER
    return None


async def active_profile_by_name(
    db: AsyncSession, owner_id: int, name: str
) -> VirtualProfile | None:
    """The live pool of ``owner_id`` called ``name`` in any case, or ``None`` (#677, #168 gap 2).

    Unique inside the owner only — two accounts may each run a pool called ``fast`` because their
    ids are ``alice/fast`` and ``bob/fast``. A tombstone releases the slot, which is why the
    ``deleted_at`` filter is part of the rule and not an optimisation.
    """
    return (
        await db.exec(
            select(VirtualProfile).where(
                VirtualProfile.owner_id == owner_id,
                func.lower(VirtualProfile.name) == fold_name(name),
                VirtualProfile.deleted_at.is_(None),
            )
        )
    ).first()


async def profile_name_taken(
    db: AsyncSession, owner_id: int, name: str, *, exclude_id: int | None = None
) -> bool:
    """True when ``owner_id`` already has a live pool called ``name``, in any case (#677)."""
    found = await active_profile_by_name(db, owner_id, name)
    return found is not None and (exclude_id is None or found.id != exclude_id)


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
