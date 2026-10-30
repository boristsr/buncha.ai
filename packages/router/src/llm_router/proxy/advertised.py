"""The one read behind both surfaces that present requestable model ids (#238).

Two surfaces answer the same question — "which ids may this caller paste into a client right now":
the client wire's ``GET /v1/models`` and the admin Model Browser. They used to answer it with two
separate queries, and the page drifted away from the wire: it listed rows the engine had stopped
advertising (#88) and models on servers that do not speak the door being browsed (#192), so an id
copied off the page answered 404 on the wire. Both surfaces now walk this module, so reporting the
same answer twice needs two independent bugs to break.

The rules here are the router's own decisions restated, not new ones:

* live servers the caller may use — share scope × privacy mode (``eligibility.authorized_servers``).
  A keyless caller (#208) gets only the servers shared with everyone, and no profiles at all;
* the door being served: ``protocol in parse_protocols(...)`` (#192). An unprobed server keeps the
  OpenAI floor, which is what routing would send it (#239), so "nobody has probed this engine" never
  drops its models from an OpenAI listing;
* a tombstoned row is not presented (#88) and a model its server's availability mode hides is not
  presented (#99) — neither is routable, so neither may be offered as a copyable id;
* virtual profiles appear on the OpenAI door only: they are router constructs, not engine models,
  and the Messages listing deliberately omits them (#163, ``docs/anthropic.md`` §11).

Listing order is preserved — concrete rows in catalog order, then profiles — so the OpenAI shape
keeps the entry order clients have always seen. A concrete public id and a profile public id cannot
collide: server names and usernames share one uniqueness namespace (#207).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..capabilities import merge_views
from ..models import Server, ServerModel, User
from ..names import public_id
from .eligibility import (
    accessible_profiles,
    capability_view,
    model_is_available,
    profile_candidates,
)
from .protocols import ANTHROPIC, OPENAI, parse_protocols


@dataclass(frozen=True)
class AdvertisedEntry:
    """One advertised id exactly as the listing presents it.

    ``rows`` is whatever answers for the id: its own row when it is a concrete model, the pool's
    dispatchable members when it is a virtual profile. That set is what decides the capabilities and
    the context window the id may claim — see ``advertised_view``.
    """

    public_id: str
    # Server name for a concrete id, profile owner's username for a pool: the listing's `owned_by`.
    owner: str
    model_id: str | None      # bare engine id; None for a virtual profile
    server_id: int | None     # hosting server; None for a virtual profile
    rows: list[ServerModel]
    updated_at: datetime | None   # the concrete row's update; None for a pool
    strategy: str | None = None   # pool strategy; None for a concrete row
    is_profile: bool = False


def advertised_view(rows: list[ServerModel], protocol: str) -> tuple[dict[str, bool], int | None]:
    """What one advertised id may claim on ``protocol``: its capabilities and its context window.

    A single row answers for itself. Several — a bare id hosted on more than one server, or a
    virtual profile's pool — answer the way the router would actually behave for that id: a
    capability counts as available when any host claims it (a request needing it reaches that host)
    and as unavailable only when every host denies it (the router refuses), while the window is the
    smallest across hosts, because routing does not narrow by context and anything larger is a lie
    (#64 comment 5018). An unknown window is ``None`` rather than ``0``, or one engine that
    publishes nothing would drag every bare id's advertised minimum to zero; an unanswered
    capability stays absent rather than ``false``, which is also how the hot path reads it.
    """
    views = [capability_view(sm, protocol) for sm in rows]
    caps = merge_views(views) if len(rows) > 1 else (views[0] if views else {})
    windows = [sm.context_length for sm in rows if sm.context_length is not None]
    return caps, min(windows) if windows else None


def servers_at_door(servers: list[Server], protocol: str) -> list[Server]:
    """The servers among ``servers`` that route at this door (#192).

    A server that does not speak ``protocol`` contributes no models to that door — the same filter
    every candidate path applies in ``eligibility``, so a listing never offers an id routing refuses.
    """
    return [s for s in servers if protocol in parse_protocols(s.protocols_json)]


async def advertised_entries(
    db: AsyncSession, servers: list[Server], user_id: int | None, protocol: str = OPENAI
) -> list[AdvertisedEntry]:
    """Every id the wire listing presents to ``user_id`` from ``servers`` at ``protocol``.

    ``servers`` must already be the caller's authorized set for that door; this function adds no
    access rule of its own beyond availability (#99) and the tombstone (#88).

    ``user_id`` may be ``None`` — #208's keyless caller, whose authorized set is already the
    shared-with-everyone servers. It then sees concrete engine models only, because a virtual
    profile needs an account to be accessible to.
    """
    entries: list[AdvertisedEntry] = []
    if servers:
        names = {s.id: s.name for s in servers}
        by_id = {s.id: s for s in servers}
        rows = (
            await db.exec(
                select(ServerModel).where(
                    ServerModel.server_id.in_(list(names)),
                    ServerModel.deleted_at.is_(None),  # tombstoned models are not presented (#88)
                )
            )
        ).all()
        for sm in rows:
            name = names.get(sm.server_id)
            if not name:
                continue
            # #99: a model blocked by its server's availability mode is not advertised.
            if not model_is_available(by_id[sm.server_id], sm.model_id):
                continue
            entries.append(
                AdvertisedEntry(
                    public_id(name, sm.model_id), name, sm.model_id, sm.server_id, [sm], sm.updated_at
                )
            )

    if protocol != ANTHROPIC:
        # The call wants the *user id*: sharing and profile access are per user, never per key
        # (#238's check), which is why a principal object is not threaded through here.
        for profile in await accessible_profiles(db, user_id):
            owner = await db.get(User, profile.owner_id)
            if not owner:
                continue
            # What the pool may claim is what its dispatchable members have in common (#64).
            members = await profile_candidates(db, servers, profile, protocol) if servers else []
            entries.append(
                AdvertisedEntry(
                    public_id(owner.username, profile.name), owner.username, None, None,
                    [sm for _, sm in members], None, profile.strategy.value, True,
                )
            )
    return entries
