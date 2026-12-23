"""Short-lived per-server "last used model" signal (#82).

Models unload on inference engines over time. When a virtual model resolves to a concrete model on
a given server, the pool may name a model that is no longer resident there, so the request fails or
forces a slow reload. This registry remembers, per server, the concrete model that most recently
served a request successfully — a known-good/loaded signal — so virtual-model selection can prefer it
while it is still fresh.

Kept in memory for the hot path (selection reads it directly, never the DB). The signal is
deliberately short-lived: it is a hint about what is *probably still loaded*, not a durable fact, so
it expires on `last_used_model_ttl_s` and simply falls back to normal selection afterwards.
"""
from __future__ import annotations

import statistics
import time
from collections import deque

from ..config import get_settings

# How many clean first-token samples one (server, model) pair keeps for the router-derived load
# estimate (#1102). Bounded so a long-lived process cannot grow with traffic; 51 is large enough
# for a median to ignore a few slow prompts without remembering a machine from hours ago.
_GATE_BASELINE_SAMPLES = 51


class LastUsedRegistry:
    def __init__(self) -> None:
        # server_id -> (model_id, monotonic timestamp of the last successful use)
        self._by_server: dict[int, tuple[str, float]] = {}
        # (server_id, model_id) -> recent first-token waits of turns that did NOT follow a model flip.
        # The in-memory baseline #1102 uses to estimate a gate-less swap's load window. Read and
        # written on the request path only through already-measured values; no engine call.
        self._ttft_baseline: dict[tuple[int, str], deque[int]] = {}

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
        for key in [key for key in self._ttft_baseline if key[0] == server_id]:
            self._ttft_baseline.pop(key, None)

    def clear(self) -> None:
        self._by_server.clear()
        self._ttft_baseline.clear()

    def record_ttft_baseline(self, server_id: int, model_id: str, ttft_ms: int) -> None:
        """Add one clean (non-flip) first-token wait to this pair's in-memory baseline (#1102)."""
        if not model_id or ttft_ms < 0:
            return
        samples = self._ttft_baseline.get((server_id, model_id))
        if samples is None:
            samples = deque(maxlen=_GATE_BASELINE_SAMPLES)
            self._ttft_baseline[(server_id, model_id)] = samples
        samples.append(int(ttft_ms))

    def ttft_baseline(self, server_id: int, model_id: str) -> float | None:
        """Median clean TTFT for this pair, or None when no non-flip turn has been measured yet."""
        samples = self._ttft_baseline.get((server_id, model_id))
        if not samples:
            return None
        return float(statistics.median(samples))

    def gate_estimate_ms(self, server_id: int, model_id: str, ttft_ms: int) -> int | None:
        """A flip row's excess first-token wait over the pair's clean median (#1102).

        None when the pair has no baseline yet — "not estimated", distinct from a real 0 (#66).
        """
        baseline = self.ttft_baseline(server_id, model_id)
        if baseline is None:
            return None
        return max(0, round(ttft_ms - baseline))


last_used_registry = LastUsedRegistry()
