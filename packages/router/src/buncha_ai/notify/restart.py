"""The router's own restart is not a fleet event (#703).

A tunnel server's liveness **is** its WebSocket to this process (§4, §11). Restart the router and
every tunnel link drops: the retiring process writes `offline`, each agent reconnects seconds later,
and the new process writes `online`. Announced as written, that is one notification per machine for
something that happened to the *router*, twice over — the report called it obnoxious, and it was
(#703).

Two questions, two answers, and neither one is a timer:

- **Did this process end the link?** The ASGI server says so: when uvicorn is shutting down it closes
  every WebSocket with close code **1012 (service restarted)**, and that code arrives in the handler's
  receive queue (:func:`muted_by_close_code`). A link that ended that way is this router going away,
  so the resulting `offline` is not announced.
- **Did this process begin the link's absence?** At startup the process remembers the tunnel machines
  it inherited — a row that had connected at least once before it began. The first return of one of
  those is not announced either (:func:`muted_by_restart`), because the only thing that happened to
  that machine in between is this router.

The startup rule deliberately does **not** ask whether the row said `online` at startup. The retiring
process rewrites tunnel rows as `offline` on its way out, so status is exactly the field a restart
makes untrustworthy, and "was here before the restart" is the rule #703 asked for.

What is never suppressed is the status **write**: the row always records what the link did — the
window between two router processes really is a window in which nothing is connected — and every
muted event gets its own log line (`notify_status_muted_after_restart`, with the cause), so the
router's record stays complete and only the delivery is quiet.

The costs of these rules, both accepted in #703:

- a tunnel machine that was **already down** when the router restarted does not get a notice for its
  first return in the new process — the operator was told when it went down, and the next flap
  notifies, because the startup pardon is spent once per machine;
- a router that is **forcefully killed** (its tasks cancelled before close code 1012 can arrive) does
  announce its machines going offline. That is the honest reading of a kill.
"""
from __future__ import annotations

from sqlmodel import select

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ConnectMode, Server, ServerStatus
from .events import ServerStatusChanged

#: Close code an ASGI server sends when it is shutting down (RFC 6455 "service restarted"). Every
#: uvicorn WebSocket implementation puts it in the application's receive queue on graceful shutdown,
#: and the tunnel agent never sends it: an agent that stops does so by dropping the socket.
SERVICE_RESTARTED_CLOSE_CODE = 1012

_inherited: set[int] = set()


async def snapshot_fleet_at_start() -> int:
    """Remember the tunnel servers this process inherits, and return how many.

    Called once from the lifespan, after the schema is verified and the runtime settings are loaded,
    and before any loop or agent connection can change a status. "Inherited" is a tunnel server whose
    row had already connected at least once: its first link to *this* process is that machine
    resuming, not recovering. Tunnel mode only — a direct server's status is the health loop's finding
    about an engine, and a restart of the router changes nothing about that engine, so a direct row
    has no restart-shaped transition to excuse.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.exec(
                select(Server).where(
                    Server.connect_mode == ConnectMode.tunnel,
                    Server.last_seen_at.is_not(None),
                )
            )
        ).all()
    _inherited.clear()
    _inherited.update(server.id for server in rows if server.id is not None)
    if _inherited:
        get_logger("notify").info(
            "notify_restart_snapshot",
            inherited_tunnel_servers=len(_inherited),
            rule="the first return of a machine this process inherited is not a recovery: #703",
        )
    return len(_inherited)


def muted_by_restart(change: ServerStatusChanged) -> bool:
    """Whether this transition is the router's restart rather than the fleet, consuming the pardon.

    True at most once per server per process, and only for a return to `online` (the direction a
    restart produces). A flip *away* from online is a fault and is never muted here.
    """
    if change.new_status != ServerStatus.online.value:
        return False
    if change.server_id not in _inherited:
        return False
    _inherited.discard(change.server_id)
    return True


def muted_by_close_code(code: int | None) -> bool:
    """Whether a WebSocket that just closed was closed by this process shutting down.

    `code` is what the handler received from `WebSocketDisconnect`; `None` (the loop ended some other
    way — a silence timeout, a cancellation) is not an answer and announces as usual.
    """
    return code == SERVICE_RESTARTED_CLOSE_CODE


def reset() -> None:
    """Forget the snapshot. For tests, and for a process re-running its own startup."""
    _inherited.clear()
