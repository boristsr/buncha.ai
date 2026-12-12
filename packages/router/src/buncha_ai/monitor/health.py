"""Health checks (§11).

A periodic probe (`GET /v1/models` through each server's transport) doubles as model
discovery. Liveness differs by mode:

- **Tunnel**: liveness is the WebSocket itself — the endpoint marks a server offline
  after 45 s of silence (§4). The health probe only runs while the WS is online, and it
  detects an *engine* that is down inside a live tunnel.
- **Direct**: the probe is the liveness source.

Either way, `health_failure_threshold` consecutive probe failures mark a server
`degraded` (excluded from routing); the next success returns it to `online`. A single
blip never flaps a server out of routing.

Before any probe, the cycle re-runs the engine-address guard (#289): every direct row in rotation
gets one DNS lookup and the same verdict the save-time guard would give it today, and a row whose
address has moved somewhere policy forbids is taken out of rotation instead of dialed. See
`admin.engine_policy.enforce_engine_addresses` for why it belongs here and not on the request path.
"""
from __future__ import annotations

import asyncio

from sqlmodel import select

from ..admin.engine_policy import enforce_engine_addresses
from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ConnectMode, Server, ServerStatus
from ..proxy.backoff import advance_backoff, record_probe_failure, reset_backoff
from ..proxy.discovery import (
    HEALTH_CAUSE_PROBE_FAILURES,
    discover_server,
    set_server_status,
)
from ..proxy.eligibility import inactive_owner_ids, owner_is_active
from ..tunnel.registry import registry

# server_id -> consecutive failed probes. In-memory; reset on success or reconnect.
_failures: dict[int, int] = {}


def reset_server(server_id: int) -> None:
    """Clear a server's consecutive-failure count (called on tunnel reconnect)."""
    _failures.pop(server_id, None)


def clear_health_state() -> None:
    """Drop all tracked failure state (tests)."""
    _failures.clear()


def failure_count(server_id: int) -> int:
    return _failures.get(server_id, 0)


async def health_check_cycle() -> None:
    """Probe every reachable server once and apply the degraded/online rules (§11).

    Also maintains each server's offline backoff (#32): a successful probe clears it, a failed
    probe (or a server that is disabled / whose tunnel is down and so is not probed) advances it,
    so requests to that server's cached models get a growing Retry-After until it recovers.

    It also re-runs the engine-address guard (#289) before probing: a stored host can resolve
    somewhere the save-time guard would have refused, and this is the only place that gets noticed.
    That pass is tried and discarded here on purpose — a router that cannot resolve a name should keep
    probing its engines rather than stop the cycle (#128's rule that one bad row must not abort the
    rest).

    A server whose owner's account is deactivated or tombstoned is **not visited at all** (#292).
    That is a different thing from a disabled server: a manual switch-off is the engine's own
    unavailability, so its backoff should grow and tell clients to come back later — whereas an
    account being disabled says nothing about the machine, and advancing its backoff would make the
    owner's fleet answer Retry-After for a while after an administrator un-parks the account. Before
    this ticket the skip was implicit, because deactivation flipped ``enabled``; removing that write
    means the cycle has to read the account itself, or the router starts dialing engines nobody can
    route to.
    """
    log = get_logger("health")
    threshold = get_settings().health_failure_threshold

    # #289: the address guard, once per cycle, before anything is dialed. Broad on purpose for the
    # same reason as the per-row catch below — a pass that cannot finish must not stop the probes.
    try:
        await enforce_engine_addresses()
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("health_engine_address_guard_failed", error=str(exc))

    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
        inactive = await inactive_owner_ids(session)
        servers = [
            (s.id, s.connect_mode, s.enabled)
            for s in rows
            if owner_is_active(s, inactive)
        ]
        parked = len(rows) - len(servers)
    if parked:
        # Named rather than silent: an operator who disables an account and then wonders whether the
        # router is still touching their engine gets a one-line answer in the log.
        log.info("health_owner_accounts_inactive_skipped", servers=parked)

    for server_id, connect_mode, enabled in servers:
        if server_id is None:
            continue
        # Belt-and-braces (#128): one server row that raises for any reason must not abort the
        # cycle for the rest of the fleet — every health transition downstream of the bad row
        # silently stopped happening. Log it and move on to the next server.
        try:
            # Only probe a server that is enabled and reachable: a direct server always, a tunnel
            # server only while its WS is online. A disabled server (manual off, #33) or a tunnel
            # server whose WS is down is not probed — but it is unavailable, so advance its backoff
            # (#32) rather than probing it.
            probeable = enabled and (
                connect_mode != ConnectMode.tunnel or registry.is_online(server_id)
            )
            if not probeable:
                # Not probed this cycle (WS down, or disabled): it is unavailable, so grow its backoff
                # (#32) WITHOUT recording a probe failure — the endpoint owns tunnel liveness and a
                # disabled server is intentionally off, so neither should feed the degraded threshold.
                await advance_backoff(server_id)
                continue

            if await discover_server(server_id):  # success also sets status online
                if _failures.pop(server_id, 0):
                    log.info("health_recovered", server_id=server_id)
                await reset_backoff(server_id)
                continue

            count = _failures.get(server_id, 0) + 1
            _failures[server_id] = count
            await record_probe_failure(server_id, count)
            if count >= threshold:
                # #739: the count and the threshold ride on the transition line itself — the
                # per-failure lines that led here are separate lines, and an operator reading
                # the flip should not have to reconstruct the run from them.
                await set_server_status(
                    server_id, ServerStatus.degraded,
                    cause=HEALTH_CAUSE_PROBE_FAILURES,
                    consecutive_failures=count, threshold=threshold,
                )
                log.warning("health_degraded", server_id=server_id, consecutive_failures=count)
            else:
                log.info("health_probe_failed", server_id=server_id, consecutive_failures=count)
        except Exception as exc:
            # Deliberately broad (#128): whatever a bad row raises, the cycle must survive it.
            log.warning("health_server_check_failed", server_id=server_id, error=str(exc))


async def health_check_loop() -> None:
    """Background cadence: probe every `health_check_interval_s` (§11)."""
    settings = get_settings()
    log = get_logger("health")
    while True:
        await asyncio.sleep(settings.health_check_interval_s)
        try:
            await health_check_cycle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("health_loop_error", error=str(exc))
