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
  and the Messages listing deliberately omits them (#163, ``docs/anthropic.md`` §11);
* the modality facts an id may present are the engine's own ``architecture`` object for a concrete id,
  and for an id several machines answer for, only the modalities every one of them published
  (``advertised_architecture``, #800) — so the listing never promises a feature some member lacks;
* the thinking levels an id takes (``advertised_reasoning_levels``, #1031) are the same intersection read
  from ``ServerModel.reasoning_levels_json`` (#501, #502): what every host serving the id accepts, which
  is what :func:`buncha_ai.reasoning.offered_levels` already decides for the snippet picker, so the wire
  and the picker cannot offer two different menus for one id.

Listing order is preserved — concrete rows in catalog order, then profiles — so the OpenAI shape
keeps the entry order clients have always seen. A concrete public id and a profile public id cannot
collide: server names and usernames share one uniqueness namespace (#207).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..capabilities import merge_views
from ..models import Server, ServerModel, User
from ..names import public_id
from ..reasoning import offered_levels, stored_levels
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
    virtual profile's pool — answer as what every host agrees to: a capability is claimed only when
    every host that answered claims it, denied when any host denies it, and absent while one host has
    not answered (`capabilities.merge_views`, intersection since #800), while the window is the
    smallest across hosts, because routing does not narrow by context and anything larger is a lie
    (#64 comment 5018). An unknown window is ``None`` rather than ``0``, or one engine that
    publishes nothing would drag every bare id's advertised minimum to zero; an unanswered
    capability stays absent rather than ``false``, which is also how the hot path reads it.
    """
    views = [capability_view(sm, protocol) for sm in rows]
    caps = merge_views(views) if len(rows) > 1 else (views[0] if views else {})
    windows = [sm.context_length for sm in rows if sm.context_length is not None]
    return caps, min(windows) if windows else None


# The part of an engine's `architecture` object this router repeats. The rest of what an engine
# publishes there is engine-specific (a tokenizer's key, a rotary setting) and stays in the raw entry
# retrieve passes through: the router only vouches for the two lists a client asks a modality question
# with, and only in the spelling vLLM and Ollama clients read (#800).
MODALITY_KEYS: tuple[str, ...] = ("input_modalities", "output_modalities")


def _engine_architecture(row: ServerModel) -> dict[str, object] | None:
    """The engine's own ``architecture`` object for one row, or None when it published none.

    Read out of the raw listing entry kept at discovery (`meta_json`), which is what the retrieve route
    already merges — so this is not a second fact about the model, it is the same one, now also on the
    listing entry where clients look before they ask (#800). A value that is not an object is treated as
    no value: a string in that slot is an engine this router does not understand, not an empty answer.
    """
    try:
        meta = json.loads(row.meta_json or "{}")
    except (json.JSONDecodeError, TypeError):
        return None
    arch = meta.get("architecture") if isinstance(meta, dict) else None
    return arch if isinstance(arch, dict) else None


def advertised_architecture(rows: list[ServerModel]) -> dict[str, object] | None:
    """The modality facts one advertised id may present, in the engine's own spelling (#800).

    **One row answers for itself, unchanged.** The listing then says exactly what retrieve says for the
    same concrete id — the asymmetry that opened this ticket was an engine's modality list arriving on
    one of three reads and never on the other two.

    **Several rows answer with what every one of them offers.** A pool spans machines whose engines
    disagree, and the maintainer's rule for that is the intersection: *"if a member does not offer a
    feature, it shouldn't be advertised"*. Each of `MODALITY_KEYS` is therefore reported only when every
    row published a list under it, and then only for the modalities all of them listed; the order of the
    first publisher is kept, since a client reading ``["text", "image"]`` is reading a preference order
    and re-sorting it is a change nobody asked for.

    The two answers this deliberately keeps apart are the two the router keeps apart everywhere (#66).
    An **absent** key means nobody in that set said — including the case where one member said and
    another said nothing, because a machine that was never asked is not a machine that agreed. An
    **empty list** means they did speak and share nothing, which is an answer a client can act on: the
    pool as a whole takes no modality in common, whatever any single member can do.

    Returns None when no row published an architecture object at all, so a caller that has nothing to
    say can omit the key rather than invent one.
    """
    published = [arch for arch in (_engine_architecture(sm) for sm in rows) if arch is not None]
    if not published:
        return None
    if len(rows) == 1:
        return published[0]
    merged: dict[str, object] = {}
    for key in MODALITY_KEYS:
        lists = [arch.get(key) for arch in published]
        # Filter-and-count rather than `all(isinstance(...))` over a generator, for two reasons that
        # point the same way. As behaviour they are the same test — a missing value or a non-list both
        # mean the set has not answered the question, and the count below catches either — but
        # narrowing inside `all(...)` is invisible to a static checker, which therefore reads
        # `lists[0]` as `object` and rejects the intersection below (#891). Writing it as a
        # comprehension makes the proof something the checker can see without a cast, and leaves one
        # pass over the values instead of two.
        lists = [v for v in lists if isinstance(v, list)]
        if len(lists) < len(rows):
            # Fewer lists than rows means a member published no value for this key, or published a
            # non-list: an engine this router cannot read.
            continue
        shared = lists[0]
        for other in lists[1:]:
            shared = [item for item in shared if item in other]
        merged[key] = shared
    return merged or None


def advertised_reasoning_levels(rows: list[ServerModel]) -> dict[str, object] | None:
    """The thinking levels one advertised id may offer a caller (#1031), or None when nobody has said.

    #501 read these off the engine and #502 stored them per row, but only the admin surface ever showed
    them, so a client had to hardcode an effort vocabulary the router already knew — and the engine would
    400 the level its template rejects. This is that same stored fact on the wire, with the same names the
    admin row uses: ``levels``, ``default``, ``rejected``, plus ``off`` for the toggle a picker renders.

    The menu is :func:`buncha_ai.reasoning.offered_levels`, unchanged: the levels every host serving this
    id accepts, with anything any host rejects removed, and the off-spelling reported separately. A bare
    id on two machines, or a profile's pool, is the case that makes the intersection necessary — routing
    does not ask the caller which machine answers, so a menu offering a level one host raises on is a
    refusal the router advertised (#503's rule, stated there).

    ``None`` means *nothing known*, and it is kept distinct from ``{"levels": [], …}``, which means an
    engine answered "this template takes none" (#66's rule, the one every advertised key follows).
    ``default`` is reported only when every host that spoke names the same one: two machines with two
    defaults is not one default, and a caller that sets nothing gets whichever machine answers.
    ``rejected`` is the union, because a refusal on any host is a refusal the caller may meet.
    """
    if not rows:
        return None
    views = [stored_levels(row) for row in rows]
    if any(not view.known for view in views):
        return None  # a host that has not answered withdraws the promise, rather than agreeing (#64)
    menu, off = offered_levels(rows)
    defaults = {view.default for view in views if view.default}
    return {
        "levels": menu,
        "off": off,
        "default": next(iter(defaults)) if len(defaults) == 1 else None,
        "rejected": sorted({name for view in views for name in view.rejected}),
    }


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
