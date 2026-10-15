"""Connection pinning table (§6.4).

In-memory `(key_id, model) -> (server_id, expires_at)` for the hot path, persisted to
`ConnectionPin` so pins survive a restart. Pins are a preference, never a hard
constraint, and are invalidated immediately when a server goes offline.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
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

    def get(self, key_id: int, model: str) -> int | None:
        pin = self._pins.get((key_id, model))
        if pin is None:
            return None
        if pin.expires_at <= time.time():
            self._pins.pop((key_id, model), None)
            return None
        return pin.server_id

    async def set(self, key_id: int, model: str, server_id: int, ttl_s: int) -> None:
        """Set/refresh a pin (TTL reset) in memory and persist it."""
        self._pins[(key_id, model)] = _Pin(server_id, time.time() + ttl_s)
        try:
            factory = get_session_factory()
            async with factory() as session:
                from datetime import timedelta
                existing = (await session.exec(
                    select(ConnectionPin).where(
                        ConnectionPin.key_id == key_id, ConnectionPin.model == model
                    )
                )).first()
                expires_at = utcnow() + timedelta(seconds=ttl_s)
                if existing is None:
                    session.add(ConnectionPin(
                        key_id=key_id, model=model, server_id=server_id, expires_at=expires_at
                    ))
                else:
                    existing.server_id = server_id
                    existing.expires_at = expires_at
                    session.add(existing)
                await session.commit()
        except Exception as exc:  # pragma: no cover - pins are best-effort persistence
            get_logger("pins").warning("pin_persist_failed", error=str(exc))

    def invalidate_server(self, server_id: int) -> None:
        for key in [k for k, p in self._pins.items() if p.server_id == server_id]:
            self._pins.pop(key, None)

    def clear(self) -> None:
        self._pins.clear()


pin_table = PinTable()
