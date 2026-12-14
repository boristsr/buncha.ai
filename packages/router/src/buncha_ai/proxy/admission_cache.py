"""The in-process cache behind admission's read-set (#630).

Every `/v1` request re-reads the same three facts from SQLite: the fleet's live `Server` rows, the
`ServerUser` grant rows for the caller's account, and the `ServerModel` rows for the model id being
asked for. #530's F3 measured that read at 7.0 % + 4.3 % of GIL samples — `Session.exec` alone sat at
42 % inclusive — and the ceiling of removing it entirely was 191.2 → 292.6 req/s on the box-anon rig.

The 1 s TTL used to measure that ceiling was a probe of the cost, not a proposal (#630). Admission
answers must not lag a write: an answer served from a stale read-set routes on a fact that stopped
being true, which is a correctness bug with a security shape — a machine shared away still serving, a
parked owner's fleet still routable, a blocked model still a candidate. So this cache has **no clock**.
It is invalidated by the writes that change what admission may answer, and nothing else (#630's ruling
of 2026-12-13: all of them invalidate; #227's "one beat stale" ruling stays where it was, on ranking).

**What is cached.** Detached copies of the rows — :func:`detach` — never the live ORM objects, so a
cached row cannot be flushed into a consumer's session or mutated by one. The rule logic stays in
`proxy/eligibility.py`; this module replaces only the reads.

**What invalidates it.** Any write to a `Server`, `ServerModel` or `ServerUser` row — an insert, a delete,
a bulk statement, or a flush that actually changes a value. Not a list of the columns eligibility reads:
the rows this cache hands out are also what the door reads `max_concurrent` and `backoff_until` from and
what the scheduler reads `single_model_mode` from, so a row cached with a stale one of those is a routing
decision on a fact that stopped being true (#630's ruling point 1: all of them invalidate — sharing #141,
`Server.enabled` #33, availability mode and block-list #99, a discovery cycle that moves
`ServerModel.status`, a tombstone #88).

**What does not.** A write that changes nothing: discovery assigns `status` and `last_seen_at` on every
cycle, and an assignment whose value is unchanged issues no UPDATE and empties nothing, because the hook
asks SQLAlchemy's own question (`get_history(...).has_changes()`) and the two judgements agree by
construction. `User` rows are not watched either, which is a boundary rather than an oversight: #292's
parked-owner read is its own cache with a bound the maintainer has already ruled (asked once per ≤60 s,
flushed by both account write paths — #395, and #168 gap 4 for another worker's view), and tightening that
window from here would be a reversal. Revoking a key is not this cache's job either: it stops at the key
cache's eviction on both revoke surfaces (`auth/keys.py`, #449), so a dead key never reaches a read-set.
Routing settings are not read here at all: eligibility answers from rows and account state, and
residency/warmth/queue decisions read `get_settings()` later in the request, so a `Setting` write bumps
nothing (#630's third bullet, said in code rather than assumed). Virtual-profile rows are outside this
ticket's read-set.

**How it sees every write.** Two ORM hooks on the sync `Session` class, which is what every session in
the process is, including the async ones: `after_flush` inspects the objects a flush modified (#395's
discipline of naming the write paths, widened to "no write path can forget to say so"), and
`do_orm_execute` catches ORM bulk `update()`/`delete()` statements, which do **not** appear in
`session.deleted` at flush — measured, while writing this. A bulk statement empties the entries for the
tables it names rather than trying to reason about which rows it hit.

**How a concurrent write cannot leave a stale entry.** A reader records the generation before it queries
and stores its result only while that generation is still current. A relevant write advances it twice —
at its flush, and again at its commit — because the two bumps close different windows: the first refuses a
read that had already queried the old snapshot when the write began, and the second refuses a read that
stamped while the write was flushed-but-uncommitted, which still saw the old rows. With no clock, a
store of either kind would be served for the life of the process. Which transaction a bump belongs to is
recorded on `session.info`, not in a global flag, because two write transactions can be open on this
event loop at once. The tests `test_a_write_that_commits_mid_read_cannot_be_replaced_by_that_read` and
`test_a_read_stamped_while_a_write_is_uncommitted_is_not_stored` in
`tests/test_admission_cache_invalidation.py` hold both halves.

**Multi-worker deployments.** This cache is per-process, as every other in-process structure here is
(`docs/routing.md` §13, and `docs/security.md` on the key cache). A write invalidates the worker that
performed it; other workers are not told, and with no clock they keep their cached read-set until they
run such a write themselves or restart. That is a weaker cross-worker property than the ≤60 s lookup
TTL the principal and parked-owner caches accept (#168 gap 4), and closing it needs shared state, which
#530 §13 rules out for the per-process guards. A cross-worker bound is a decision, not something this
module should choose silently — recorded on #630.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.orm.attributes import get_history

from ..models import Server, ServerModel

# The tables whose rows admission answers from. A write to any of them invalidates the entries that
# depend on it.
#
# These three are invalidated on **any** column change, not on a list of the columns eligibility reads.
# That is deliberate and it is the conservative half of #630's ruling (point 1, "all of those invalidate"):
# the rows handed out by this cache are not only consulted by eligibility — the door reads `max_concurrent`
# and `backoff_until` off them, the scheduler reads `single_model_mode`, and a row cached with a stale one
# of those is a routing decision on a fact that stopped being true, with no clock to correct it. Naming the
# eligibility columns would have been narrower and wrong.
#
# What that costs is measured, not assumed: the periodic writers are discovery and the health beat, which
# change a row at most once per interval per machine, so an invalidation there is one extra read per beat
# rather than one per request. `test_a_periodic_row_write_costs_one_refill_and_no_more` holds that.
#
# `User` is deliberately **not** watched. #292's parked-owner read is a separate cache with a bound the
# maintainer has already ruled: asked once per ≤60 s, and flushed by both account write paths (#395, and
# #168 gap 4 for the view another worker has). Invalidating it from here would tighten a ruled window to
# zero — a reversal, and it would break `test_owner_gate_cache.py`, whose whole point is that a row no
# write path touched is bounded by the window. #630's cache holds no copy of that fact, so it adds no lag
# of its own: the bound an out-of-band account flip has after this change is the bound it had before.
_WATCHED = frozenset({"server", "servermodel", "serveruser", "userblacklist"})

# --------------------------------------------------------------------------- generations
# A reader stamps `_generation` before it queries and may store only while that stamp is still current.
# A relevant write advances the counter **twice**: once when it flushes, and once when it commits. The
# two bumps close two different windows, and one without the other is not enough:
#
# * a read that stamped before the flush and stores after it is refused by the first bump — otherwise
#   the entry it saves was taken from the pre-write snapshot, and the `_drop` below would be overwritten
#   by the very read that had already started;
# * a read that stamps *after* the flush, while the write is still uncommitted, still sees the old rows
#   (SQLite shows committed state only), and would then store them under the current generation — the
#   commit bump is what makes that stamp stale too.
#
# Which transaction a bump belongs to is recorded on `session.info`, not in a global flag: two write
# transactions can be open at once on this event loop, and an unrelated session's commit must not be the
# one that clears this one's window. `_in_flight` counts them for `stats()` only — nothing here decides
# anything from it.
_generation = 0
_in_flight = 0
_WRITE_NOTED = "admission_cache_write"

_fleet: list[Server] | None = None
_grants: dict[int, frozenset[int]] = {}
# #691: user id -> (excluded server ids, excluded owner ids). Read by `authorized_servers` on every
# admission, so it takes the same discipline as the grants beside it: cached, and invalidated by the
# write hook for `userblacklist` rather than by the handler remembering to. Without the entry a warm
# admission issued one query per request, which is the cost #395/#630's cache exists to remove.
_blacklists: dict[int, tuple[frozenset[int], frozenset[int]]] = {}
# model id -> (rows fetched for one candidate set, that candidate set). See `store_if_current`.
_models: dict[str, tuple[list[ServerModel], frozenset[int]]] = {}


def detach(row: Any) -> Any:
    """A plain copy of a loaded row: the same field values, no ORM state.

    `model_copy()` keeps `_sa_instance_state`, which pins the copy to the session that loaded it — and
    a later `session.add()` of that copy raises `InvalidRequestError: already attached to session`.
    Dropping the state yields a value that reads exactly like the row and can neither be flushed into a
    consumer's session nor mutated into the cache: SQLAlchemy refuses to attach it at all
    (`UnmappedInstanceError`), which is the property a cache of admission rows wants. Measured 5 µs per
    row against 330 µs for the select it replaces, on a one-row fleet; a 20-row fleet costs ~0.1 ms.
    """
    obj = type(row).__new__(type(row))
    obj.__dict__ = {key: value for key, value in row.__dict__.items() if key != "_sa_instance_state"}
    return obj


# --------------------------------------------------------------------------- reads
def begin_read() -> int:
    """The generation this read is answering from; hand it to :func:`store_if_current`."""
    return _generation


def store_if_current(
    stamp: int,
    *,
    fleet: list[Server] | None = None,
    grants: dict[int, frozenset[int]] | None = None,
    blacklists: dict[int, tuple[frozenset[int], frozenset[int]]] | None = None,
    models: tuple[str, list[ServerModel], frozenset[int]] | None = None,
) -> None:
    """Store what a read fetched — unless a write began or finished while it was in flight.

    The stamp is checked here and not at the start of the read because that is the whole rule: an
    answer taken from the pre-write snapshot must not become the cached answer after that write began,
    and an answer read while a write was uncommitted must not survive that write's commit. Skipping a
    store costs one more read; storing anyway costs a permanently wrong entry, because there is no
    clock to age it out.

    A model entry is stored with the candidate set it was fetched for, because eligibility's envelope
    differs per caller and a row-set fetched for a narrower one cannot answer for a machine outside it.
    """
    global _fleet
    if stamp != _generation:
        return
    if fleet is not None:
        _fleet = fleet
    if grants is not None:
        _grants.update(grants)
    if blacklists is not None:
        _blacklists.update(blacklists)
    if models is not None:
        model_id, rows, fetched_for = models
        _models[model_id] = (rows, fetched_for)


def cached_fleet() -> list[Server] | None:
    if _fleet is None:
        return None
    return [detach(row) for row in _fleet]


def cached_grants(user_id: int) -> frozenset[int] | None:
    return _grants.get(user_id)


def cached_blacklist(user_id: int) -> tuple[frozenset[int], frozenset[int]] | None:
    """The caller's exclusions — `(server ids, owner ids)` — when an earlier admission read them."""
    return _blacklists.get(user_id)


def cached_models(model_id: str, server_ids: frozenset[int]) -> list[ServerModel] | None:
    """The rows for `model_id`, when a stored entry covers every server being asked about now."""
    entry = _models.get(model_id)
    if entry is None:
        return None
    rows, fetched_for = entry
    if not server_ids <= fetched_for:
        return None
    return [detach(row) for row in rows if row.server_id in server_ids]


# --------------------------------------------------------------------------- invalidation
def invalidate_fleet() -> None:
    global _fleet
    _fleet = None


def invalidate_grants(user_id: int | None = None) -> None:
    if user_id is None:
        _grants.clear()
    else:
        _grants.pop(user_id, None)


def invalidate_blacklist(user_id: int | None = None) -> None:
    if user_id is None:
        _blacklists.clear()
    else:
        _blacklists.pop(user_id, None)


def invalidate_models(model_id: str | None = None) -> None:
    if model_id is None:
        _models.clear()
    else:
        _models.pop(model_id, None)


def clear() -> None:
    """Empty every entry and reset the generations: test isolation (#148), and the safe default."""
    global _fleet, _generation, _in_flight
    _fleet = None
    _grants.clear()
    _blacklists.clear()
    _models.clear()
    _generation = 0
    _in_flight = 0


def stats() -> dict[str, Any]:
    """What is cached right now — for the re-measurement the ruling asks for, and for a test."""
    return {
        "generation": _generation,
        "writes_in_flight": _in_flight,
        "fleet_rows": -1 if _fleet is None else len(_fleet),
        "grant_accounts": len(_grants),
        "model_keys": len(_models),
    }


def _drop(tables: set[str]) -> None:
    """Throw away the entries the given tables decide."""
    if "server" in tables:
        # A fleet change invalidates the grant view too: `granted` is read to decide whether *this*
        # caller may use a machine, and a server that moved owner or came back is that answer.
        invalidate_fleet()
        invalidate_grants()
    if "serveruser" in tables:
        invalidate_grants()
    if "servermodel" in tables:
        invalidate_models()
    if "userblacklist" in tables:
        invalidate_blacklist()


# --------------------------------------------------------------------------- the write hooks
_COLUMN_KEYS: dict[str, tuple[str, ...]] = {}


def _table_of(obj: Any) -> str | None:
    return getattr(getattr(obj, "__table__", None), "name", None)


def _mapped_columns(obj: Any) -> tuple[str, ...]:
    """The column names of this class, cached per class: a flush can carry a whole fleet's rows."""
    name = type(obj).__name__
    keys = _COLUMN_KEYS.get(name)
    if keys is None:
        table = getattr(obj, "__table__", None)
        keys = tuple(table.columns.keys()) if table is not None else ()
        _COLUMN_KEYS[name] = keys
    return keys


def _wrote(obj: Any) -> bool:
    """Did this flush write a value on this row?

    Checked against history rather than against "the object was assigned to": discovery assigns
    `status` and `last_seen_at` every cycle, and an assignment that changes nothing writes nothing, so
    it must not empty the cache. `get_history` is the question SQLAlchemy itself asks before issuing the
    UPDATE, which makes the two judgements agree by construction.
    """
    if obj.__dict__.get("_sa_instance_state") is None:
        return False
    return any(get_history(obj, key).has_changes() for key in _mapped_columns(obj))


def _after_flush(session: SyncSession, _flush_context: Any) -> None:
    """Say what a flush changed, from the rows it changed.

    `after_flush` is the only point that sees every ORM write in the process without each write path
    having to remember to call something — which is #395's `clear_owner_gate_cache()` discipline with
    the forgetting removed. Reads of `session.new` / `.deleted` / `.dirty` here are the documented ones
    (the flush context is a unit-of-work record, not a container of objects).
    """
    tables: set[str] = set()
    for obj in session.new:
        name = _table_of(obj)
        if name in _WATCHED:
            tables.add(name)
    for obj in session.deleted:
        name = _table_of(obj)
        if name in _WATCHED:
            tables.add(name)
    for obj in session.dirty:
        name = _table_of(obj)
        if name in _WATCHED and _wrote(obj):
            tables.add(name)
    if tables:
        _note_write(session, tables)


def _after_commit(session: SyncSession) -> None:
    """Publish the write, and mint the generation that reads after it will fill.

    This is the second bump, and the one that closes the window the first cannot: a read that stamped
    while this transaction was flushed-but-uncommitted saw the old rows, and its stamp would otherwise
    still be current when it stores. Committing makes that stamp stale.
    """
    global _generation, _in_flight
    if session.info.pop(_WRITE_NOTED, False):
        _generation += 1
        _in_flight = max(0, _in_flight - 1)


def _after_rollback(session: SyncSession) -> None:
    """Nothing was published after all (#175's cancel path).

    The generation this transaction bumped stays bumped, and the entries it dropped stay dropped: a read
    that started before the rollback and stores after it is still refused, which costs one extra query
    rather than a judgement about what the flush had and had not touched. Reads stamped after the
    rollback are current again, and their rows are the truth the rollback restored.
    """
    global _in_flight
    if session.info.pop(_WRITE_NOTED, False):
        _in_flight = max(0, _in_flight - 1)


def _note_write(session: SyncSession, tables: set[str]) -> None:
    """A write that changes what admission answers has begun in this session.

    Advances the generation so an in-flight read cannot store what it read, drops the entries these
    tables decide, and records on the session that its commit still has to publish this. The flag lives
    on `session.info` because two write transactions can be open at once here: a global flag would let
    an unrelated session's commit end this one's window.
    """
    global _generation, _in_flight
    _generation += 1
    if not session.info.get(_WRITE_NOTED):
        session.info[_WRITE_NOTED] = True
        _in_flight += 1
    _drop(tables)


def _do_orm_execute(state: Any) -> None:
    """ORM bulk `update()`/`delete()` statements bypass the flush entirely.

    Measured while writing this: `await db.exec(delete(ServerUser).where(...))` — the sharing rewrite
    in `admin/servers.py`, the cascade in `admin/cascade.py`, and the server tombstone in
    `admin/web.py` — produces **no** `session.deleted` entry at flush, so a hook that watched only
    flushes would keep answering from grants that had just been deleted. A statement is not narrowed to
    the rows it matches: the cost of guessing wrong in the conservative direction is one extra read.
    """
    if not (state.is_update or state.is_delete):
        return
    statement = state.statement
    table = getattr(statement, "table", None)
    name = getattr(table, "name", None)
    if name not in _WATCHED:
        return
    _note_write(state.session, {name})


_registered = False


def register_write_hooks() -> None:
    """Watch every session in this process, whichever engine it uses.

    A class-level listener on the sync `Session` applies to all sessions — the ones the request path
    opens, the ones background tasks open, and the async ones (`sqlmodel`'s `AsyncSession` wraps a sync
    session and does not accept ORM events itself). Idempotent: startup and the test world both call it.
    """
    global _registered
    if _registered:
        return
    event.listen(SyncSession, "after_flush", _after_flush)
    event.listen(SyncSession, "after_commit", _after_commit)
    event.listen(SyncSession, "after_rollback", _after_rollback)
    event.listen(SyncSession, "do_orm_execute", _do_orm_execute)
    _registered = True
