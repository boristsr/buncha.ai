"""Client-facing realtime path — the ``/v1/realtime`` WebSocket (#100).

Design decision (ticket #100): the fleet speaks OpenAI *HTTP*. None of the engines implements
OpenAI's bidirectional Realtime *wire* (audio buffers, server-side conversation state), so a
wire-for-wire Realtime proxy has nothing upstream to proxy to. The realtime path is instead a
**router-native turn protocol**: a client-facing WebSocket carrying JSON events that maps
realtime semantics — a persistent authenticated session; request → continuously streamed
response turns — onto the existing HTTP streaming machinery (eligibility, scoring, pins, queue
admission, failover-before-first-byte, metrics, RequestLog) as a ``POST /v1/chat/completions``
with ``stream: true`` per turn. This is also the first consumer of the wire-adapter seam
proposed in #90: the turn executor is exactly where a non-OpenAI engine dialect would plug in.

Event names mirror OpenAI's Realtime API wherever the semantics match one-to-one, so a
Realtime-flavoured client can drive text turns without learning a bespoke protocol — and the
realtime load-test mode (#101) can script them. Out of scope in v1, because the upstream HTTP
chat surface cannot express them: audio, tool-call streaming deltas, and server-side
conversation state (each turn carries its own history, exactly like the HTTP chat path).

Wire shape — JSON text frames in both directions:

  client → router                          router → client
  ─────────────────────────────────────────────────────────────────────────────
  connect ?model=…  (+ bearer key)   →    session.created
  session.update  {model?, session?}  →   error
  response.create {input | messages,     response.created
                    model?, <overrides>}  response.output_text.delta
                                          response.output_text.done
                                          response.completed / response.failed

Admission: a turn is a streaming chat request and holds one queue slot on its server for its
duration (§6.2) — an idle session consumes no capacity, and every realtime turn appears in the
same active/queued counters, EWMA metrics, and RequestLog as an HTTP streaming request.
Failover only ever happens before the first byte, exactly as on the HTTP surface (§7). The engine leg rides
the client `proxy/upstream_clients.py` caches per server (#529), so a turn and an HTTP request to the same
machine share one pool and one credential shape, and the turn hands its handle back at every exit of every
candidate attempt.
The #616 ceiling is taken **per turn** (#877, ruled 2026-12-17): `request_timeout_s` is one absolute
deadline over a turn's queue wait plus every engine attempt it is given, exactly as at the HTTP door, and
no per-session clock is built — how long a conversation may run is a question #616 never asked, and a
session with queued turns spends its wall clock across several per-turn ceilings, which the ruling accepts
as the cost of mirroring the HTTP door.

Bounds (#270): `realtime_max_sessions_per_key` and `realtime_max_sessions_per_ip` cap how many
sockets one key or one address may hold open at once, refused before the upgrade is accepted with
429 `realtime_session_limit_exceeded` / `_ip`; `realtime_max_queued_events` caps how many events a
session may bank while its turn runs, answered with an `error` event and the excess frame dropped.
An idle socket still has no idle timeout of its own — the caps are what make the accumulation
finite, and #270 deliberately does not add a timer that would cut a client's paused conversation.

Auth is a client key on the upgrade request: ``Authorization: Bearer sk-lr-…``, or
``?access_token=sk-lr-…`` for browsers that cannot set headers on a WebSocket. The query form is
scrubbed from the ASGI scope as soon as it is read, so the credential never reaches uvicorn's access
log (#269). Every rejection —
bad or revoked key, IP allow list, unknown model, blocked model (#99), offline-only model —
lands *before* the upgrade completes, as an HTTP denial response carrying the usual OpenAI error
envelope (401 / 403 / 404 / 503 + Retry-After). A session that cannot exist fails the handshake
cleanly; it does not open and hang.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from starlette.websockets import WebSocketDisconnected

from ..auth.keys import KeyPrincipal, authenticate_client_key, cached_client_key
from ..config import get_settings
from ..db import get_session_factory
from ..engine_keys import EngineKeyUnreadable, misconfigured_error
from ..logging_config import get_logger
from ..models import UPSTREAM_TIMEOUT, KeyPriority
from ..net import client_ip, ip_in_allowlist
from ..routing.metrics import metrics_registry
from ..routing.patience import RequestPatience
from ..routing.priority import parse_request_priority, priority_rank
from ..routing.scheduler import acquire_slot
from ..tunnel.transport import TunnelHeadTimeout
from .admission import GAP_MEMORY, REQUEST_TIMEOUT, TRIPPED, AdmissionTrace
from .body_limit import ANSWER_TOO_LARGE, read_answer
from .eligibility import resolve_candidates_full
from .errors import OpenAIAPIError, QueueDepthRefusal, fmt_cap, stream_failure_message
from .ratelimit import (
    check_authenticated_ip_rate,
    check_key_rate,
    check_unauthenticated_ip_rate,
    refund_unauthenticated_ip_rate,
)
from .realtime_sessions import check_session_capacity, session_closed, session_opened
from .route_gaps import GAP_ENDPOINT, note_gap, route_gaps
from .router import (
    _MAX_ATTEMPTS,
    _TERMINAL_REFUSAL_REASONS,
    _UNSUPPORTED,
    _admission_note_of,
    _caller_named_server,
    _Ctx,
    _extract_cached_tokens,
    _head_within_patience,
    _make_completion,
    _order_choices,
    _patience_log,
    _patience_refusal,
    _record_failure,
    _record_refusal,
    _record_rejection,
    _route_answered,
    _transport_failure_error,
    _trip_refusal,
)
from .upstream_clients import client_for

router = APIRouter(prefix="/v1", tags=["openai-realtime"])

# The subprotocol a client may offer on the upgrade; echoed back when requested.
PROTOCOL = "realtime.v1.lr"
_ACCEPTED_SUBPROTOCOLS = (PROTOCOL, "realtime.v1")
# response.create fields that configure the turn itself rather than the chat payload.
_TURN_META_KEYS = frozenset({"type", "input", "messages", "model"})
# The upstream route a turn is sent on. Named once because the route-gap memory keys on it: a turn and
# a `POST /v1/chat/completions` are the same route on the same engine (#163), so what one surface learns
# about a gap is true for the other (#234 Part 2).
_CHAT_PATH = "/v1/chat/completions"


@dataclass
class _Session:
    websocket: WebSocket
    raw_key: str
    model: str  # as named by the client (bare or namespaced); may change via session.update
    request_priority: KeyPriority  # from the handshake's x-priority header
    peer_ip: str | None  # resolved once: a WebSocket's peer cannot change mid-session
    session_id: str
    defaults: dict[str, Any] = field(default_factory=dict)  # session.update 'session' overrides
    turns: int = 0
    dropped: int = 0  # events refused for a full backlog (#270) — recorded on the close line


# --------------------------------------------------------------------------- events
async def _send(sess: _Session, event: str, **fields: Any) -> None:
    await sess.websocket.send_json({"type": event, **fields})


async def _send_error(sess: _Session, exc: OpenAIAPIError) -> None:
    """Router-generated failures surface as an `error` event holding the OpenAI error object,
    with the retry-after wait (when the error carries one) as a plain `retry_after` field."""
    error: dict[str, Any] = {
        "message": exc.message, "type": exc.err_type, "param": exc.param, "code": exc.code,
    }
    retry = (exc.headers or {}).get("retry-after")
    if retry is not None:
        error["retry_after"] = retry
    await _send(sess, "error", error=error)


async def _send_engine_error(sess: _Session, body: bytes) -> None:
    """An upstream 4xx is the engine's own answer, not the router's (§7): relay its error
    object as an error event, or a truncated snippet when it sent no envelope."""
    try:
        parsed = json.loads(body)
    except (ValueError, json.JSONDecodeError):
        parsed = None
    err = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(err, dict):
        await _send(sess, "error", error={
            "message": err.get("message") or "Upstream rejected the request",
            "type": err.get("type") or "invalid_request_error",
            "param": err.get("param"),
            "code": err.get("code") or "upstream_rejection",
        })
    else:
        snippet = body[:200].decode("utf-8", "replace")
        await _send(sess, "error", error={
            "message": f"Upstream rejected the request: {snippet}",
            "type": "invalid_request_error", "param": None, "code": "upstream_rejection",
        })


def _realtime_usage(usage: dict[str, Any]) -> dict[str, int] | None:
    """Engine usage (``prompt_tokens``/``completion_tokens``) → Realtime-style
    ``input_tokens``/``output_tokens``. None when the engine reported nothing: attaching usage
    to a stream is optional for engines, so a completed turn may legitimately have no usage."""
    inp = usage.get("prompt_tokens")
    out = usage.get("completion_tokens")
    if inp is None and out is None:
        return None
    return {
        "input_tokens": inp if isinstance(inp, int) else 0,
        "output_tokens": out if isinstance(out, int) else 0,
    }


# --------------------------------------------------------------------------- handshake
def _drop_query_credential(websocket: WebSocket) -> None:
    """Remove ``access_token`` from the upgrade's query string, in place (#269).

    Uvicorn builds its access-log target with `protocols/utils.get_path_with_query_string(scope)`,
    which reads `scope["query_string"]` **when the line is written**, and every WebSocket
    implementation writes one: `websockets_impl.py:281` on `[accepted]`, `:298` on a refusal, `:308`
    on a denial response — and the same three in `wsproto_impl.py` and `websockets_sansio_impl.py`.
    They log the same scope object they pass to the app, so a key a browser put in the URL reached
    the router's stdout verbatim, including for a *refused* upgrade: a mistyped key typed into a
    demo page's URL still landed in the log. `docs/security.md:32` promises a client key's plaintext
    is never persisted, and stdout is where a deployment's log file, container log driver and support
    attachment come from.

    Turning uvicorn's access log off would throw away the line operators need to see that a route was
    hit, so this keeps the line and removes the secret instead. The scope is mutated rather than the
    message, because the message is built inside uvicorn after the app has already answered. Nothing
    downstream needs the credential from the query string — Starlette resolved `query_params` when the
    handler read it above, and this route is the only one in the app that accepts a credential from a
    query parameter (`grep query_params.get` reaches this site and no other). Every other parameter is
    left byte-for-byte as it arrived, so the log still says which model was asked for.
    """
    query: bytes = websocket.scope.get("query_string") or b""
    if b"access_token=" not in query.lower():
        return
    kept = [part for part in query.split(b"&") if part and not part.lower().startswith(b"access_token=")]
    websocket.scope["query_string"] = b"&".join(kept)


@router.websocket("/realtime")
async def realtime_ws(websocket: WebSocket) -> None:
    log = get_logger("realtime")
    settings = get_settings()

    async def deny(exc: OpenAIAPIError) -> None:
        # Pre-accept denial: an HTTP response carrying the standard OpenAI envelope. The
        # handshake never upgrades when the session cannot exist.
        await websocket.send_denial_response(exc.to_response())

    # Resolved once for the whole handshake and the session: a WebSocket's peer address cannot
    # change mid-session, and both address buckets (#212) plus the allow list read this value.
    peer_ip = client_ip(websocket, trusted_proxies=settings.trusted_proxy_cidrs)

    auth = websocket.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        raw_key = auth[len("bearer "):].strip()
    else:
        # Browsers cannot set headers on a WebSocket upgrade; OpenAI's own Realtime API
        # accepts a query credential for exactly this reason. The header is preferred.
        raw_key = (websocket.query_params.get("access_token") or "").strip()
    # Scrub it from the scope before anything can print the request line (#269). This has to sit
    # between reading the credential and the first refusal: every denial below, and the accept, logs
    # the scope's target *at the moment it is written*.
    _drop_query_credential(websocket)
    if not raw_key:
        # No credential at all, so this is unauthenticated traffic by definition (#212).
        # #208 deliberately leaves this refusal alone even when keyless HTTP access is on: a
        # realtime session holds a server slot for minutes, so a keyless one would let a stranger
        # occupy a fleet for as long as they keep the socket open.
        check_unauthenticated_ip_rate(peer_ip)
        await deny(OpenAIAPIError(401, "Missing API key", "authentication_error", code="missing_key"))
        return

    requested = (websocket.query_params.get("model") or "").strip()
    if not requested:
        await deny(OpenAIAPIError(
            400, "A realtime session must name a model (query param 'model')",
            "invalid_request_error", param="model",
        ))
        return

    factory = get_session_factory()
    principal = cached_client_key(raw_key)
    async with factory() as db:
        if principal is None:
            # Charged before the lookup a bad or unseen credential costs, and refunded when the
            # key turns out valid — a key-holder is never throttled for their address (#212).
            check_unauthenticated_ip_rate(peer_ip)
            principal = await authenticate_client_key(raw_key, db)
            if principal is None:
                await deny(OpenAIAPIError(401, "Invalid API key", "authentication_error", code="invalid_api_key"))
                return
            refund_unauthenticated_ip_rate(peer_ip)
        if not ip_in_allowlist(peer_ip, settings.ip_allowlist):
            log.warning("client_ip_blocked", ip=peer_ip, key_id=principal.key_id)
            await deny(OpenAIAPIError(403, "Source address is not in the allow list",
                                      "permission_error", code="ip_not_allowed"))
            return
        try:
            check_key_rate(principal.key_id)
            check_authenticated_ip_rate(peer_ip)  # #212: off by default; opt-in per-address cap
        except OpenAIAPIError as exc:
            await deny(exc)
            return
        try:
            # The handshake validates routability through the same eligibility choke point a
            # turn uses: unknown model → 404, blocked model (#99) → 404, cached-only-on-an-
            # unavailable-server → 503 + Retry-After (§8, #32). The trace (#341) is what lets the
            # refusal row below say which hosts were ruled out, as on the HTTP surface.
            trace = AdmissionTrace()
            await resolve_candidates_full(db, principal, requested, trace=trace)
        except OpenAIAPIError as exc:
            if exc.status >= 500:
                # A denied handshake never upgrades: the 503 `model_unavailable` is an
                # HTTP-denial the client sees in its status histogram, so it gets the
                # same out-of-queue refusal row an HTTP request would (#133). Sub-500
                # denials (unknown / blocked model 404, auth 401/403) are not capacity
                # refusals and log nothing, exactly like the HTTP surface.
                _record_refusal(
                    replace(principal, client_ip=peer_ip), requested, None,
                    status=exc.status, error_class=exc.code or "server_error",
                    request_priority=parse_request_priority(websocket.headers.get("x-priority")),
                    # A realtime turn is a streamed turn (#215), so refusals on this path sit
                    # beside the served rows in the per-transport split rather than reading as HTTP.
                    streamed=True,
                    admission_note=_admission_note_of(trace),
                )
            await deny(exc)
            return

    # #270: bounded *before* the upgrade, as every other handshake refusal is. A realtime socket
    # outlives every request this router serves, and before this the operator's only lever was the
    # per-key request rate — which charges one token per handshake, so it capped how often a key
    # opened a session and never how many stayed open.
    try:
        check_session_capacity(principal.key_id, peer_ip)
    except OpenAIAPIError as exc:
        await deny(exc)
        return

    offered = {p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()}
    subprotocol = next((p for p in _ACCEPTED_SUBPROTOCOLS if p in offered), None)
    await websocket.accept(subprotocol=subprotocol)
    # Reserved only now: a handshake refused above spent no slot, and one that dies between the check
    # and the accept still spends none.
    session_opened(principal.key_id, peer_ip)

    session = _Session(
        websocket=websocket, raw_key=raw_key, model=requested,
        request_priority=parse_request_priority(websocket.headers.get("x-priority")),
        peer_ip=peer_ip, session_id=f"sess_{uuid.uuid4().hex[:24]}",
    )
    log.info("realtime_session_open", session_id=session.session_id, model=requested,
             key_id=principal.key_id, server_address=peer_ip)
    await _send(session, "session.created", session={
        "id": session.session_id, "model": session.model, "protocol": PROTOCOL,
    })

    # #270: reading and running are separate tasks now. Turns still serialize — the worker takes one
    # event at a time and only then runs it — but the socket is read continuously, which is what makes
    # the backlog *countable*: with the read inside the loop, frames sent during a turn sat in the
    # transport's own buffer, where nothing could count them or refuse one (#106 banked 120 in 0.00 s).
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=max(1, settings.realtime_max_queued_events))
    reader = asyncio.create_task(_read_events(session, queue, log))
    try:
        while True:
            raw = await queue.get()
            if raw is None:
                # The client closed — possibly while a turn was running, which is the case the reader
                # exists to notice. Only the turn already dispatched has finished (§6.2).
                break
            if len(raw.encode("utf-8")) > settings.max_request_body_bytes:
                # The same body cap as the HTTP surface (§7); the session survives a bad frame.
                # The ceiling is quoted with the shared formatter (#271): this door enforced
                # `max_request_body_bytes` but printed `max(1, cap // 1 MiB) MB`, so a 4 KiB cap
                # answered "1 MB" and a client that believed it kept sending frames it would be
                # refused for, while an operator reading the refusal against their own setting saw
                # a contradiction. The HTTP door already said the truth.
                await _send_error(session, OpenAIAPIError(
                    413, f"Event exceeds the {fmt_cap(settings.max_request_body_bytes)} limit",
                    "invalid_request_error", code="request_too_large",
                ))
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await _send_error(session, OpenAIAPIError(400, "Event is not valid JSON", "invalid_request_error"))
                continue
            if not isinstance(msg, dict):
                await _send_error(session, OpenAIAPIError(400, "Event must be a JSON object", "invalid_request_error"))
                continue

            etype = msg.get("type")
            if etype == "session.update":
                keep_open = await _session_update(session, msg)
            elif etype == "response.create":
                # Turns serialize per session: the worker runs one event and only then takes the next,
                # so a response.create sent during a turn waits its turn (queue accounting arbitrates
                # across sessions, §6.2). What waits is bounded — see `_read_events` (#270).
                session.turns += 1
                keep_open = await _run_turn(session, msg)
            else:
                await _send(session, "error", error={
                    "message": f"Unknown event type {etype!r}", "type": "invalid_request_error",
                    "param": "type", "code": "unknown_event_type",
                })
                continue
            if not keep_open:
                break
    except WebSocketDisconnect:
        pass
    finally:
        # The reader is the task blocked on the socket once the worker stops, so it goes first, and the
        # slot is returned here rather than in a turn's `finally`: a session that dies mid-turn, or
        # whose client vanishes, must not hold one (#270).
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader
        session_closed(principal.key_id, peer_ip)
        log.info("realtime_session_close", session_id=session.session_id, turns=session.turns,
                 dropped=session.dropped)


async def _read_events(session: _Session, queue: asyncio.Queue[str | None], log: Any) -> None:
    """Read frames off the socket into the session's bounded backlog (#270).

    Runs as its own task so the backlog is something the router can see and refuse: while a turn is
    executing, this keeps reading, and a frame past `realtime_max_queued_events` is answered with an
    `error` event and **dropped** rather than queued. Dropping is the right half of the deal — the
    accepted events still run in order, so a client that floods itself is told about the excess it
    keeps sending instead of having a turn it never asked for banked and billed later.

    The sentinel on the way out tells the worker to stop. It waits on a full queue on purpose: the
    worker drains, takes it, and ends the session; if the worker has already stopped it cancels this
    task instead, and the `finally` in the handler suppresses that.
    """
    limit = get_settings().realtime_max_queued_events
    try:
        while True:
            raw = await session.websocket.receive_text()
            try:
                queue.put_nowait(raw)
            except asyncio.QueueFull:
                session.dropped += 1
                log.info("realtime_backlog_full", session_id=session.session_id, limit=limit,
                         dropped=session.dropped)
                with contextlib.suppress(Exception):
                    # A socket that has already gone answers with nothing; the next read raises and the
                    # session ends normally.
                    await _send_error(session, OpenAIAPIError(
                        429,
                        f"Too many events queued: this session already has {limit} waiting for its "
                        "turn to finish. Wait for the current turn, then send again.",
                        "rate_limit_error", code="realtime_queue_full",
                    ))
    except WebSocketDisconnect:
        pass
    finally:
        await queue.put(None)


# --------------------------------------------------------------------------- session
async def _reauthenticate(session: _Session) -> KeyPrincipal | None:
    """Re-run key auth at the start of every operation: the cached lookup is cheap, and a key
    revoked mid-session ends the session at its next turn rather than riding the handshake.

    #212: a credential already in the cache is free, so it is not charged to the peer address at
    all; a cache miss is charged before the lookup and refunded when the key still resolves, so a
    session whose key was revoked mid-flight costs that address something instead of re-trying
    forever for free.
    """
    principal = cached_client_key(session.raw_key)
    if principal is not None:
        return principal
    check_unauthenticated_ip_rate(session.peer_ip)
    factory = get_session_factory()
    async with factory() as db:
        principal = await authenticate_client_key(session.raw_key, db)
    if principal is not None:
        refund_unauthenticated_ip_rate(session.peer_ip)
    return principal


async def _close_invalid(session: _Session) -> None:
    await _send_error(session, OpenAIAPIError(
        401, "This key has been revoked or disabled", "authentication_error", code="invalid_api_key",
    ))
    await session.websocket.close(code=status.WS_1008_POLICY_VIOLATION)


async def _session_update(session: _Session, msg: dict[str, Any]) -> bool:
    """Session-scoped defaults. A model switch is validated immediately (catalog +
    availability), so a bad switch answers with an error event and keeps the old model."""
    new_model = msg.get("model")
    if new_model is not None:
        if not isinstance(new_model, str) or not new_model.strip():
            await _send_error(session, OpenAIAPIError(
                400, "'model' must be a non-empty string", "invalid_request_error", param="model"))
            return True
        principal = await _reauthenticate(session)
        if principal is None:
            await _close_invalid(session)
            return False
        factory = get_session_factory()
        async with factory() as db:
            try:
                await resolve_candidates_full(db, principal, new_model.strip())
            except OpenAIAPIError as exc:
                await _send_error(session, exc)
                return True
        session.model = new_model.strip()

    defaults = msg.get("session")
    if defaults is not None:
        if not isinstance(defaults, dict):
            await _send_error(session, OpenAIAPIError(
                400, "'session' must be a JSON object", "invalid_request_error", param="session"))
            return True
        session.defaults.update(defaults)
    return True


# --------------------------------------------------------------------------- turn
async def _run_turn(session: _Session, msg: dict[str, Any]) -> bool:
    """Execute one response turn — the realtime equivalent of ``_handle``'s streaming branch,
    sharing its machinery (§5, §7). Returns False when the session was closed and the receive
    loop must end."""
    principal = await _reauthenticate(session)
    if principal is None:
        await _close_invalid(session)
        return False
    # #877 (maintainer ruling 2026-12-17, option A): the #616 ceiling attaches per realtime **turn**, so this
    # is the same absolute deadline the HTTP door takes at its own door (`routing/patience.py`) — one clock
    # over the turn's queue wait plus every engine attempt it is given, spent in that order, and read again
    # between candidates and on the wait for a response head. Three things follow from the ruling's choice of
    # scope and are worth having in one place, because this file is where a reader looks for the session's
    # shape. (1) There is **no session clock**: `realtime_max_*` (#270) bounds how many sockets exist, never
    # how long one may live, and a turn refused at this deadline is refused at a time unrelated to how long
    # the human on that socket has been connected. (2) The clock is taken at the turn's entry, before the
    # rate checks and the candidate walk, so what it bounds is everything after the frame was accepted — the
    # HTTP door counts its body read and eligibility work the same way, and a duration handed down instead of
    # an instant would restart the allowance at every step, which is the bug #616 exists to close. (3) A turn
    # that spends its ceiling is refused and the **session lives**: the refusal is an `error` event, and the
    # next `response.create` takes a fresh ceiling, which is what "per turn" buys a conversation that intends
    # to outlive an hour. `request_timeout_s` is a runtime setting, so a turn carries the number it started
    # with and is quoted that one, not the current value (#432's rule, read in `patience.refusal()`).
    patience = RequestPatience.started_now(get_settings().request_timeout_s)
    try:
        check_key_rate(principal.key_id)
        check_authenticated_ip_rate(session.peer_ip)  # #212: off by default
    except OpenAIAPIError as exc:
        await _send_error(session, exc)  # rate_limit_exceeded: the turn is rejected, not the session
        return True

    named_model = msg.get("model")
    if named_model is not None:
        if not isinstance(named_model, str) or not named_model.strip():
            await _send_error(session, OpenAIAPIError(
                400, "'model' must be a non-empty string", "invalid_request_error", param="model"))
            return True
        named = named_model.strip()
    else:
        named = session.model

    messages = msg.get("messages")
    if isinstance(messages, list) and messages:
        turn_messages: list[Any] = messages
    else:
        text = msg.get("input")
        if isinstance(text, str) and text.strip():
            turn_messages = [{"role": "user", "content": text}]
        else:
            await _send_error(session, OpenAIAPIError(
                400, "response.create needs an 'input' string or a non-empty 'messages' array",
                "invalid_request_error", param="input",
            ))
            return True

    # Stamp the session's peer address before the first refusal decision so #133 refusal
    # rows carry the same client_ip every realtime dispatch row has.
    principal = replace(principal, client_ip=session.peer_ip)
    factory = get_session_factory()
    async with factory() as db:
        trace = AdmissionTrace()  # #341: the same admission note the HTTP walk writes
        try:
            cands, profile = await resolve_candidates_full(db, principal, named, trace=trace)
        except OpenAIAPIError as exc:
            # Unknown model 404, offline-only 503 + retry_after, blocked model 404 (#99):
            # the turn fails, the session lives — the client can switch models and retry.
            if exc.status >= 500:  # the 503 is a refused turn: one null-server row (#133)
                _record_refusal(
                    principal, named, None, status=exc.status,
                    error_class=exc.code or "server_error",
                    request_priority=session.request_priority, streamed=True,
                    admission_note=_admission_note_of(trace),
                )
            await _send_error(session, exc)
            return True
        # #868: no `conversation_id`, because a realtime session has no conversation identity to key on.
        # Until the pin was the credential's, a session here inherited whatever its key's chat traffic had
        # pinned; with the pin per conversation, the honest answer for this door is "nothing is pinned",
        # and the ranking is left to decide the machine.
        choices, pinned_id = await _order_choices(cands, profile, session.request_priority, named)

    ctx = _Ctx(principal=principal, requested=named, request_priority=session.request_priority,
               virtual_profile=named if profile is not None else None, path="/v1/realtime",
               engine_path=_CHAT_PATH, pinned_id=pinned_id, trace=trace)
    rank = priority_rank(principal.priority, session.request_priority)

    # Sampling overrides ride the turn (and the session defaults), like a chat body would.
    overrides = {k: v for k, v in msg.items() if k not in _TURN_META_KEYS}
    last_error: httpx.HTTPError | None = None
    # Whether `last_error` is a read timeout taken before the engine's response began — #613's fact,
    # answered with the same class and the socket's own knob, not with the fault wording.
    last_error_read_before_head = False
    last_failure_status: int | None = None
    missing_endpoint = False
    # #234 Part 2: the realtime loop now consults the route-gap memory like the HTTP walk does (#233),
    # so a host that already answered "no chat route" is skipped before its slot. Remembering that is
    # what lets the turn fall through to the same honest `endpoint_not_supported` when every candidate
    # is skipped, rather than reporting a fault no engine ever produced.
    gap_skipped = False
    # #247: candidates whose stored engine credential this router cannot read (see router.py).
    unreadable_servers: list[str] = []
    # #1111: candidates hard-excluded by their open engine trip on this door too.
    tripped_servers: list[str] = []
    tripped_retry_after: int | None = None
    tripped_model: str | None = None
    attempts = 0

    for ch in choices:
        if attempts >= _MAX_ATTEMPTS:
            break
        # #877 (option A): the ceiling ends a turn **between** candidates exactly where it ends an HTTP
        # request, and this is the place the two doors' answers differ in shape rather than decision. On the
        # HTTP door the check raises, and the framework turns the refusal into the caller's response; here it
        # has to write the turn's answer itself, because a realtime caller is answered with an event on a
        # socket it already holds. So: the router's own null-server refusal row first (#133 — the decision is
        # the router's, and an attempt row would name a machine that was never asked), then the `error` event
        # carrying the same 504 `request_timeout` body an HTTP caller would get, then `return True` so the
        # session stays open for the next turn. The row's `queue_wait_ms` stays NULL for #616's reason: the
        # previous candidate's wait is already on its own row and a sum belongs to no one window. It sits
        # where the HTTP door's check sits — before the gap-skip, before the slot — so a walk with no time
        # left is refused for that rather than going on sorting candidates it will not start.
        if patience.spent():
            trace.exclude(ch.server.id, REQUEST_TIMEOUT)  # #341: the candidate this walk stopped at
            _record_refusal(
                principal, ctx.requested, ctx.virtual_profile, status=504,
                error_class="request_timeout", model_resolved=ch.model,
                request_priority=ctx.request_priority, streamed=True,
                admission_note=_admission_note_of(ctx.trace),
            )
            _patience_log(ctx, ch, patience, where="between_candidates", attempts=attempts)
            await _send_error(session, patience.refusal())
            return True
        reach = metrics_registry.peek(ch.server.id)
        if reach is not None and reach.engine_tripped():
            remaining = max(1, math.ceil(reach.trip_remaining_s()))
            if tripped_retry_after is None or remaining < tripped_retry_after:
                tripped_retry_after = remaining
            if tripped_model is None:
                tripped_model = ch.model
            tripped_servers.append(ch.server.name)
            trace.exclude(ch.server.id, TRIPPED)
            continue
        if route_gaps.has(ch.server.id, _CHAT_PATH):
            # Same contract as the HTTP walk: no slot, no round trip, no attempt row (#233).
            gap_skipped = True
            trace.exclude(ch.server.id, GAP_MEMORY)  # #341: named on a refusal, never on a row
            continue
        attempts += 1
        resolved = ch.model

        try:
            enqueue_at = time.monotonic()
            slot = await acquire_slot(ch.server, principal.user_id, rank, ch.model,
                                      # #342: a realtime socket holds its queue slot for the length of a
                                      # session's turn, so the bound on one credential's line applies here
                                      # exactly as it does to HTTP traffic.
                                      key_id=principal.key_id,
                                      waiting_bound=principal.waiting_bound,
                                      # #877: this caller's own ceiling, so the queue answers for its expiry
                                      # and the turn's own clock answers for its sum. Passing it changes three
                                      # things inside `acquire_slot`, all of them #616's and all of them the
                                      # ruling's: an arrival whose patience is already gone does not join the
                                      # line, the wait it is offered is `min(queue_wait_timeout_s, what is
                                      # left)`, and a wait cut short by that clock raises `request_timeout`
                                      # rather than `queue_timeout` with a drain hint it did not wait behind.
                                      # The arm below already writes the null-server row for whatever it is
                                      # given, because `_TERMINAL_REFUSAL_REASONS` has named
                                      # `request_timeout` since #616.
                                      patience=patience)
            ctx.queue_wait_ms = int((time.monotonic() - enqueue_at) * 1000)
        except OpenAIAPIError as exc:
            # queue_full (503) / queue_timeout (504) / server_offline: terminal for the turn
            # (§11), and the turn's answer gets its own null-server refusal row with the
            # queue wait it ended, like the HTTP path (#133).
            # #341: the machine the turn was waiting on, under the reason the queue gave it. The
            # row's `server_id` stays NULL (#133) — this is the queue's decision, not that server's.
            trace.exclude(
                ch.server.id,
                _TERMINAL_REFUSAL_REASONS.get(exc.code or "", exc.code or "server_error"),
            )
            _record_refusal(
                principal, ctx.requested, ctx.virtual_profile, status=exc.status,
                error_class=exc.code or "server_error", model_resolved=resolved,
                request_priority=ctx.request_priority,
                queue_wait_ms=int((time.monotonic() - enqueue_at) * 1000),
                streamed=True,
                admission_note=_admission_note_of(ctx.trace),
                # #642: the same fact the HTTP walk records. A realtime turn refused at a depth door is
                # one credential's share of the line or the fleet's, and this door has no failover hop
                # to lose that in — the turn is terminal, so the row is the only place it survives.
                queue_bound=(exc.bound if isinstance(exc, QueueDepthRefusal) else None),
            )
            await _send_error(session, exc)
            return True

        payload: dict[str, Any] = {**session.defaults, **overrides,
                                   "model": resolved, "messages": turn_messages, "stream": True}
        # Best effort: ask for usage in the final chunk so completed turns can report it.
        # Engines that ignore the field simply never send a usage chunk (usage → null).
        payload.setdefault("stream_options", {"include_usage": True})

        start = time.monotonic()
        try:
            # #529: this door asks the per-server cache the way the HTTP walk does, so one engine is dialed
            # over one client by both doors rather than over one client per attempt. What this file gives
            # back at each exit is the handle, never the client, and `release()` is idempotent — the arms
            # below can each hand their own entry back without a flag tracking who got there first.
            handle = await client_for(ch.server)
            client = handle.client
        except EngineKeyUnreadable:
            # #247: this router cannot read this server's stored key, so the engine is never
            # reached. Skip the candidate (retrying it cannot help) and let the turn fall through
            # to the named answer below if nothing else can serve it.
            _record_failure(ctx, ch, resolved, 500, "decrypt_failed", start)
            slot.release()
            unreadable_servers.append(ch.server.name)
            continue
        resp: httpx.Response | None = None
        hooks: tuple[Any, Any, Any] | None = None  # (on_complete, on_first_chunk, on_usage)
        response_id = ""
        created_sent = False

        try:
            req = client.build_request(
                "POST", "/v1/chat/completions",
                headers={"content-type": "application/json", "accept": "text/event-stream",
                         "accept-encoding": "identity"},
                content=json.dumps(payload).encode("utf-8"),
            )
            # #877: the turn's wait for a response **head** is inside the ceiling, on this door as at the
            # HTTP door, and it is the last point on a turn where the ceiling may act. The helper is the HTTP
            # walk's own, so the boundary is one rule and not two: an engine whose status line and headers
            # exist is serving, and nothing here ends an answer that began (#432's structural half, which is
            # why the body read that follows stays unclamped). It is handed this attempt's handle, so the
            # arm inside it gives the pooled client back before it raises (#529) — handle first, then the
            # slot, in #264's order — and this door's own arms release the same handle, which is a no-op
            # once the helper has handed it back.
            resp = await _head_within_patience(
                client.send(req, stream=True), patience=patience, ctx=ctx, ch=ch,
                resolved=resolved, start=start, slot=slot, handle=handle,
            )

            if resp.status_code == 503 and "retry-after" in resp.headers:  # cold model (§6.9)
                await resp.aclose()
                await handle.release()
                _record_failure(ctx, ch, resolved, 503, "cold_model", start, count_error=False)
                # A cold answer is still an answer about this route (#234 Part 2): the engine mounted it and
                # said what is missing is the model, not the endpoint. The HTTP walk clears on the same fact;
                # without this the realtime turn would remember a gap its own traffic disproves.
                _route_answered(ctx, ch)
                slot.release()
                await _send(session, "error", error={
                    "message": "The model is cold on its server; retry shortly",
                    "type": "server_error", "param": "model", "code": "model_unavailable",
                    "retry_after": resp.headers.get("retry-after"),
                })
                return True
            if resp.status_code in _UNSUPPORTED:
                # The engine advertises the model but has no chat route: try the next
                # candidate — a capability gap is not a health signal (§7).
                await resp.aclose()
                await handle.release()
                # #233: remembered, so the next turn on this server is skipped before its slot — and
                # the HTTP walk shares the fact, because both surfaces send the same route (#163). The
                # mark logs itself (#924): a skipped candidate never dispatches, so this line is the only
                # place the memory shows up in a log. `caller_named` is the same #340 question as on the
                # HTTP door — a realtime client may name `server/model` too — asked of the same helper.
                gap_reason = note_gap(ch.server.id, _CHAT_PATH, error_class=GAP_ENDPOINT,
                                      caller_named=_caller_named_server(named, profile, choices))
                _record_failure(ctx, ch, resolved, resp.status_code, GAP_ENDPOINT,
                                start, count_error=False, gap_reason=gap_reason)
                slot.release()
                missing_endpoint = True
                continue
            if resp.status_code >= 500:  # failure before any delta → failover
                # The body is not read (#266): this branch only remembers the status and walks on, so
                # reading an engine's 5xx page bought nothing. Closing the response aborts a tunnel
                # server's in-flight engine request instead of draining it into RAM.
                await resp.aclose()
                await handle.release()
                last_failure_status = resp.status_code
                _record_failure(ctx, ch, resolved, resp.status_code, "upstream_5xx", start)
                slot.release()
                continue
            if resp.status_code >= 400:  # the engine's own answer: relay it, no failover (§7)
                # Read under the response cap (#266). A refusal is not relayed — there is no body to
                # relay — so the turn gets the router's own error event and the fault is recorded
                # against the server whose answer could not be held.
                try:
                    body = await read_answer(resp, get_settings().max_response_body_bytes)
                except OpenAIAPIError as exc:
                    await resp.aclose()
                    await handle.release()
                    slot.release()  # capacity first (#264)
                    _record_failure(ctx, ch, resolved, 502, ANSWER_TOO_LARGE, start)
                    await _send_error(session, exc)
                    return True
                await resp.aclose()
                await handle.release()
                _record_rejection(ctx, ch, resolved, start, resp)
                slot.release()
                await _send_engine_error(session, body)
                return True

            media = resp.headers.get("content-type", "")
            hooks = _make_completion(ctx, ch, resolved, start, slot)
            on_complete, on_first_chunk, on_usage = hooks
            response_id = f"resp_{uuid.uuid4().hex[:20]}"
            await _send(session, "response.created", response={
                "id": response_id, "object": "response", "model": resolved,
                "server": ch.server.name, "server_id": ch.server.id,
            })
            created_sent = True

            pieces: list[str] = []
            usage: dict[str, Any] = {}

            if "text/event-stream" in media:
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        break
                    on_first_chunk()
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    chunk_usage = chunk.get("usage")
                    if isinstance(chunk_usage, dict):
                        usage.update(chunk_usage)
                        on_usage(chunk_usage.get("prompt_tokens"),
                                 chunk_usage.get("completion_tokens"),
                                 _extract_cached_tokens(chunk_usage))
                    for choice in chunk.get("choices") or []:
                        if not isinstance(choice, dict):
                            continue
                        delta = choice.get("delta")
                        piece = delta.get("content") if isinstance(delta, dict) else None
                        if isinstance(piece, str) and piece:
                            pieces.append(piece)
                            await _send(session, "response.output_text.delta",
                                        response_id=response_id, delta=piece)
            else:
                # An engine that ignores "stream" still answers the turn: the JSON body's
                # content becomes a single delta. Read under the response cap (#266) — this is the
                # realtime surface's one buffered read, and the turn is already announced, so a
                # refusal has to close the turn the client has seen opened.
                try:
                    body = await read_answer(resp, get_settings().max_response_body_bytes)
                except OpenAIAPIError as exc:
                    await resp.aclose()
                    await handle.release()
                    slot.release()  # capacity first (#264), as in the arms below
                    _record_failure(ctx, ch, resolved, 502, ANSWER_TOO_LARGE, start)
                    await _send_error(session, exc)
                    await _send(session, "response.failed", response={
                        "id": response_id, "object": "response", "status": "failed",
                        "error": {"code": ANSWER_TOO_LARGE}})
                    return True
                await resp.aclose()
                await handle.release()
                on_first_chunk()
                try:
                    answer = json.loads(body)
                except (ValueError, json.JSONDecodeError):
                    answer = None
                if not isinstance(answer, dict):
                    await on_complete(ok=False, status=resp.status_code)
                    await _send_error(session, OpenAIAPIError(
                        502, "Upstream returned an unreadable response body",
                        "upstream_error", code="upstream_error"))
                    await _send(session, "response.failed", response={
                        "id": response_id, "object": "response", "status": "failed"})
                    return True
                if isinstance(answer.get("usage"), dict):
                    usage.update(answer["usage"])
                answer_choices = answer.get("choices") or []
                first = answer_choices[0] if answer_choices and isinstance(answer_choices[0], dict) else None
                message = first.get("message") if first is not None and isinstance(first.get("message"), dict) else None
                piece = message.get("content") if isinstance(message, dict) else None
                if isinstance(piece, str) and piece:
                    pieces.append(piece)
                    await _send(session, "response.output_text.delta",
                                response_id=response_id, delta=piece)
                await on_complete(ok=True, status=resp.status_code)

            if "text/event-stream" in media:
                await resp.aclose()
                await handle.release()
                await on_complete(ok=True, status=resp.status_code)
            await _send(session, "response.output_text.done",
                        response_id=response_id, text="".join(pieces))
            await _send(session, "response.completed", response={
                "id": response_id, "object": "response", "status": "completed",
                "model": resolved, "server": ch.server.name, "server_id": ch.server.id,
                "usage": _realtime_usage(usage),
            })
            return True

        except OpenAIAPIError as exc:
            # #877: the one refusal that can reach here is the ceiling ending the wait for a head, because
            # every other refusal in this door's body is raised before the attempt starts or is caught where
            # it is raised. `_head_within_patience` has already done the attempt's bookkeeping in #616's
            # shape — slot back, an attempt row naming this machine with status 0 and `request_timeout`,
            # charged to no fault column, and the `request_patience_spent` line saying `head_wait` — so all
            # that is left here is the two things this door owns: the client handle, and the caller's
            # answer. The answer is an `error` event with the same body an HTTP caller is given (504,
            # `request_timeout`, the turn's own ceiling quoted, no `Retry-After`), and no
            # `response.failed` frame, because `created_sent` is False: the client was never told a response
            # had opened, so there is nothing to close.
            #
            # The release is the belt rather than the braces: `_head_within_patience` gives the handle back
            # before it raises (#529 moved this door onto the cached client), and `release()` is idempotent,
            # so this line costs nothing today and keeps the holder count honest if a second refusal ever
            # starts reaching this arm.
            await handle.release()
            await _send_error(session, exc)
            return True
        except httpx.HTTPError as exc:
            # Transport failure. Before any delta reached the client: failover to the next
            # candidate. After the first delta: no server swap over delivered output — the
            # turn is closed honestly (§7, mid-stream semantics).
            await handle.release()
            if created_sent and hooks is not None:
                if resp is not None:
                    await resp.aclose()
                await hooks[0](ok=False, status=200)  # logs status 502 · error_class stream_error
                # The reason for the operator, before the caller's sentence drops it (#650). The
                # class the row carries says a stream died; only this says which machine and why.
                # Resolved per call for the reason `proxy/ssrf.py` gives: the lifespan re-runs
                # `configure_logging()`, which caches bound loggers.
                get_logger("realtime").warning(
                    "engine_stream_died", server=ch.server.name, model=resolved, error=repr(exc))
                # The same ruling as the relayed stream's terminal frame, which had this leak and
                # closed it in #650: this door quoted the transport, and on a tunnel `exc` is
                # `tunnel body failed for server 78: tunnel error engine_gone: …` — an internal
                # server id and the agent's own wording in the caller's `error` event (#206, #289).
                # The event still ships and still carries `stream_error`; only its message changes,
                # to the sentence `proxy/errors.py` now owns for both doors.
                await _send_error(session, OpenAIAPIError(
                    502, f"Upstream stream failed: {stream_failure_message(exc)}",
                    "upstream_error", code="stream_error"))
                await _send(session, "response.failed", response={
                    "id": response_id, "object": "response", "status": "failed",
                    "error": {"code": "stream_error"},
                })
                return True
            # #432's ruling, applied to this walk of the same candidates (#615): the two facts this
            # arm can see are not both about the machine. A `TunnelHeadTimeout` is the router's own
            # window expiring on an engine that took the turn and had not begun its answer — recorded
            # with its own class and `count_error=False`, the route `cold_model` and the route-gap row
            # already take, so it charges neither the server's error rate and routing score nor the
            # fault columns. A link failure is still `transport_error` with the machine charged.
            # #613 ended the mode asymmetry inside that first fact: a directly dialled engine whose
            # `upstream_read_timeout` closed before its response existed at all is the same wait — the
            # proof is this arm's own `resp is None` — and writes the same uncharged row. Only the
            # wait *before* the first delta is in here: a stall after it is the `stream_error` arm
            # above, and #613 left that one the machine's.
            read_before_head = isinstance(exc, httpx.ReadTimeout) and resp is None
            waited = isinstance(exc, TunnelHeadTimeout) or read_before_head
            # The reason, which the caller's `error` event deliberately does not carry (#650). The
            # class on the row says a category; this says which machine and why. Same event name as
            # the HTTP walk's arm, so one grep covers both doors of the same candidate loop.
            get_logger("realtime").warning(
                "dispatch_transport_failure", server_id=ch.server.id,
                server=ch.server.name, model=resolved, waited=waited, error=repr(exc))
            _record_failure(ctx, ch, resolved, 0,
                            UPSTREAM_TIMEOUT if waited else "transport_error", start,
                            count_error=not waited)
            slot.release()
            last_error = exc
            last_error_read_before_head = read_before_head
            continue
        except (WebSocketDisconnect, WebSocketDisconnected, ConnectionError):
            # The realtime client vanished mid-turn (send hit a closed socket): abort the
            # upstream (a tunnel server's in-flight engine request is cancelled too) and log
            # the turn as a completed stream — the HTTP surface's disconnect semantics (§5).
            #
            # #901: `WebSocketDisconnect` had to be added, because it is the class this failure
            # actually raises. Starlette raises it twice over for a vanishing client — from `receive()`
            # on the disconnect frame, and from `send()` by rewriting the transport's `OSError` into it
            # (`starlette/websockets.py:92-96`), which is also why the `ConnectionError` next to it can
            # only come from something that is not the socket. `WebSocketDisconnected` is a different
            # animal: an api-misuse `RuntimeError` for using a session that is not connected, reachable
            # here if we had already closed one. It stays because catching it costs nothing, and it is
            # not the reason this arm was dead.
            #
            # Why missing it was expensive: dropping out of the `try` instead skipped every effect this
            # arm has. The completion hook is what releases the queue slot and writes the row, so the
            # server lost one `max_concurrent` slot permanently per abandoned turn while its health check
            # went on reporting it online, and the turn left no row at all. `docs/routing.md` already
            # ruled what this door answers — a completed stream, with #322's `499 client_cancelled`
            # deliberately left on the HTTP door — so this restores the documented behaviour rather than
            # deciding anything. Session lifetime is unchanged: the exception used to reach the handler's
            # own `except WebSocketDisconnect`, which ended the session just the same.
            if resp is not None:
                await resp.aclose()
            await handle.release()
            if hooks is not None:
                await hooks[0](ok=True)
            return False
        finally:
            # #529's belt: whatever left this attempt, the pooled client goes back. Every arm above already
            # gave it back where it also had a slot and a row to settle, in #264's order; this is for the way
            # out that reaches no arm, and it matters more now than it did. While each attempt owned its
            # client, an exit that forgot was an unclosed object the garbage collector would eventually
            # collect; on a shared pool it is a *holder* that never comes back, which retires nothing, closes
            # nothing, and quietly leaves that server's pool one connection short for the life of the process.
            # `release()` is idempotent, so this cannot hand someone else's entry over, and its bookkeeping
            # is synchronous — the only await inside it is the close of an entry that was retired while this
            # attempt held it.
            await handle.release()

    if tripped_servers and last_failure_status is None and last_error is None:
        retry_after = max(1, int(tripped_retry_after or 1))
        _record_refusal(
            principal, ctx.requested, ctx.virtual_profile, status=503,
            error_class="model_unavailable", model_resolved=tripped_model,
            request_priority=ctx.request_priority, streamed=True,
            admission_note=_admission_note_of(trace),
        )
        get_logger("realtime").warning(
            "engine_trip_all_candidates", servers=sorted(set(tripped_servers)),
            model=tripped_model or named, key_id=principal.key_id, retry_after_s=retry_after,
        )
        await _send_error(session, _trip_refusal(retry_after))
        return True
    if gap_skipped and not missing_endpoint and last_failure_status is None and last_error is None:
        # Every remaining candidate was skipped on remembered knowledge and nobody else said anything,
        # so no engine was contacted and no fault happened. The turn still gets the capability answer the
        # client needs (#233). When a candidate did fail, that answer is relayed instead: an engine that
        # broke is a more truthful report than a route nobody in the fleet has, as in the HTTP walk (§7).
        missing_endpoint = True
    if missing_endpoint:
        await _send_error(session, OpenAIAPIError(
            404, f"No authorized server implements chat completions for model '{named}'",
            "invalid_request_error", code="endpoint_not_supported"))
        return True
    if last_failure_status is not None:
        await _send_error(session, OpenAIAPIError(
            last_failure_status, "Upstream failed before the turn could start",
            "upstream_error", code="upstream_error"))
        return True
    if unreadable_servers and last_error is None:
        # Nothing reached an engine and the only fault was #247's: name the server and say what
        # to fix, instead of reporting a transport failure that never happened.
        await _send_error(session, misconfigured_error(unreadable_servers))
        return True
    if isinstance(last_error, TunnelHeadTimeout):
        # #432's caller-facing answer, on this surface as well (#615). A realtime turn always streams, so
        # the wording it gets is the streamed one: the engine took the turn and sent nothing.
        await _send_error(session, _patience_refusal(True, last_error.head_timeout_s))
        return True
    if last_error_read_before_head:
        # The same wait on a direct dial (#613): same class, streamed wording, this mode's own knob,
        # and no number — the read window rides on no exception the way the tunnel's head timeout does.
        await _send_error(session, _patience_refusal(True, None, direct=True))
        return True
    # #613's wording, on this wire too. The line this replaces interpolated the transport exception, and
    # two things were wrong with that: a read timeout's `str()` is empty, so the turn was refused with
    # `Upstream request failed: `, and on a tunnel the interpolated text names a server id the client has
    # no business seeing (#206).
    await _send_error(session, _transport_failure_error(last_error))
    return True
