"""Live realtime session counts (#270).

A realtime socket is not a request. An idle one asks the fleet for nothing, but the router carries its
task, its buffers and its authenticated identity until the *client* decides to close it, and every turn
that socket later asks for takes a queue slot on a real server for its whole duration (§6.2). Nothing
bounded that: #106's pass opened **400 idle sessions from one key with no refusal** (+33 MB RSS, file
descriptors 16 → 415), and the per-key rate limit does not cover it either — it charges one token per
handshake, so a key capped at 4 requests/minute can still open 4 sessions every minute forever, and the
sockets accumulate.

Two counters, mirroring #212's two buckets: per key (on by default — a bound a deployment has to switch
on protects nobody) and per address (opt-in, because one address is often a whole office behind one
exit). Both are process-local like the rate buckets: this router is one process, and a socket's lifetime
outlives any request, so a shared count would be wrong as well as slow.

The rows are keyed by `key_id` and by address, never by session id: a dict of live session records is
the same accumulation the cap exists to prevent. Zero-count rows are pruned and the row count is LRU
capped, so the counter cannot itself become the leak it bounds.
"""
from __future__ import annotations

from collections import OrderedDict

from ..config import get_settings
from ..logging_config import get_logger
from .errors import OpenAIAPIError
from .ratelimit import _address_key

log = get_logger("realtime")

_MAX_KEY_ROWS = 4096
_MAX_ADDRESS_ROWS = 4096

_sessions_per_key: OrderedDict[int, int] = OrderedDict()
_sessions_per_ip: OrderedDict[str, int] = OrderedDict()


def _refusal(scope: str, ident: object, limit: int, code: str) -> OpenAIAPIError:
    """429 in the rate-limit vocabulary, with a **distinct code** (#270).

    `rate_limit_error` keeps the dashboard's error histogram readable, but the code has to say
    *sessions* rather than *requests*: the two refusals need opposite remedies, and a client that
    retries the way it would for an empty bucket waits for nothing. No `Retry-After` is sent — a slot
    frees when a session closes, not when a clock refills.
    """
    log.warning("realtime_session_limit", scope=scope, subject=str(ident), limit=limit, code=code)
    return OpenAIAPIError(
        429,
        f"Too many realtime sessions open for this {scope} ({limit}). Close one before opening another.",
        "rate_limit_error",
        code=code,
    )


def check_session_capacity(key_id: int | None, ip: str | None) -> None:
    """Refuse a handshake whose key or address is already at its live-session cap.

    Runs **before** `websocket.accept()`, like every other handshake refusal: the client gets an HTTP
    denial with the OpenAI envelope instead of a socket that opens and then closes. Nothing is reserved
    here — the reservation belongs to the accept, so a handshake that dies between the check and the
    accept cannot spend a slot it never used.
    """
    key_limit = get_settings().realtime_max_sessions_per_key
    if key_limit > 0 and key_id is not None and _sessions_per_key.get(key_id, 0) >= key_limit:
        raise _refusal("client key", key_id, key_limit, "realtime_session_limit_exceeded")
    ip_limit = get_settings().realtime_max_sessions_per_ip
    if ip_limit > 0 and _sessions_per_ip.get(_address_key(ip), 0) >= ip_limit:
        raise _refusal("source address", ip, ip_limit, "realtime_session_limit_exceeded_ip")


def session_opened(key_id: int | None, ip: str | None) -> None:
    """Reserve one live slot. Called immediately after the accept succeeds."""
    if key_id is not None:
        count = _sessions_per_key.get(key_id, 0) + 1
        _sessions_per_key[key_id] = count
        _sessions_per_key.move_to_end(key_id)
    address = _address_key(ip)
    _sessions_per_ip[address] = _sessions_per_ip.get(address, 0) + 1
    _sessions_per_ip.move_to_end(address)
    _bound_rows()


def session_closed(key_id: int | None, ip: str | None) -> None:
    """Release one live slot. Called from the handler's `finally`, so a crashed session returns its
    slot rather than holding it until the process restarts."""
    if key_id is not None and key_id in _sessions_per_key:
        _sessions_per_key[key_id] -= 1
        if _sessions_per_key[key_id] <= 0:
            del _sessions_per_key[key_id]
    address = _address_key(ip)
    if address in _sessions_per_ip:
        _sessions_per_ip[address] -= 1
        if _sessions_per_ip[address] <= 0:
            del _sessions_per_ip[address]


def live_sessions_per_key() -> dict[int, int]:
    """Live session count per key id — the dashboard's realtime column (#270)."""
    return {key_id: count for key_id, count in _sessions_per_key.items() if count > 0}


def live_session_total() -> int:
    return sum(live_sessions_per_key().values())


def reset_live_sessions() -> None:
    """Drop every row. Test support only: the counters are process state, and a leftover row from one
    test would decide the next one's answer."""
    _sessions_per_key.clear()
    _sessions_per_ip.clear()


def _bound_rows() -> None:
    """Prune the row tables, so opening sessions from many keys cannot grow the counter itself."""
    for row in (row for row, count in _sessions_per_ip.items() if count <= 0):
        del _sessions_per_ip[row]
    while len(_sessions_per_ip) > _MAX_ADDRESS_ROWS:
        _sessions_per_ip.popitem(last=False)
    while len(_sessions_per_key) > _MAX_KEY_ROWS:
        _sessions_per_key.popitem(last=False)
