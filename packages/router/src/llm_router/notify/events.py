"""Router event catalog (#110): the events the notification bus carries.

Catalog — the notification-relevant facts the router core emits, independent of who
delivers them:

- ``server_status_changed``: any health-status transition of a server
  (online↔degraded↔offline). Emitted from every status-mutating site — the health
  loop's degraded rule (§11), discovery's recovery to online, and the tunnel link
  going up/down (§4) — and only when the status actually *changes*, so "a server went
  offline" and "it came back" are one event type carrying the old/new status pair.
- ``traffic_spike``: a surge in proxied request rate, detected by notify/detector.py
  against a trailing baseline.
- ``user_registration_pending``: a public signup parked for admin approval (§10.4).

Provider-facing contract: every event satisfies the ``NotifyEvent`` protocol
(``event_name``, ``payload()``, ``headline()``). Providers code against the protocol,
so catalog entries can grow without touching any provider — and any object that
satisfies it (a test double, a custom integration) can travel on the bus unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@runtime_checkable
class NotifyEvent(Protocol):
    """Structural contract every catalog event satisfies."""

    @property
    def event_name(self) -> str: ...

    def payload(self) -> dict[str, object]: ...

    def headline(self) -> str: ...


@dataclass(frozen=True)
class ServerStatusChanged:
    server_id: int
    server_name: str
    old_status: str
    new_status: str

    @property
    def event_name(self) -> str:
        return "server_status_changed"

    def payload(self) -> dict[str, object]:
        return {
            "server_id": self.server_id,
            "server_name": self.server_name,
            "old_status": self.old_status,
            "new_status": self.new_status,
        }

    def headline(self) -> str:
        return f"Server '{self.server_name}' {self.old_status} → {self.new_status}"


@dataclass(frozen=True)
class TrafficSpike:
    window_s: int
    requests: int
    baseline_rpm: float
    factor: float

    @property
    def event_name(self) -> str:
        return "traffic_spike"

    def payload(self) -> dict[str, object]:
        return {
            "window_s": self.window_s,
            "requests": self.requests,
            "baseline_rpm": self.baseline_rpm,
            "factor": self.factor,
        }

    def headline(self) -> str:
        return (
            f"Traffic spike: {self.requests} requests in {self.window_s}s "
            f"(vs baseline {self.baseline_rpm}/min, factor {self.factor}×)"
        )


@dataclass(frozen=True)
class UserRegistrationPending:
    username: str

    @property
    def event_name(self) -> str:
        return "user_registration_pending"

    def payload(self) -> dict[str, object]:
        return {"username": self.username}

    def headline(self) -> str:
        return f"New signup awaiting approval: '{self.username}'"
