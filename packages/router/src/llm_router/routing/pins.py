"""Connection pinning table (§6.4).

In-memory `(key_id, model) -> (server_id, expires_at)` for the hot path, persisted to
`ConnectionPin` so pins survive a restart. Pins are a preference, never a hard
constraint, and are invalidated immediately when a server goes offline.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ConnectionPin, utcnow


@dataclass
class _Pin:
    server_id: int
    expires_at: float  # wall-clock deadline (time.time())


class PinTable:
    def __init__(self) -> None:
        self._pins: dict[tuple[int, str], _Pin] = {}

    async def load(self) -> None:
        """Reload non-expired pins from the DB (called at startup)."""
        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.exec(select(ConnectionPin))).all()
        now = time.time()
        self._pins.clear()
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

    async def set(self, key_id: int | None, model: str, server_id: int, ttl_s: int) -> None:
        """Set/refresh a pin (TTL reset) in memory and persist it.

        A caller with no key records nothing (#208): ``key_id`` is part of the row's primary key,
        and a single ``(None, model)`` entry would pin every keyless client to whichever server the
        last one happened to reach.
        """
        if key_id is None:
            return
        self._pins[(key_id, model)] = _Pin(server_id, time.time() + ttl_s)
        try:
            factory = get_session_factory()
            async with factory() as session:
                from datetime import timedelta
                expires_at = utcnow() + timedelta(seconds=ttl_s)
                # Atomic upsert on the (key_id, model) primary key. A same-model batch
                # completes concurrently, and a check-then-insert can have two sessions
                # both see "no row" and collide on INSERT with a UNIQUE error.
                stmt = sqlite_insert(ConnectionPin).values(
                    key_id=key_id, model=model, server_id=server_id, expires_at=expires_at
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["key_id", "model"],
                    set_={
                        "server_id": stmt.excluded.server_id,
                        "expires_at": stmt.excluded.expires_at,
                    },
                )
                await session.exec(stmt)
                await session.commit()
        except Exception as exc:  # pragma: no cover - pins are best-effort persistence
            get_logger("pins").warning("pin_persist_failed", error=str(exc))

    def invalidate_server(self, server_id: int) -> None:
        for key in [k for k, p in self._pins.items() if p.server_id == server_id]:
            self._pins.pop(key, None)

    def clear(self) -> None:
        self._pins.clear()


pin_table = PinTable()
