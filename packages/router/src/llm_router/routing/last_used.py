"""Short-lived per-server "last used model" signal (#82).

Models unload on inference engines over time. When a virtual profile resolves to a concrete model on
a given server, the pool may name a model that is no longer resident there, so the request fails or
forces a slow reload. This registry remembers, per server, the concrete model that most recently
served a request successfully — a known-good/loaded signal — so virtual-model selection can prefer it
while it is still fresh.

Kept in memory for the hot path (selection reads it directly, never the DB). The signal is
deliberately short-lived: it is a hint about what is *probably still loaded*, not a durable fact, so
it expires on `last_used_model_ttl_s` and simply falls back to normal selection afterwards.
"""
from __future__ import annotations

import time

from ..config import get_settings


class LastUsedRegistry:
    def __init__(self) -> None:
        # server_id -> (model_id, monotonic timestamp of the last successful use)
        self._by_server: dict[int, tuple[str, float]] = {}

    def record(self, server_id: int, model_id: str, *, now: float | None = None) -> None:
        """Mark `model_id` as the model this server most recently served successfully."""
        if not model_id:
            return
        self._by_server[server_id] = (model_id, now if now is not None else time.monotonic())

    def peek(self, server_id: int, *, now: float | None = None, ttl_s: int | None = None) -> str | None:
        """The server's last used model, or None if absent or aged out.

        `now` / `ttl_s` are injectable so expiry can be reasoned about deterministically (tests);
        production callers pass neither and use the wall clock plus the configured TTL.
        """
        entry = self._by_server.get(server_id)
        if entry is None:
            return None
        model, ts = entry
        ttl = ttl_s if ttl_s is not None else get_settings().last_used_model_ttl_s
        current = now if now is not None else time.monotonic()
        if current - ts > ttl:
            del self._by_server[server_id]
            return None
        return model

    def drop(self, server_id: int) -> None:
        self._by_server.pop(server_id, None)

    def clear(self) -> None:
        self._by_server.clear()


last_used_registry = LastUsedRegistry()
