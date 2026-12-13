"""Connection pinning table (§6.4).

In-memory `(key_id, model) -> (server_id, expires_at)` for the hot path, persisted to
`ConnectionPin` so pins survive a restart. Pins are a preference, never a hard
constraint, and are invalidated immediately when a server goes offline.

**The flip window is honoured on the write (#643).** `set` refuses to move a pin while
`pin_flip_cooldown_s` is running for that `(key, model)`, so the setting bounds how often the client
*is* flipped rather than how often the shadow *reports* one. The window belongs to
`routing/displacement.py` (#352's shadow arms it); this table only asks it whether it is running, and
counts the refusals there so `GET /admin/api/v1/pins` can say whether the limit has bitten. The cost
the maintainer accepted is a pin that points at a machine the client is not currently served on — stale
by design, bounded by `pin_ttl_s`, which the hold does not refresh.

**The persist is deferred and coalesced (#396).** `set` writes memory and records the row; the
`log_writer` background task upserts whatever has piled up on its next tick, and shutdown flushes
the rest. `set` used to open its own session inside `_complete_success`, which made every completed
dispatch a second writer competing for SQLite's one write slot: on a 55 req/s sim run **243 of
20,000 served requests — 1.2 % — logged `pin_persist_failed` and lost the pin**, while the client
got a normal answer. Coalescing by `(key_id, model)` is what makes the moved write better rather
than merely elsewhere: a same-model batch re-pins one key to one machine on every completion, and
500 of those now go out as one statement.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ConnectionPin, utcnow
from . import displacement

# How many pins the admin read lists (#394). The count is the diagnostic — "did my arm pin
# anything" — and a run that finds 5,000 pins on a shared fleet is not reading them one by one,
# so the answer is the number plus a head of the list, with `truncated` saying the rest exists.
PIN_PREVIEW_LIMIT = 200


@dataclass
class _Pin:
    server_id: int
    expires_at: float  # wall-clock deadline (time.time())


@dataclass
class _Row:
    """A pin row the database has not been given yet: the `ConnectionPin` payload, minus the key."""

    server_id: int
    expires_at: datetime  # UTC, the column's own type


@dataclass
class PinEntry:
    """One live pin, in the units an operator reads (#394)."""

    key_id: int
    model: str
    server_id: int
    expires_in_s: float  # wall-clock seconds left, never an absolute deadline to diff against a clock


@dataclass
class PinPreview:
    """What the pin table holds right now (#394).

    `live` is what routing would honour; `pending` is what has been queued for the database but not
    written yet (#396's deferral). They differ for a reason, and a run checking whether its own arm
    pinned anything must see both: a pin in `pending` and not yet in the table is still a pin that
    will jump a server.
    """

    live: int
    pending: int
    pins: list[PinEntry]
    truncated: bool


class PinTable:
    def __init__(self) -> None:
        self._pins: dict[tuple[int, str], _Pin] = {}
        self._pending: dict[tuple[int, str], _Row] = {}

    async def load(self) -> None:
        """Reload non-expired pins from the DB (called at startup).

        Also drops anything still queued for the database: a `load` is the process adopting the
        database's state, and a row that never got written belongs to no state anyone can see.
        Tests reset through here, which is why buffered pins cannot survive it either.
        """
        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.exec(select(ConnectionPin))).all()
        now = time.time()
        self._pins.clear()
        self._pending.clear()
        for row in rows:
            deadline = row.expires_at.timestamp()
            if deadline > now:
                self._pins[(row.key_id, row.model)] = _Pin(row.server_id, deadline)

    def get(self, key_id: int | None, model: str) -> int | None:
        """The server pinned to (key, model). A caller with no key holds no pin (#208): the pair
        *is* the pin's identity, so keyless strangers must not inherit each other's server."""
        if key_id is None:
            return None
        pin = self._pins.get((key_id, model))
        if pin is None:
            return None
        if pin.expires_at <= time.time():
            self._pins.pop((key_id, model), None)
            return None
        return pin.server_id

    def holds(self, server_id: int, model: str) -> bool:
        """Is any live pin holding this server for this model (#344)?

        #344's rule is that a resident model a client is pinned to is not "unused": that client's
        next turn expects this machine's cache, and pushing the model out spends it. The pin is still
        a preference, not a guarantee (§6.4) — this answers whether the router is *allowed* to treat
        the model as free, and the shadow records the refusal when it is not.

        A scan over the live pins rather than a key lookup, because the question is about the machine
        and no caller key identifies it. Bounded the same way `invalidate_server` already is, by the
        number of unexpired pins. Expired entries are swept by `get`, so this reads stale pins as
        absent without mutating the table.
        """
        now = time.time()
        return any(
            pin.server_id == server_id and key[1] == model and pin.expires_at > now
            for key, pin in self._pins.items()
        )

    def set(self, key_id: int | None, model: str, server_id: int, ttl_s: int) -> bool:
        """Set/refresh a pin (TTL reset) in memory, and queue its row. No database work.

        Returns True when the pin was written, False when it was **held where it is** (#643). The
        answer matters to the caller only as a fact, not as a decision to make: the two completion
        handlers call this after a served response and do nothing with it, because #643's ruling is
        that the hold is the behaviour rather than something a request path negotiates.

        **The flip window is honoured here (#643).** While `pin_flip_cooldown_s` is running for this
        `(key, model)` — armed by #352's shadow on a `displaced` verdict, in `displacement.note` — a
        response that completed on a machine **other than the one pinned** does not move the pin. The
        setting's own copy says the pair is "left where they are" inside the window, and #352's rule
        is that a flip is acceptable only "within some reasonable limit so the flip flopping doesn't
        occur every few seconds"; until this the limit stopped the shadow from *reporting* a second
        flip and let the completion path *make* one, so the knob could not be tuned to reduce the
        churn it names. The maintainer ruled the write follows the clock (#643 Option A) and accepted
        its cost: during the window the pin can point at a machine the client is not being served on,
        stale by design, bounded by `pin_ttl_s` because nothing here refreshes it.

        Two cases deliberately still write:

        * the response came from the pinned machine — that is the pin working, a TTL refresh, not a
          flip, and refusing it would let a healthy affinity expire on a busy client;
        * there is no live pin at all — with nothing to keep, recording where the client actually is
          restores affinity rather than moving it, and the window is not re-armed by a write. Only a
          `displaced` verdict re-arms it (#352 item 3: a flip must not be re-armed while the client is
          still being displaced), so a pair moves at most once per window either way.

        Synchronous and database-free on purpose (#396): this runs at the end of a dispatch, and it
        used to spend its own `INSERT` there. A file-backed SQLite deployment has one write slot, and
        the dispatch's own session is still open when this returns, so the two writers contended —
        and the loser logged `pin_persist_failed` and lost the pin on a request the client was
        happily reading. Now the request path writes a dict, and `flush_pending` writes the table.

        A caller with no key records nothing (#208): ``key_id`` is part of the row's primary key,
        and a single ``(None, model)`` entry would pin every keyless client to whichever server the
        last one happened to reach.
        """
        if key_id is None:
            return False
        current = self._pins.get((key_id, model))
        if (current is not None and current.server_id != server_id
                and current.expires_at > time.time()
                and displacement.cooldown_remaining_s(key_id, model) > 0.0):
            held = displacement.note_pin_write_held()
            get_logger("pins").debug(
                "pin_flip_write_held", key_id=key_id, model=model,
                kept_server_id=current.server_id, served_server_id=server_id,
                remaining_s=round(displacement.cooldown_remaining_s(key_id, model), 1),
                held_total=held,
            )
            return False
        self._pins[(key_id, model)] = _Pin(server_id, time.time() + ttl_s)
        # Last write wins on the queue's own key, which is the row's primary key: 500 completions of
        # one same-model batch coalesce into the one row that expresses them.
        self._pending[(key_id, model)] = _Row(server_id, utcnow() + timedelta(seconds=ttl_s))
        return True

    async def flush_pending(self, chunk: int = 500) -> int:
        """Persist queued pin rows in batches of `chunk`. Returns the number of rows written.

        Called by the `log_writer` background task and at shutdown — the only writers of this table,
        which is the point: one task holds the write slot instead of every completing request
        contending for it (#396).

        **A failed batch stays queued.** The rows go back into `_pending` (under any write made while
        the flush was in flight), so a database that is briefly locked costs a pin its *durability*,
        not the pin — which is exactly the distinction the 1.2 % failure rate blurred. The queue is
        keyed by `(key_id, model)` and holds no more than the live pins, so a wedged database cannot
        make it grow.

        Rows that expired while queued are dropped rather than written: `load` would skip them, and
        `get` would, so writing them would only accrue dead rows.
        """
        if not self._pending:
            return 0
        batch, self._pending = self._pending, {}
        now = utcnow()
        entries = [(key, row) for key, row in batch.items() if row.expires_at > now]
        if not entries:
            return 0
        written = 0
        for start in range(0, len(entries), chunk):
            part = entries[start:start + chunk]
            try:
                await self._upsert(part)
            except Exception as exc:  # database busy, schema gate, disk: keep them queued
                get_logger("pins").warning(
                    "pin_persist_failed", rows=len(entries) - written, written=written, error=str(exc)
                )
                # Re-queue everything the database never got — this part and every part after it,
                # since the loop stopped here. Anything recorded while the flush was in flight is
                # newer than this batch, so `setdefault` keeps that newer write instead of the older.
                for key, row in entries[start:]:
                    self._pending.setdefault(key, row)
                return written
            written += len(part)
        return written

    @staticmethod
    async def _upsert(entries: list[tuple[tuple[int, str], _Row]]) -> None:
        """One multi-row atomic upsert for `entries`, on the `(key_id, model)` primary key."""
        factory = get_session_factory()
        async with factory() as session:
            # `ON CONFLICT DO UPDATE`, not check-then-insert: two writers, or a restart racing a
            # flush, would otherwise collide on the primary key with a UNIQUE error.
            stmt = sqlite_insert(ConnectionPin).values([
                {"key_id": key_id, "model": model,
                 "server_id": row.server_id, "expires_at": row.expires_at}
                for (key_id, model), row in entries
            ])
            stmt = stmt.on_conflict_do_update(
                index_elements=["key_id", "model"],
                set_={
                    "server_id": stmt.excluded.server_id,
                    "expires_at": stmt.excluded.expires_at,
                },
            )
            await session.exec(stmt)
            await session.commit()

    def invalidate_server(self, server_id: int) -> None:
        """Drop this server's pins — from memory, and from what is queued for the database.

        Both halves are needed (#396): a row still waiting to be written would otherwise arrive
        after the server had been forgotten, and `load` at the next restart would hand the
        preference straight back.
        """
        for key in [k for k, p in self._pins.items() if p.server_id == server_id]:
            self._pins.pop(key, None)
        for key in [k for k, r in self._pending.items() if r.server_id == server_id]:
            self._pending.pop(key, None)

    def preview(self, limit: int = PIN_PREVIEW_LIMIT) -> PinPreview:
        """What the table holds right now, newest deadline first (#394).

        The read that makes a contaminated routing measurement visible instead of merely avoidable.
        #394 measured the failure: arm B of a two-arm A/B chose exactly what arm A chose because
        arm A's dispatch had pinned the shared client key to that server, and the pin then jumped
        that server to the front of arm B's candidate list for `pin_ttl_s`. Nothing outside this
        process could see the pin, so the run looked like a result.

        Expired pins are read as absent rather than swept — `get` sweeps on its own path, and a
        diagnostic must not change what routing sees. `pending` is counted whole and listed not at
        all: it is the queue's size that tells a run whether its pins have reached the table, and
        each queued row carries no deadline anyone would act on.
        """
        now = time.time()
        live = [(key, pin) for key, pin in self._pins.items() if pin.expires_at > now]
        live.sort(key=lambda item: item[1].expires_at, reverse=True)
        shown = [
            PinEntry(key_id=key[0], model=key[1], server_id=pin.server_id,
                     expires_in_s=round(pin.expires_at - now, 1))
            for key, pin in live[:limit]
        ]
        return PinPreview(live=len(live), pending=len(self._pending), pins=shown,
                          truncated=len(live) > limit)

    def clear(self) -> None:
        self._pins.clear()
        self._pending.clear()

    async def clear_persisted(self) -> int:
        """Delete every persisted pin row, returning how many (#394).

        Paired with `clear` by the admin route, and the pairing is the point: `clear` alone would
        leave the rows behind, and `load` at the next restart would hand back exactly the pins the
        operator had just dropped. A pin is a preference, never a constraint (§6.4), so dropping
        one costs a caller its affinity and nothing else — which is what makes a global drop safe
        for an admin to ask for.
        """
        factory = get_session_factory()
        async with factory() as session:
            result = await session.exec(delete(ConnectionPin))
            await session.commit()
            return int(result.rowcount or 0)


pin_table = PinTable()
