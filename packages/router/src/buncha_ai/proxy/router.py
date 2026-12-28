"""OpenAI-compatible /v1 endpoints — the request lifecycle (§5, §6, §7).

Ordering per §5: AUTH (dependency) → VALIDATE → STICKY (Responses API) → RESOLVE
(virtual → concrete) → FILTER (eligibility) → PIN → SLOT (queue) → DISPATCH (transport
+ streaming + failover-before-first-byte) → COMPLETE (release slot · EWMA metrics ·
RequestLog via background writer · refresh pin · record response_id→server).

Non-streaming bodies are forwarded byte-for-byte with the ``model`` field rewritten to
the resolved concrete model — including ``multipart/form-data`` bodies, where only the
``model`` part is spliced (see ``proxy.multipart``). Streaming is SSE chunk-level
passthrough with keep-alive injection, a terminal error event on mid-stream failure, and
client-disconnect cancellation.

Every route declares its client wire protocol (#192 Seam B): dispatch consults a
per-protocol ``WireAdapter`` (``proxy.wire``) for the engine-side path and the SSE usage
scan, and candidate resolution keeps only servers that speak the protocol
(``proxy.protocols``). OpenAI routes keep the verbatim behavior above; the Anthropic
``/v1/messages`` route (#163) dispatches through this same machinery on its own wire —
same-protocol pass-through, no translation, and the client's credential (``authorization``
or ``x-api-key``) never reaches an engine host.

Upstream responses are classified before they reach the client (§7):
- 503 + Retry-After (cold model) → forwarded, not counted against the server.
- 5xx, or 404/405/406/501 on an endpoint whose engine advertises the model but does not
  implement the route → try the next candidate; a capability gap is not a health signal,
  so it is logged as ``unsupported_endpoint`` and never pins the key to that server.
- on the token-count route only, a 200 whose JSON body is a top-level ``error`` object is
  that same gap answer (#231): it fails over as ``unsupported_error_body``, keeping the
  engine's real status on the row, instead of relaying a body with no ``input_tokens``.
- on any other route, that same lied-200 rides to the client as any other engine body does
  (§7) — but when the caller *named the machine* it is also logged as
  ``unsupported_error_body`` and remembered (#340): prevention (#327/#330) cannot cover a
  caller who chose the host, so the row says what happened instead of booking a lie as a
  served request.
- any other 4xx → the engine's own answer, forwarded verbatim: no pin, and no
  success/failure verdict, because a rejected request says nothing about the server.
- 2xx/3xx → success: metrics, log, pin refresh.
Anything not in this router's API surface gets an OpenAI-format 404 from the catch-all at
the bottom of this module, never FastAPI's ``{"detail": …}``. See ``docs/api.md``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from operator import attrgetter
from typing import NamedTuple

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.keys import KeyPrincipal, require_client_key
from ..config import get_settings
from ..db import session_scope
from ..engine_keys import EngineKeyUnreadable, misconfigured_error
from ..genparams import stored_params
from ..logging_config import get_logger
from ..models import (
    AUTH_SOURCE_ANONYMOUS,
    AUTH_SOURCE_KEY,
    CLIENT_CANCELLED,
    QUEUE_BOUND_FLEET,
    QUEUE_BOUND_PER_KEY,
    QUEUE_FULL_CLASS,
    ROUTER_ESTIMATE,
    UPSTREAM_TIMEOUT,
    EngineType,
    KeyPriority,
    ModelStatus,
    ResponseState,
    Server,
    ServerModel,
    User,
    VirtualProfile,
    utcnow,
)
from ..names import match_names, names_match, public_id, split_prefixed
from ..routing import chain_shadow, claims, displacement, lease, sticky, warm_wait, warmth
from ..routing.chain_shadow import ChainShadow
from ..routing.conversation import (
    ConvIdentity,
    IdentityResolution,
    chain_from_body,
    conversation_registry,
    resolve_identity,
)
from ..routing.last_used import last_used_registry
from ..routing.log_writer import enqueue_log
from ..routing.metrics import metrics_registry
from ..routing.patience import RequestPatience
from ..routing.pins import pin_table
from ..routing.priority import parse_request_priority, priority_rank
from ..routing.residency import (
    HOLD_DECLINED_AWARD_ELSEWHERE,
    HOLD_DECLINED_BORROWER,
    HOLD_DECLINED_CLAIM_EXPIRED,
    HOLD_DECLINED_HOLD_CAP,
    EvictionDecision,
    ResidencyHold,
    residency_planner,
)
from ..routing.scheduler import (
    QueueDisplacement,
    QueueRefusal,
    ResidencyStand,
    Slot,
    StartableElsewhere,
    acquire_slot,
    fleet_drain_retry_after,
    queue_full_hint,
    scheduler_registry,
    watch_client_disconnect,
)
from ..routing.scoring import rank_candidates
from ..routing.shared_backlog import BacklogShadow
from ..routing.virtual import order_pool
from ..tunnel.transport import TunnelHeadTimeout
from . import multipart
from .admission import (
    AVAILABILITY,
    CANCELLED,
    CAPABILITY,
    GAP_MEMORY,
    LOAD_FAILED,
    OFFLINE,
    OWNER_PARKED,
    PROTOCOL,
    QUEUE_FULL,
    QUEUE_TIMEOUT,
    REQUEST_TIMEOUT,
    ROUTE,
    SERVER_OFFLINE,
    SWAP_COOLDOWN,
    TRIPPED,
    WARMING,
    AdmissionTrace,
)
from .advertised import (
    advertised_architecture,
    advertised_entries,
    advertised_reasoning_levels,
    advertised_view,
    servers_at_door,
)
from .body_limit import ANSWER_TOO_LARGE, answer_too_large, read_answer
from .eligibility import (
    admission_offline_reason,
    authorized_servers,
    candidates_for_model,
    capability_denied,
    capability_view,
    inactive_owner_ids,
    is_live,
    model_is_available,
    normalise_requested_model,
    resolve_candidates_full,
    route_absent_servers,
)
from .errors import ChainHolderUnavailable, OpenAIAPIError, QueueDepthRefusal, fmt_cap
from .protocols import ANTHROPIC, OPENAI, parse_protocols
from .reassemble import NOT_REASSEMBLABLE, Reassembler, StreamNotReassemblable
from .requirements import Requirements, requirements_for
from .route_gaps import GAP_ENDPOINT, GAP_ERROR_BODY, note_gap, note_route_answered, route_gaps
from .route_matrix import (
    DECISION_DOOR_PATHS,
    ROUTE_BY_PATH,
    SOURCE_KNOWN_BY_VERSION,
    SOURCE_ORIGIN_ANSWER,
    absent_route_refusal,
    logprobs_complaint,
    record_route_note,
)
from .stream_upstream import stream_upstream_for
from .upstream_clients import ClientHandle, client_for
from .wire import (
    RESPONSES_FAMILY,
    _extract_cached_tokens,  # noqa: F401 — re-export: tests import the usage-shape helpers from router
    _scan_sse_usage,
    _sse_error_event,
    _usage_pair,  # noqa: F401 (re-export, same reason)
    wire_for,
)

router = APIRouter(prefix="/v1", tags=["openai"])

# Only for the capacity guard below (#264): a slot that escapes the dispatch loop's failure branch
# is a routing fault an operator cannot see on the Requests page, because the request never gets a
# row, so the log line is the only trace of it.
log = get_logger("proxy")

_DROP_REQUEST_HEADERS = {
    "host", "content-length", "authorization", "connection", "keep-alive",
    "transfer-encoding", "accept-encoding", "proxy-authorization", "te", "upgrade",
    # #163 Phase 2: x-api-key is the Anthropic wire's *client* credential — like
    # authorization it must never reach an engine host. Engine-side credentials come from
    # build_client's protocol-aware injection instead.
    "x-api-key",
    # #950: the caller's cookies are the same class of credential, and the router's own session
    # cookie is the worst one to lose. `lr_session` is set with `path="/"`, so a browser that is
    # signed in also sends it on same-origin `/v1/...` traffic — Swagger's Try-it-out, a JS client,
    # an extension. It used to ride along to the engine, and along the tunnel frame to someone
    # else's agent, which can replay it against `/admin`. Nothing on an inference request needs a
    # browser cookie: the caller's credential is the client key, and the engine's is injected.
    # `set-cookie` is not listed because it is a response header and that direction is already an
    # allow-list (`_FORWARD_RESPONSE_HEADERS`, #267).
    "cookie",
}
# What an upstream may say about its own answer, and nothing else (#267).
#
# The body relay is a pass-through on purpose (§7): the router does not re-serialise an engine's
# JSON, its SSE frames, or its audio bytes. The *header* relay was never such a decision. It used to
# be a deny-list — drop seven names, forward everything else — so any header an engine or a tunnel
# agent invented reached the caller on the router's own origin. Measured on a hand-written agent
# (`/tmp/opencode/pen/pentunnel.py`): `set-cookie: lr_session=forged-by-the-agent` — a session cookie
# named exactly as the router's own, which the router was then signing with its own identity — plus
# `location`, `refresh`, `access-control-allow-origin: *`, `content-disposition: inline` and
# `www-authenticate`. None of those describe a model's answer; the blast radius is the caller's
# browser, and on a tunnel anyone holding a tunnel token can aim it at another user.
#
# An allow-list is the shape that closes the class rather than the six names: it also drops a
# hop-by-hop header the tunnel's `HOP_BY_HOP` set misses. These two are everything the router's own
# behaviour depends on from an upstream — `content-type` (§7's byte-for-byte relay of JSON, SSE,
# audio and images) and `retry-after` (§6.9's cold-model answer, read at `_handle`'s 503 arm and
# forwarded verbatim). Everything else the router sends is generated by it: `x-accel-buffering` on a
# stream, `content-length`, and the error envelopes' `retry-after`.
_FORWARD_RESPONSE_HEADERS = frozenset({"content-type", "retry-after"})

# The *fault* budget: a transport failure or 5xx before any body is streamed costs a connection
# timeout or GPU work already spent, so at most one retry (first candidate + one failover) per §7
# and the walk stops there. It is not an attempt budget: an engine's "no such route" answer spends
# nothing comparable, so it does not consume this budget and the walk keeps going (#233) — see the
# two retry rules in `_handle`.
_MAX_ATTEMPTS = 2

# Upstream statuses that mean "this engine has no such route" rather than "this engine is
# broken". They trigger the same failover as a 5xx, but are not counted against the
# server's error rate: a server that cannot do speech is still a fine server for chat.
_UNSUPPORTED = frozenset({404, 405, 406, 501})

# Stand-in model id for a candidate chosen by endpoint capability rather than by a model
# the client named. Never forwarded to an engine, and never used as a resolved model.
_CAPABILITY_MODEL = "*"

# Responses-family paths, owned by the wire module (#224): the same set decides which stream
# reader runs, and here it marks whose 2xx body carries a response_id worth recording for sticky
# routing (§6.8).

# Paths the warm-handoff guard (#103) gates on single-model servers: chat-style requests
# and embeddings (#154) — on both the engine must have the named model resident before it
# can answer, and embeddings previously hit the engine with no warmth check at all, so an
# embedding request could land exactly in a swap window (the soak's instant 500/502s).
# Capability endpoints select servers by capability instead and are handled by their own
# failover.
# Anthropic token counting (docs/anthropic.md §9, #163 Phase 5): routed like a normal
# chat-family request on the Anthropic wire; when no authorized engine serves the route the
# router answers a documented heuristic estimate instead of the plain 404.
_COUNT_TOKENS = "/v1/messages/count_tokens"

_WARM_GATE_PATHS = frozenset({"/v1/chat/completions", "/v1/completions", "/v1/embeddings",
                              "/v1/messages", _COUNT_TOKENS})  # #192: the gate is warmth, not protocol

# The gate verdicts that **spent wall time** holding the slot (#404). `ensure_warm` holds a candidate out
# for four reasons, and three of them are waits the caller is sitting through: `probe_failed` spends up to
# `warm_probe_timeout_s`, `loading_timeout` waits out `warm_wait_timeout_s` polling a load the engine said
# it was doing, `probe_busy` waits out `warm_probe_wait_s` behind a mid-swap engine. `cooldown` is not a
# wait — it answers instantly from a remembered deadline — so it is absent here: a verdict that held
# nothing for nobody cannot be what a departed caller died of.
_WARM_GATE_WAITS = frozenset({"probe_failed", "loading_timeout", "probe_busy"})

# #231: LM Studio's Anthropic shim answers the count route with **HTTP 200 whose body is an error**
# (`{"error": "Unexpected endpoint or method. (POST /v1/messages/count_tokens)"}`) — a route the
# engine does not have, wearing a success status. `_UNSUPPORTED` cannot see that, so on this route
# only the shape is read: a JSON object whose top level carries an `error` key. It is recorded under
# its own class (`GAP_ERROR_BODY`, so the ledger says which kind of gap this was; #234 groups the
# gap-shaped classes) while the row's `status` stays the engine's real 200 — the truth is that the
# engine lied, not that the router failed. The shape is matched, never a vendor's wording, and no
# other route is touched *for the client*: engine bodies ride byte-for-byte (§7), LM Studio's error
# bodies included.
#
# #340 adds the ledger half, and only where prevention cannot reach. #327/#330 already stop sending
# a request to a host whose route is proven absent, so a lied-200 on another route is only reachable
# when the caller named the machine — a `<server>/` request is the caller choosing that host, and the
# router forwards whatever the verdict says. There, booking the row as a served 200 makes the one
# blind spot invisible (the maintainer's answer on #323, comment 8962, option 3): the row now carries
# `GAP_ERROR_BODY` with the engine's real 200, and the gap is `note`d like an engine's own 404 is, so
# that route stops being offered on that machine until something re-asks it (#233's drop events). The
# body still rides out unchanged; only the row and the memory change. Where the caller did *not* name
# a machine nothing is marked, because a transient error body in a 200 must not take a working route
# away from every caller — that fleet is #327's job, and its own answer is what this ticket follows.


def _answers_no_route_in_a_success_status(resp: httpx.Response) -> bool:
    """True when an engine's 2xx answer is an error object rather than an answer (#231, #340).

    Deliberately narrow: the top level must be a JSON object holding an `error` key. A body that is
    a list, a non-JSON answer, or a success object with an unrelated `error` field is not a gap.

    Consulted in two places, and nowhere else: the count route, where it means what 404 means on
    other routes and the walk fails over (#231), and any other route on a caller-named machine,
    where it marks and remembers the row without changing the response (#340). A streamed answer is
    never read this way — the bytes are on their way to the client already, and buffering them to
    look for a shape is what #266 exists to prevent.
    """
    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError):  # not JSON at all → not this shape
        return False
    return isinstance(data, dict) and "error" in data


def _warm_probe_body(path: str, model: str) -> dict:
    """1-token internal warm-up payload (#103 Tier 2). A minimal, valid request on the
    target path: on a JIT engine the probe *is* the model load, and only the probe is
    exposed to the swap window — never client traffic."""
    if path == "/v1/completions":
        return {"model": model, "prompt": "warmup", "max_tokens": 1}
    if path == "/v1/embeddings":
        return {"model": model, "input": "warmup"}  # #154: smallest valid embedding call
    return {"model": model, "messages": [{"role": "user", "content": "warmup"}], "max_tokens": 1}


@dataclass(frozen=True)
class _Endpoint:
    """How one POST path is dispatched (§5, §7)."""

    path: str
    protocol: str = OPENAI  # client wire protocol this route serves (#192 Seam B, proxy.wire)
    multipart: bool = False  # normally multipart/form-data (carries a file part)
    requires_model: bool = True  # a `model` field is needed to pick candidates
    required_fields: tuple[str, ...] = ()  # other presence-checked fields (§2 thin validation)
    fanout: bool = False  # model optional: fall back to every authorized server
    retry_on_missing: bool = True  # upstream 404/405/501 means the engine lacks the route
    gen_params: bool = False  # generation endpoint: per-model generation defaults apply here (#150)
    # #690: whether a request on this route is a **turn of a conversation**, and so may carry a
    # conversation identity. The stateless single-shot routes — one image, one speech, one
    # transcription — have no turns to accumulate and no prompt cache to keep warm across them, so a
    # residency hold on them buys nothing and only occupies a machine. The flag is read at the one
    # place the identity is computed, which is what makes it exempt those requests from every
    # residency touchpoint at once: the shadow, the hold, the dispatch note and the chain instrument
    # all take `conv`, and a NULL there means "no conversation", not "a short one" (#66). A multipart
    # upload already answers that way because a file body carries no chain; what this closes is a
    # JSON body on these routes that happens to carry `messages` — a shape a client can send and the
    # router forwards verbatim (§2), which until now became a resident conversation.
    # #984 (ruled 2026-12-23, "for now", reopened on evidence): embeddings and the structured-decision
    # doors are single-shot for the same reason and are exempted too; moderations remains on the
    # conversation-turn default because the ruling did not name it.
    conversation_turn: bool = True


# The router's API surface (§5). Anything not listed here is answered by the catch-all.
_ENDPOINTS: dict[str, _Endpoint] = {
    ep.path: ep for ep in (
        _Endpoint("/v1/chat/completions", gen_params=True),
        _Endpoint("/v1/completions", gen_params=True),
        # #984: embeddings are stateless single-shot like speech/image — no conversation identity,
        # no residency ask (the warm gate stays: #154 still gates on model warmth).
        _Endpoint("/v1/embeddings", conversation_turn=False),
        _Endpoint("/v1/responses", gen_params=True),
        _Endpoint("/v1/responses/compact", gen_params=True),
        # #690: the six routes below are the stateless single-shot surface — one answer per request,
        # no history to carry — so none of them is a conversation turn and none of them can hold a
        # machine's residency. Bodies are forwarded to the engine exactly as sent either way.
        _Endpoint("/v1/images/generations", conversation_turn=False),
        _Endpoint("/v1/images/variations", conversation_turn=False),
        _Endpoint("/v1/images/edits", multipart=True, conversation_turn=False),
        _Endpoint("/v1/audio/speech", conversation_turn=False),
        _Endpoint("/v1/audio/transcriptions", multipart=True, conversation_turn=False),
        _Endpoint("/v1/audio/translations", multipart=True, conversation_turn=False),
        _Endpoint("/v1/moderations", requires_model=False, fanout=True),
        # #913: the two structured-decision doors. A decision model is **non-generative** — the caller
        # sends a `state` plus typed questions and gets typed answers back with calibrated probabilities
        # (per-option masses, a confidence, `diagnostics`), so there is no prose to parse and no
        # conversation to carry. The maintainer ruled the purpose in chat on 2026-12-21 (comment 27868):
        # "It's not about choosing a model, it's a decision model that allows someone to use a model to
        # make a decision via the API." The two shapes are vLLM's — `/v1/systemone` is the TypeSafe
        # shape, `/v1/decisions` the OpenAI Decisions shape — and both ride through byte-for-byte: vLLM
        # validates these bodies itself, including rejecting unknown top-level fields with a 400, so the
        # router adds no shape vocabulary of its own (§2 thin validation deliberately does not reach here).
        # An engine that does not mount the door answers 404/405/501 like any other gap, and #233's
        # memory does the rest. Two things say *more* than that now, one per dimension: whether a model
        # *offers* the door is a declared #64 capability flag, per door, and whether a machine *mounts*
        # it is a route-matrix verdict (#913's ruling of 2026-12-22 puts both surfaces in the battery),
        # so eligibility can rule a host out before dispatch instead of paying for the discovery.
        # gen_params stays off (a
        # decision body has no sampling parameters), and these paths are outside `_WARM_GATE_PATHS`, as
        # the image and audio family is: no valid 1-token probe body exists for either shape, so a JIT
        # decision engine pays its swap inside the caller's request rather than inside a probe.
        # #984: decision doors are stateless single-shot — no conversation identity, no residency
        # ask; their exclusion from the warm gate stays (#913).
        _Endpoint("/v1/systemone", conversation_turn=False),
        _Endpoint("/v1/decisions", conversation_turn=False),
        # #192 (Seam B): the Anthropic Messages route, mounted by #163's front door
        # (`@router.post("/messages")` below). The full machinery applies to it: protocol-filtered
        # eligibility, warm gate, queue/slots, failover, and Anthropic-shaped usage accounting.
        # gen_params stays off: #150 stored defaults are OpenAI-shaped and must not leak into a
        # Messages body — there is no translation layer to map them onto Anthropic's names, and
        # adding one is the separately deferred decision (#163 §13). #159 usage injection is
        # OpenAI-chat-only anyway — an Anthropic stream carries usage in its own events.
        # #163 §2: thin validation only — presence of the three required fields is checked,
        # everything else (system blocks, tools, thinking history, sampling params…) rides
        # through unparsed and byte-identical; a body that fails here never reaches an engine.
        _Endpoint("/v1/messages", protocol=ANTHROPIC, required_fields=("messages", "max_tokens")),
        # #163 §9: token counting rides the same protocol filter, warm gate, queue, and
        # endpoint-missing failover as Messages. The count request itself never loads a JIT
        # model (a count does no inference), so the warm gate probes it via the Messages
        # generation path — residency is exactly what makes a count exact. max_tokens is not
        # required here: Anthropic's own count_tokens takes model + messages (+ system/tools).
        _Endpoint(_COUNT_TOKENS, protocol=ANTHROPIC, required_fields=("messages",)),
    )
}


def protocol_for_path(path: str) -> str:
    """Which client-facing wire a mounted path speaks (#163 Phase 7, docs/anthropic.md §7).
    The endpoint table is the single source of truth; the exception handler uses it so a
    router-generated error is rendered in the envelope of the door it actually happened at —
    raise sites (auth, queue, rate cap, routing) stay protocol-agnostic. Any other path
    speaks OpenAI, unchanged."""
    ep = _ENDPOINTS.get(path)
    return ep.protocol if ep is not None else OPENAI


def protocol_for_request(request: Request) -> str:
    """Which wire *this* request speaks: its mounted path (#163 §7), plus the one header case.

    `/v1/models` and its retrieve answer both shapes from a single path, selecting on
    ``anthropic-version`` — so a router-raised error at that path happened at the door the header
    chose, and must be rendered there (#192 comment 5017's gap 2: that header selects the door's
    discovery shape *and* its filter, not only the request route).
    """
    if request.url.path.startswith("/v1/models") and request.headers.get("anthropic-version"):
        return ANTHROPIC
    return protocol_for_path(request.url.path)


# #159: streaming usage capture. These engine families were live-verified (2026-10-22 probes on
# the maintainer fleet) to accept ``stream_options.include_usage`` on the OpenAI chat routes and
# report usage when asked — so the router injects it for their streams when the requester did
# not configure stream_options (injection in _dispatch, relay stripping in _sse_stream). strata
# is deliberately absent: it already emits usage chunks unasked, so it needs no injection, and
# it must not get the stripping — clients see usage events on strata streams today. Other
# OpenAI-compatible families (vllm/ollama/llama.cpp/openai) are candidates but unproven on this
# fleet; add them only once live-verified. Values match Server.engine_type (EngineType values).
_USAGE_INJECT_ENGINES = {"lmstudio", "omlx"}
_USAGE_INJECT_PATHS = {"/v1/chat/completions", "/v1/completions"}

# Model families for #154 drain affinity on single-model servers: a JIT engine reloads
# whenever a *family* (chat vs embedding, …) alternates, so a drained single-model
# server prefers same-family waiters. The family follows the engine-reported capability
# when there is one (an embedding-capable model is "embed" even on a chat path);
# otherwise the request's endpoint family. "" (model-agnostic waiters) joins no family.
_PATH_FAMILIES: dict[str, str] = {
    "/v1/chat/completions": "chat",
    "/v1/completions": "chat",
    "/v1/responses": "chat",
    "/v1/responses/compact": "chat",
    "/v1/embeddings": "embed",
    "/v1/images/generations": "image",
    "/v1/images/variations": "image",
    "/v1/images/edits": "image",
    "/v1/audio/speech": "audio",
    "/v1/audio/transcriptions": "audio",
    "/v1/audio/translations": "audio",
    "/v1/moderations": "moderation",
    # #913: the decision doors are their own family. A JIT engine that swaps to answer a decision
    # request swaps to a checkpoint with a decision head, which is the same cost shape as an audio
    # swap, not a chat one — and a family label is only ever used to group waiters at a drain point
    # (#154), so a name no engine reports as a capability still sorts correctly.
    "/v1/systemone": "decision",
    "/v1/decisions": "decision",
    "/v1/messages": "chat",  # #192 Seam B: the Messages route is a chat-family stream
    _COUNT_TOKENS: "chat",  # #163 §9: counted on the same family, gated on the same residency
}


def _model_family(sm: ServerModel | None, path: str, model: str) -> str:
    """Family label handed to the scheduler for drain-point affinity (#154)."""
    if not model:
        return ""
    if sm is not None:
        try:
            caps = json.loads(sm.capabilities_json or "{}")
        except ValueError:
            caps = {}
        if isinstance(caps, dict) and caps.get("embedding"):
            return "embed"
    return _PATH_FAMILIES.get(path, "chat")


class HoldWait(NamedTuple):
    """What a residency hold cost, and how it ended (#473 item 2).

    `waited_ms` is what the caller actually spent, which is the figure the ledger records: a caller
    that abandoned a 300 s hold after 4 s spent 4 s, and the fleet's residency cost is the sum of
    those, not the sum of the ceilings.

    `ended_by` names the reason the waiting stopped **when the waiting is what stopped it**. Two endings
    qualify, both ones a reader cannot recover from `residency_wait_ms` alone: `hold-cap-reached`, this
    caller's own ceiling — on the live fleet 22 holds in 24 h ran to it with nothing written on the row, so
    `scripts/queue_guard.py` SPEC-H1 inferred it from "wait >= 98 % of the cap", a threshold on the wrong
    clock, since the wait is measured from the first ask and the cap is what the caller spent, so a slow
    event loop and a genuine ceiling read the same — and since #572 `award-elsewhere`, where the fleet award
    granted this caller a slot on a machine its hold was not about and the wait stopped there. A pair that
    freed, and a caller that hung up, are not declines of anything, and both are legible in `waited_ms`.

    #446 considered writing the planner's release reason here, and does not: `residency_declined_by`
    answers "why was this caller not held", and a row that waited 5 s and then read `grace-elapsed` would
    be saying two different things about one request under SPEC-H2's own nose. What #446 wants to know
    about a wait it cannot see in that column arrives in its two own fields instead — the last answer
    that actually imposed a wait, kept from wherever the waiting happened to stop:

    * `bound_by` names **what bounded the wait** (`turn` / `window` / `grace` / `hold-cap`), which is the
      difference between "the router knew how long this would take" and "nothing measured it". A row that
      waited 300 s with `hold-cap` is a machine the residency rule could not price; the same row with
      `grace` says the grace was configured past the ceiling.
    * `pair_waiters` is how many other requests were standing for this machine and model at that
      evaluation. This is what makes #446's ruling testable from the ledger: a cap-length hold with 0 is
      the mechanism working against a patient caller, and with 3 is a queue being starved by a warm
      prefix.

    Taking the last wait-bearing answer rather than the first means the row describes the evaluation that
    decided the tail of the wait the caller actually paid. A caller re-asks every `_HOLD_POLL_MS`, so
    there is no single "the wait's bound", and the first answer's bound describes a situation that
    stopped being true seconds in.
    """

    waited_ms: int
    ended_by: str | None = None
    bound_by: str | None = None
    pair_waiters: int | None = None
    # #569: whose claim the caller was waiting behind, from the same last wait-bearing answer as
    # `bound_by` and `pair_waiters`, for the same reason — a row that said "waited 40 s behind a
    # stranger" and "bounded by grace" had to have both facts describing one evaluation. Two
    # relations, never an account id: see `ResidencyHold`. None where the relation was not known.
    holder_same_account: bool | None = None
    holder_owns_asked: bool | None = None
    # #765: the caller's own relation to the machine the hold was about, carried for the same reason
    # and from the same answer. #632's population is three relations, and without this one a row could
    # say a stranger's claim held it and still not say whether the caller owned the box.
    caller_owns_asked: bool | None = None


async def _await_residency_hold(ask: Callable[[], ResidencyHold | None], *,
                                cap_ms: int,
                                disconnect_check: Callable[[], Awaitable[bool]] | None,
                                stand: ResidencyStand | None = None,
                                borrower_ms: int | None = None) -> HoldWait:
    """Wait out a residency hold (#439), in slices, **re-asking**, and stop the moment the pair frees.

    #441 is why this re-asks rather than sleeping one number. The first version asked once and slept
    what it was told, so a wait computed while the resident was still generating ran on after that
    conversation finished, ran on past the grace it was never given, and ended at the ceiling: 299.75 s
    measured on the live fleet, for a cache whose owner had gone quiet minutes earlier and was not
    coming back. The planner's `wait_ms` is an outer bound on *this evaluation*, so the caller sleeps a
    slice and asks again — which is what makes "the resident's grace ran out" and "its turn completed"
    a release rather than a coincidence inside a sleep.

    Slicing rather than one long `sleep` keeps #169's discipline for the same reason: a caller that
    closes its connection while held is not allowed to keep being held, because a hold spends engine
    availability on a request nobody wants any more. `disconnect_check` is injected by the caller for
    the same reason the scheduler's is (#169) — waiting for a client's transport is not routing's
    business to know how to do.

    `cap_ms` is re-checked against the wall clock, not against the slices summed, so the ceiling is a
    ceiling even with a slow event loop. `ask` returning None or a wait-free answer ends the hold:
    that is the pair being claimable, and it is also how a planner fault releases the caller — a
    residency error must never become a stalled request.

    Returns a `HoldWait`: the milliseconds actually waited, so the ledger records what was spent
    rather than what was planned — a caller that abandons a 300 s hold after 4 s spent 4 s, and a
    caller released two seconds into its grace spent two — plus, for the one ending the number
    cannot show, the reason the waiting stopped. Only the ceiling sets that: a pair that freed and a
    caller that left are both legible in `waited_ms`, and #439 admits a caller that paid its ceiling,
    so the row otherwise says "waited 300 s" and leaves a reader to guess whether the mechanism ever
    had a chance to release it (#446 is exactly that question, and 22 holds a day is not evidence
    either way until the row says which way it ended).

    The other two fields are the last answer that **imposed** a wait — `bound_by` for what bounded it
    and `pair_waiters` for who else was standing for the pair — recorded for the reasons `HoldWait`
    gives, which are #446's whole instrument.

    `borrower_ms` (#632, #570's ruled owner clause) is what is left of the total a **borrower's** warm
    claim may keep this caller out of the machine its own account owns. It arrives from the planner's first
    answer rather than being re-derived here, so the number that can end this wait and the bound that names
    it are one evaluation of one rule. Enforced against the wall clock like `cap_ms`, and ending the wait
    the same way — with a reason the row can read, `borrower-cap-spent` — because a caller the ruling gave
    20 s of must not pay 300 s simply because the slices it was told to sleep happen to be shorter. The
    two ceilings answer different questions and both have to hold: `cap_ms` says "the router could not price
    this wait, so it stops counting here", this says "the wait was priced, and this account has already
    given this box enough". Nothing about the resident changes either way: its turn in flight runs to its
    end, and what ends is the caller's claim to wait for it.

    `stand` (#473 item 1) is the caller's place in the queue, stamped here with the instant it will next
    re-ask. A machine holding its next slot for this waiter has no other way to know when the release it
    is waiting for is due, and #400's rule is that a deadline — not a coincidence — is what re-runs a
    held dispatcher.

    #572 adds the one release the re-ask can never find: `stand.granted_elsewhere_at`, set by a machine
    that handed this waiter a slot while its stand binds a different box. SPEC-H4 says a hold belongs to the
    machine that dispatches, so that grant is not a reason to keep paying — the pair being waited for will
    not serve this request, and the seconds spent on it buy nothing. Measured on `router.example` 2026-12-04 that was
    4,562 s of the day's 8,909 hold seconds, on 76 rows served on a box other than the one they waited for,
    37 of which were never re-asked at all because the granting box runs no residency. `stand.wake` is the
    same fact as a signal, so the caller leaves at the grant rather than at the next poll slice, and the slot
    it was granted is not held idle while it finishes paying a wait it cannot use.
    """
    started = time.monotonic()
    bound_by: str | None = None
    waiters: int | None = None
    # #569: the holder's relations travel with `bound_by` and `waiters` for exactly their reason —
    # only an answer that put a wait in front of the caller has a claim to describe, and the row has
    # to read all three as one evaluation. A released hold therefore still says whose claim the caller
    # paid part of, which is the half of #570's capped population a first-answer-only record missed.
    same_account: bool | None = None
    owns_asked: bool | None = None
    caller_owner: bool | None = None
    while True:
        if stand is not None and stand.granted_elsewhere_at is not None:
            # #572 (SPEC-H4): the fleet award handed this caller a slot on a box its hold was not about, so
            # the pair it was waiting for will never serve it. Every other release here is the pair coming
            # round; this one is the caller leaving, which is why it gets its own `ended_by` rather than
            # reading as a short wait: the seconds below defended a machine this request then walked away
            # from, and the row has to be able to say that. `residency_wait_ms` stays what was spent, so the
            # figure is honest and the reason is on the row beside it.
            return HoldWait(int((time.monotonic() - started) * 1000),
                            HOLD_DECLINED_AWARD_ELSEWHERE, bound_by, waiters,
                            same_account, owns_asked, caller_owner)
        hold = ask()
        if hold is None or not hold.wait_ms:
            # Only the ceiling is an ending this column reports. A release carries its own reason
            # (`grace-elapsed`, `window-elapsed`, and on a pre-#664 row `turns-elapsed` or
            # `pair-contended`) and it is tempting to write it, but
            # `residency_declined_by` answers "why was this caller not held", and a row that waited 5 s
            # and then reads `grace-elapsed` says two things about one request. #446's information
            # arrives instead in `bound_by` and `pair_waiters`, both of which describe a wait rather than
            # pretending not to have happened.
            return HoldWait(int((time.monotonic() - started) * 1000), None, bound_by, waiters,
                            same_account, owns_asked, caller_owner)
        # Only answers that put a wait in front of the caller have a bound to report; the count travels
        # with them, so the two on the row are facts about one evaluation.
        bound_by, waiters = hold.bound_by, hold.pair_waiters
        same_account, owns_asked = hold.holder_same_account, hold.holder_owns_asked
        caller_owner = hold.caller_owns_asked
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if elapsed_ms >= cap_ms:
            return HoldWait(elapsed_ms, HOLD_DECLINED_HOLD_CAP, bound_by, waiters,
                            same_account, owns_asked, caller_owner)
        if borrower_ms is not None and elapsed_ms >= borrower_ms:
            # #632 (#570's ruled owner clause): this caller has now been kept out of the machine its own
            # account owns for the ruled total against a borrower's warm claim. The pair is still held and
            # the resident's turn is still running — what ends is the caller's claim to wait for it, and the
            # caller goes to the queue behind that turn. Reported with its own `ended_by` for the reason
            # #446 gives the ceiling: without it a reader sees `residency_wait_ms` 20,000 and cannot tell
            # "the borrower's run finished" from "this account was cut off", which is the exact question the
            # ruling was written to be able to answer.
            # `bound_by` stays the last answer's, exactly as #473 left it for `hold-cap-reached`: the column
            # says what the router thought would end the wait, and this column says what actually did.
            return HoldWait(elapsed_ms, HOLD_DECLINED_BORROWER, bound_by, waiters,
                            same_account, owns_asked, caller_owner)
        if disconnect_check is not None and await disconnect_check():
            return HoldWait(int((time.monotonic() - started) * 1000), None, bound_by, waiters,
                            same_account, owns_asked, caller_owner)
        pause_ms = min(_HOLD_POLL_MS, cap_ms - elapsed_ms)
        if borrower_ms is not None:
            # The borrower bound is a deadline like the ceiling, so the caller does not sleep past it and
            # wake into a wait the ruling already ended.
            pause_ms = min(pause_ms, borrower_ms - elapsed_ms)
        if stand is not None:
            stand.reask_at = time.monotonic() + pause_ms / 1000.0
        if stand is not None and stand.wake is not None:
            # #572: sleep *or* wake. A grant on another box is a fact the scheduler knows the instant it
            # happens, and the 250 ms slice exists (#441, #169) to make a caller responsive to releases it
            # cannot otherwise see — a release it has been told about should not have to wait for the slice
            # that was meant to discover it.
            try:
                await asyncio.wait_for(stand.wake.wait(), timeout=pause_ms / 1000.0)
            except TimeoutError:
                pass
        else:
            await asyncio.sleep(pause_ms / 1000.0)


_HOLD_POLL_MS = 250  # disconnect granularity while held: responsive, and cheap next to a 300 s ceiling


@dataclass
class Choice:
    server: Server
    model: str
    sm: ServerModel | None  # the candidate's model row (carries #150 generation defaults)


@dataclass(frozen=True)
class ChainRehome:
    """SPEC-C1's acting half (#355): this chained turn continued somewhere other than its holder.

    Two facts, both about the machine that is **gone**, because that is the only machine whose
    behaviour this decision changed: which one it was, and which of the three ways it could not serve
    the turn (`offline`, `owner_parked`, `availability`) is written on the row beside it. The machine
    the turn landed on needs no field — `server_id` on the same row already names it.

    A bare id, no foreign key, as with `flip_pinned_server_id`: the row outlives the server, and a
    refusal or a re-home recorded against a machine later deleted must keep saying which one it was
    rather than pointing at nothing.
    """

    server_id: int
    reason: str


@dataclass
class _Ctx:
    principal: KeyPrincipal
    requested: str
    request_priority: KeyPriority
    virtual_profile: str | None
    path: str
    # #234 Part 2: the upstream path this walk sends (`wire.upstream_path(path)`), kept on the context
    # so the recorders can tell the route-gap memory that an engine answered this route with something
    # other than "no such route". None until the walk has chosen its wire (#163: the two doors can name
    # different paths).
    engine_path: str | None = None
    pinned_id: int | None = None  # pin present at dispatch (None = none / sticky)
    sticky: bool = False  # served via previous_response_id, not the pin table
    queue_wait_ms: int | None = None  # time spent waiting for a slot on this attempt
    # #513 (SPEC-F4's acting half): what this attempt's wait did to somebody else's place in the queue,
    # and what somebody else's priority cost it. Written from the `Slot` when the wait ended in a slot and
    # from the `QueueRefusal` when it ended in a refusal, and None both times when nothing happened — which
    # is every request that took a free slot or queued below the depth bound (#66).
    queue_displacement: QueueDisplacement | None = None
    # #211: the warm-handoff load window on this attempt (#103) — slot grant to dispatch, measured by
    # the clock the gate already runs against. None means no gate ran (not a single-model server, not a
    # warm-gate path, or the candidate was dropped before the gate); 0 means the gate ran and found the
    # model resident. Reset per candidate below, so a value from a skipped candidate cannot ride onto the
    # next server's row (#66: absent and zero mean different things).
    warm_gate_ms: int | None = None
    # #1102: the flip predicate for a gate-less machine, read from `last_used_registry` at dispatch
    # (before this attempt records its own success). None means the question was not asked.
    router_flip: bool | None = None
    # #165 Phase 1: conversation identity for the log (None when the instrument is off, the caller has
    # no key, or the body carries no canonicalizable chat messages). Since #514 these four are the
    # *resolved* identity: what the messages said, unless the caller named a parent that filled a gap the
    # messages left — then the row follows the parent. Where a named parent disagrees with a chain the
    # router recognised, the messages keep the identity. Either way `conv_parent_verdict` records which of
    # those happened.
    #
    # `conversation_id` is no longer instrument-only: #868 keys §6.4's connection pin on it, so the pin a
    # caller benefits from is the one the conversation on this very row wrote, and a request with no
    # conversation reads nothing and records nothing. The other three stay instrument-only.
    conversation_id: str | None = None
    conv_turn_no: int | None = None
    conv_prefix_blocks: int | None = None
    conv_chain_chars: int | None = None
    # #514: what the caller's `previous_response_id` contributed to the identity above — see
    # `routing/conversation.resolve_identity`. NULL when no parent was named, which is not the same
    # answer as "the parent agreed".
    conv_parent_verdict: str | None = None
    # The fingerprint's own id, kept beside the resolved one because the residency planner tracks
    # which conversation physically held a machine's prefix, and a parent the router was told about
    # is not evidence about an engine's cache. #514's boundary: a supplied parent never becomes a
    # residency claim, so this — never `conversation_id` — is what `note_completion` is given. NULL
    # when nothing was inferred, exactly as before #514.
    conv_fingerprint_id: str | None = None
    # #165 Phase 2b shadow residency decision for this attempt (None = shadow off / no
    # conversation identity). Recorded only: nothing here changes an admission decision.
    shadow_conv_eligible: bool | None = None
    shadow_hold_ms: int | None = None
    shadow_saved_ms: int | None = None
    shadow_interrupt_id: str | None = None
    # #532's Q2 ruling: the machine the four figures above were computed from. The shadow is asked of the
    # candidate the walk queued against, which is not necessarily the machine that answers.
    shadow_residency_server_id: int | None = None
    # #439 Phase 3 residency enforcement for this attempt, filled only where a hold could have been
    # made at all: `conv_residency_enabled` on *and* this server flagged `residency_enabled`.
    # `residency_wait_ms` is what this caller actually waited before a slot was taken (0 when
    # residency was consulted and the arrival was allowed through — a continuation of the resident,
    # or a resident below the floor). #465: each reason says whose size or state it measured, because
    # a reason that reads as a verdict on this caller but was computed from another conversation's
    # chain gets answered as though it were. `residency_declined_by` is the rule that refused a hold
    # that was considered — and, since #473 item 2, the rule that *ended* one: a caller held to the
    # ceiling of its own patience answers `hold-cap-reached`, which is the only way a reader can tell
    # "the wait ran out" from "the pair freed late" without guessing at the wait figure.
    # `residency_wait_bound` (#446) names **which rule produced the wait** — `turn`, `window`, `grace`,
    # or `hold-cap` for "nothing measured bounds this, only the caller's ceiling does" — and is non-NULL
    # exactly where a wait was imposed, so it never contradicts `residency_wait_ms`. `residency_pair_waiters`
    # (#446) is how many requests other than this one and the pair's own owner were standing for the same
    # machine and model at that evaluation; 0 and NULL are different answers and both are recorded: 0 is
    # "this caller was alone behind the owner, so the full slice applied", NULL is "residency never asked".
    # All five stay None when residency was never consulted, which keeps "not evaluated" distinct
    # from "evaluated and admitted" (#66).
    residency_wait_ms: int | None = None
    # #532's Q1 ruling (2026-12-20): one wait column per ask, so each number attaches to the machine
    # recorded beside it. `residency_wait_ms` is the **first** ask's — the box this attempt queued against,
    # `residency_asked_server_id` — and this is the **second**'s, the box SPEC-Q1's fleet award granted
    # after it moved the request, `residency_reask_server_id`. It stays None whenever no second ask
    # happened, including every row that was not moved. What this caller really waited is the sum of the
    # two; every aggregate that means "seconds spent holding" adds them.
    residency_reask_wait_ms: int | None = None
    residency_saved_ms: int | None = None
    residency_declined_by: str | None = None
    residency_wait_bound: str | None = None
    residency_pair_waiters: int | None = None
    # #532's record half: which machine each of those asks was about. The gate is asked per candidate, and
    # SPEC-Q1's fleet award can grant the slot elsewhere, so a wait cannot say on its own whether the seconds
    # defended the box that served or one the request walked away from.
    # `residency_asked_server_id` is the machine asked on the candidate walk (the box this attempt queued
    # against), and its wait is `residency_wait_ms`; `residency_reask_server_id` is the machine asked after
    # the award moved the request (#531), and its wait is `residency_reask_wait_ms`. A reask id being
    # non-NULL is also the record that this dispatch was moved at all. None where that question was never
    # asked, like the waits and the verdicts above (#66).
    residency_asked_server_id: int | None = None
    residency_reask_server_id: int | None = None
    # #569: whose warm claim this row's wait was defending, as two relations rather than an account id
    # (#206 — the ledger is read by grantees, and an account column would make every residency read a
    # disclosure; `caller_is_owner` set the precedent for shipping the relation instead). Written from
    # the answer that decided the row's wait, so all three of `residency_wait_bound`,
    # `residency_pair_waiters` and these describe one evaluation.
    # `residency_holder_same_account`: was the pair held by this caller's own account.
    # `residency_holder_owns_asked`: was it held by the owner of the machine the question was asked of —
    # half of #570's capped population, a stranger's claim against somebody else's box.
    # `residency_caller_owns_asked` (#765): was the caller that machine's owner — the third relation
    # #632's cap tests, without which its population could not be counted from the ledger at all.
    # None where the relation could not be known: no resident, a resident older than this build, or a
    # keyless request with no account (#66 — unknown, not false).
    residency_holder_same_account: bool | None = None
    residency_holder_owns_asked: bool | None = None
    residency_caller_owns_asked: bool | None = None
    # #352 shadow displacement verdict for this attempt, evaluated at the same dispatch boundary as
    # the residency shadow above and for the same reason: the answer rides the log row and changes
    # nothing. All three stay None when no question was asked (shadow off, no pin, or the pinned
    # machine able to start this request now), which is "not evaluated" rather than a verdict (#66).
    # `flip_pinned_server_id` is the machine the pin named, so a row that moved elsewhere still says
    # which machine went under-used.
    # `flip_outranking` (#673) is the count those verdicts were weighed against and the one this row
    # could not carry: live waiters on the pinned machine holding a strictly better rank than this
    # request. It is set at the same instant as the verdict, from the same read, and stays None on the
    # `chain` verdict, which is returned at the response-state door before the count is ever taken.
    # 0 is a real answer — "asked, and nobody outranks this request" — which is exactly the case a
    # `no_alt` row used to be unable to distinguish from the rule's own trigger.
    flip_verdict: str | None = None
    flip_pinned_server_id: int | None = None
    flip_cost_ms: int | None = None
    flip_outranking: int | None = None
    # #475: the start-now / wait-for-warm trade this dispatch made, read from the order #314 built and
    # recorded beside it. Set once per request, before the first candidate is tried, from the same
    # startability read the order was built from: `warm_wait_spared_server_id` is the machine with this
    # model resident that the order passed over, `warm_wait_ms` is how long it was projected to free up,
    # `warm_wait_cost_ms` is what the chosen machine's rebuild was expected to cost, and the verdict says
    # which side was cheaper or whether one side could not be priced. None across all four when no trade
    # was observed — the switch off, one candidate, nothing resident-but-busy to spare — which is "not
    # evaluated" rather than "the order was right" (#66).
    warm_wait_verdict: str | None = None
    warm_wait_spared_server_id: int | None = None
    warm_wait_ms: int | None = None
    warm_wait_cost_ms: int | None = None
    # Whether `warm_wait_ms` is a projection (that machine's depth times its measured mean served time)
    # or #362's one-second floor. Stored beside the figure so a reader can tell which population the
    # comparison was made over. None with the rest of the group when no trade was observed.
    warm_wait_drain_measured: bool | None = None
    # SPEC-C1's shadow half (#355 comment 13434) for **this chained turn**, evaluated from the body
    # the router already parsed and thrown away. The ruling is that a `previous_response_id` chain
    # may re-home only when the conversation can be reconstructed, and that reconstruction is judged
    # from the request in hand — never from a history the router kept. So this field describes the
    # shape of a body, holds none of it, and changes nothing. It is not the acting half: the forced
    # move sits beside it as `chain_rehome` below, and the priced swap — holder up but busy — still
    # waits on #414's measured hand-over price.
    #
    # None means the question was not asked — the switch off, or a turn that never named a
    # `previous_response_id` — which reads "not evaluated", never "this chain could not move" (#66).
    chain_shadow: ChainShadow | None = None
    # SPEC-C1's acting half (#355): set when this chained turn continued on a machine other than the
    # one holding its prefix, because that machine could not serve the turn at all and the body
    # carried the conversation. Names the holder it left and the reason. None for every turn that ran
    # the pinned route, for every non-chained turn, and for a chained turn that was refused instead —
    # which reads "did not move", never "could not have".
    chain_rehome: ChainRehome | None = None
    # #344 (#165's Phase 3) shadow eviction verdict for **this candidate**, evaluated where #333's
    # swap guard decides — the dispatch boundary at which the router either evicts a resident model
    # or declines to. `shadow_evict_model` is the resident a load of this candidate's model would
    # push out, `shadow_evict_cost_ms` what that model's conversation pays rebuilding its prefix,
    # `shadow_evict_saved_ms` the queueing the swap would remove on this machine, and
    # `shadow_evict_waiters` how many requests that queueing belongs to. Reset per candidate below:
    # a verdict is a fact about one machine, and a skipped candidate must not lend its answer to the
    # next server's row (#66). All five stay NULL when no question was asked — switch off, not a
    # single-model host, the wanted model already resident, nothing else resident, or a machine this
    # router has never queued on — which reads "not evaluated", never "nothing worth evicting".
    shadow_evict_verdict: str | None = None
    shadow_evict_model: str | None = None
    shadow_evict_cost_ms: int | None = None
    shadow_evict_saved_ms: int | None = None
    shadow_evict_waiters: int | None = None
    # #381 Phase 1's rotation-lease shadow for **this candidate**, evaluated at the same instant as the
    # five above — where #333's guard decides whether this machine may change hands — and asking the
    # per-machine question instead of the pairwise one: which of the models this machine's traffic moves
    # between is its current holder (`shadow_lease_owner`) and the rule keeps or releases it there, how
    # long the caller wanting the other waits for that
    # answer (`shadow_lease_hold_ms`), the waiting that answer spends (`shadow_lease_wait_ms` and
    # `shadow_lease_waiters`), and how long the machine has been on its current owner
    # (`shadow_lease_age_ms`, and on a `rotation` row the interval between the swap that let the wanted
    # model go and the one being asked for now). `shadow_lease_verdict` is `routing/lease`'s vocabulary.
    # Reset per candidate below for the same reason #344's is: a lease is a fact about one machine, and a
    # skipped candidate must not lend its answer to the next server's row (#66). All six stay NULL when
    # no question was asked — switch off, not a single-model host, the wanted model already resident, or
    # nothing else resident — which reads "not evaluated", never "the rule would have let it go".
    shadow_lease_verdict: str | None = None
    shadow_lease_owner: str | None = None
    shadow_lease_hold_ms: int | None = None
    shadow_lease_wait_ms: int | None = None
    shadow_lease_waiters: int | None = None
    shadow_lease_age_ms: int | None = None
    # #315's shared-backlog shadow for **this attempt**, carried out of the scheduler on the slot the
    # wait ended (or on the refusal that ended it). It is the dispatcher's verdict about the queue, not
    # about a cache or a machine, so it arrives from `routing/scheduler` rather than being computed
    # here — and it is reset per candidate below for the same reason #344's verdict is: a verdict
    # describes one machine's freed slot, and a skipped candidate must not lend its answer to the next
    # server's row (#66). None when no question was asked — switch off, the request took a slot without
    # queueing, nothing was waiting anywhere in the fleet at that instant, or the waiter recorded no
    # allowed-server rule — which reads "not evaluated", never "the two queues agree".
    backlog_shadow: BacklogShadow | None = None
    # #341: why nothing could serve this request, collected while eligibility was choosing its
    # candidates. None until the walk has resolved candidates (a refusal raised before that has
    # nothing to report); rendered only onto a refusal row, because a request that reached an engine
    # was served by a server that was not excluded.
    trace: AdmissionTrace | None = None


# --------------------------------------------------------------------------- headers
def _forward_headers(request: Request) -> dict[str, str]:
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _DROP_REQUEST_HEADERS
    }
    headers["accept-encoding"] = "identity"
    return headers


def _response_headers(resp: httpx.Response) -> dict[str, str]:
    """The engine's answer-shaped headers only, in the router's voice (#267).

    Deliberately an allow-list — see `_FORWARD_RESPONSE_HEADERS`. Repeated headers collapse to the
    last value here, which is what httpx's `headers.items()` yields; none of the forwarded names is
    legitimately repeated.
    """
    return {k: v for k, v in resp.headers.items() if k.lower() in _FORWARD_RESPONSE_HEADERS}


def _passthrough_json(resp: httpx.Response, resolved_model: str | None) -> Response:
    content_type = resp.headers.get("content-type", "application/json")
    status = resp.status_code
    if status < 400 and "application/json" in content_type:
        try:
            data = resp.json()
            if isinstance(data, dict) and resolved_model is not None:
                data["model"] = resolved_model
            content = json.dumps(data).encode("utf-8")
        except (ValueError, json.JSONDecodeError):
            content = resp.content
    else:
        content = resp.content  # non-JSON (audio, images) and errors forwarded unchanged (§7)
    return Response(content=content, status_code=status, headers=_response_headers(resp), media_type=content_type)


# --------------------------------------------------------------------------- completion
def _pin_state(ctx: _Ctx, ch: Choice) -> str:
    """How this dispatch related to the (key, model) connection pin (§6.4).

    ``hit`` served by the already-pinned server, ``renewed`` had a pin but served
    elsewhere (expired / offline / saturated / failover), ``created`` no prior pin,
    ``sticky`` routed by previous_response_id rather than the pin table.

    The value describes this **dispatch**, not what the completion path did to the pin: since #643 a
    ``renewed`` row can be a request whose pin was deliberately left on the machine it did not use,
    because that pair's flip window was still running. Counting pin movement is `writes_held` on
    `GET /admin/api/v1/pins`, not this column.
    """
    if ctx.sticky:
        return "sticky"
    if ctx.pinned_id is None:
        return "created"
    return "hit" if ctx.pinned_id == ch.server.id else "renewed"


def _logged_auth_source(principal: KeyPrincipal) -> str:
    """Which credential the request arrived with (#208), on every row this path writes.

    Stated positively rather than left to `key_id IS NULL`: a keyless request is *known* to have had
    no credential, while rows an older router wrote leave the column NULL and mean "not recorded".
    Without the distinction a keyless request looks like an unattributed one, and a server owner
    cannot tell "who ran this on my machine" apart from "nobody had a key".
    """
    return AUTH_SOURCE_ANONYMOUS if principal.is_anonymous else AUTH_SOURCE_KEY


def _logged_request_priority(
    principal: KeyPrincipal, request_priority: KeyPriority | None
) -> KeyPriority | None:
    """What the ledger records for a request's own priority (#208): none at all when it has no key.

    A keyless request's `x-priority` header is ignored, and the neutral weight it routes on exists
    only to keep candidate scoring even-handed. Writing that as `medium` would put a priority in
    the row that no client asked for and no key carried — the same mistake #66 refuses for tokens.
    """
    return None if principal.is_anonymous else request_priority


def _router_gate_instrument_applies(server: Server) -> bool:
    """#1102: the derived load instrument runs only on gate-less, non-relay machines.

    A nested-router server (`engine_type == llm_router`, allowed by #139) forwards to another
    router; it loads no weights, so its model changes are not swaps and it must leave both
    columns NULL (#66). The warm-gated case is owned by `warm_gate_ms` (#211).
    """
    return not server.single_model_mode and server.engine_type != EngineType.llm_router.value


def _log_row(ctx: _Ctx, ch: Choice, resolved: str | None, *, status: int, error_class: str | None,
             latency_ms: int, ttft_ms: int | None, streamed: bool,
             prompt_tokens: int | None = None, completion_tokens: int | None = None,
             cached_tokens: int | None = None,
             gap_reason: str | None = None) -> None:
    # #1102: on a gate-less machine, a successful turn either seeds this (server, model) pair's clean
    # TTFT median or, when it followed a flip, carries its excess over that median as an estimated
    # load window. The flag was captured at dispatch (`ctx.router_flip`); only TTFT-bearing served
    # rows compute or seed a figure, and the computed estimate is never stored in a metric or a
    # decision — it is ledger provenance only. A gated machine keeps both columns NULL (#211, #66).
    router_flip: bool | None = ctx.router_flip
    router_gate_estimate: int | None = None
    if (
        router_flip is not None
        and resolved is not None
        and ttft_ms is not None
        and error_class is None
        and status < 400
    ):
        if router_flip:
            router_gate_estimate = last_used_registry.gate_estimate_ms(
                ch.server.id, resolved, ttft_ms
            )
        else:
            last_used_registry.record_ttft_baseline(ch.server.id, resolved, ttft_ms)

    enqueue_log({
        # #155: `ts` stamps here, at completion — the row means "request finished at ts",
        # not "row inserted at the next bulk flush" (up to ~2 s later). Same semantics as
        # the refusal rows below; the column default is only a backstop for un-stamped rows.
        "ts": utcnow(),
        "key_id": ctx.principal.key_id, "user_id": ctx.principal.user_id, "server_id": ch.server.id,
        "auth_source": _logged_auth_source(ctx.principal),  # #208: keyless traffic is named, not blank
        "model_requested": ctx.requested, "model_resolved": resolved, "virtual_profile": ctx.virtual_profile,
        "status": status, "error_class": error_class, "latency_ms": latency_ms, "ttft_ms": ttft_ms,
        # #234 Part 2: on a gap row, why the router asked this server at all. NULL on every other row,
        # and NULL on a gap row written by an older router — absent is a third answer, not `never_tried`
        # (#66).
        "gap_reason": gap_reason,
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "key_priority": ctx.principal.priority,
        "request_priority": _logged_request_priority(ctx.principal, ctx.request_priority),
        "streamed": streamed,
        # Routing analytics (§11): client address, queue wait, pin outcome, model warmth.
        "client_ip": ctx.principal.client_ip, "queue_wait_ms": ctx.queue_wait_ms,
        # #513: whose place this wait took, and whose place took this wait. Read from the slot that ended
        # it, so the row that says `queue_wait_ms = 1800` can also say whether those 1.8 s included being
        # pushed back twice by upper-tier traffic. NULL on every request that never reached the depth
        # bound, which is the common case and not a zero (#66).
        **_displacement_fields(ctx.queue_displacement),
        # #609: #314's hop, named. The machines this request's walk was refused at with `queue_full` and
        # then walked past. Before this column the request a hop *saved* wrote a row identical to one that
        # never tried the full machine, because `queue_full_skipped` was read only on the terminal path and
        # a served row carries no #341 note to hold the fact. NULL when nothing was hopped past (#66).
        "queue_full_skipped_ids": _hop_ids_of(ctx.trace),
        # #446 (SPEC-H1): what bounded a residency hold, and how many others were standing for the same
        # pair when it was decided. These two are what make a long hold a reading instead of an alarm —
        # `residency_wait_ms` alone cannot tell "the owner's slice was still running" from "nothing
        # measured this wait" from "a queue was starved by a warm prefix".
        "residency_wait_bound": ctx.residency_wait_bound,
        "residency_pair_waiters": ctx.residency_pair_waiters,
        # #211: the load window the gate spent on this attempt, so `queue_wait_ms + warm_gate_ms +
        # latency_ms` accounts for the client's wall time. This is the residual B13 could only reach by
        # joining an external client-side driver: on a JIT single-model host it is seconds, and the
        # ledger had no column for it. NULL when no gate ran, 0 when the engine was already resident.
        "warm_gate_ms": ctx.warm_gate_ms,
        "router_flip": router_flip,
        "router_gate_estimate_ms": router_gate_estimate,
        "pin_state": _pin_state(ctx, ch),
        # #227: a status is recorded only when it came from a stored row. Two candidates carry a
        # synthesized `ServerModel` — the capability placeholder for a model-less endpoint (§7)
        # and the chain fallback for a row that has gone (#150) — whose `ready` exists only to
        # give the scoring a warm tier. Writing that as an observation would put a verdict in the
        # ledger that no engine and no probe ever gave, which is the mistake this ticket is about.
        "model_status": ch.sm.status.value if ch.sm is not None and ch.sm.id is not None else None,
        # #165 Phase 1 instrument: the conversation this request continues, its turn number,
        # the matched known-prefix depth, and the chain's canonicalized size — the raw material
        # for thrash analysis and the residency-eligibility signal. NULL when the instrument is
        # off or the body is not a chat request (#66: never a fabricated 0). Since #514 they are the
        # *resolved* identity: the messages decide, unless a named parent fills a gap they left,
        # and `conv_parent_verdict` below says which of those this row is.
        "conversation_id": ctx.conversation_id, "conv_turn_no": ctx.conv_turn_no,
        "conv_prefix_blocks": ctx.conv_prefix_blocks, "conv_chain_chars": ctx.conv_chain_chars,
        # #514: how much of the identity above the caller's `previous_response_id` decided. NULL when
        # no parent was named — "not asked", not "the parent agreed" (#66).
        "conv_parent_verdict": ctx.conv_parent_verdict,
        # #165 Phase 2b: the residency counterfactual evaluated at this dispatch — what a
        # protection window would have held and saved. NULL unless the shadow is on, so an
        # untouched deployment reads "not evaluated" rather than "no protection needed" (#66).
        # #532's Q2 ruling adds the machine those figures were computed from, so a counterfactual
        # priced against a box this request did not serve cannot be read as one about the box that
        # answered it. Masked like the residency machine ids below, for the same reason (#206).
        "shadow_conv_eligible": ctx.shadow_conv_eligible, "shadow_hold_ms": ctx.shadow_hold_ms,
        "shadow_saved_ms": ctx.shadow_saved_ms, "shadow_interrupt_id": ctx.shadow_interrupt_id,
        "shadow_residency_server_id": ctx.shadow_residency_server_id,
        "residency_wait_ms": ctx.residency_wait_ms,
        # #532's Q1 ruling: the second ask's wait, beside the second ask's machine id. A report that
        # wants what this caller really waited adds the two columns.
        "residency_reask_wait_ms": ctx.residency_reask_wait_ms,
        "residency_saved_ms": ctx.residency_saved_ms,
        "residency_declined_by": ctx.residency_declined_by,
        # #532: which machine each of this row's residency answers was about. `residency_asked_server_id`
        # is the box the candidate walk queued against, `residency_reask_server_id` the box the fleet award
        # handed the slot from after it moved this request (#531), non-NULL only when that second question
        # was actually asked. Read against `server_id`: the first id equal to it means the hold defended the
        # machine that served, different means the caller paid for a box it never used. Bare ids, no foreign
        # key, masked like the pin's and the chain's (#206). NULL where that question was never asked (#66).
        "residency_asked_server_id": ctx.residency_asked_server_id,
        "residency_reask_server_id": ctx.residency_reask_server_id,
        # #569: whose warm claim this row's residency answer was about, as two relations and never an
        # account id. #570 ruled that no request is reordered and no owner exempted because of who they
        # are, and these columns change no ranking — they exist because the population that ruling's 20 s
        # cap applies to was countable only by derivation, and because the two ownership-reading bounds
        # (#632's cap, #714's longer owner grace) have to be visible on the row they fired for:
        # the conversation id is a hash that folds in the key that made it, and `caller_is_owner`
        # (#471) relates the row to the *serving* machine's owner, so a hold paid against one box and
        # served from another answered nothing. Relations rather than an id for the same reason #471
        # ships one: #206 keeps `owner_id` from every viewer who is not the owner, and an account
        # column here would make a residency read a disclosure. NULL where the holder's account was
        # not known — a resident older than this build, or a keyless request (#66), not "a stranger".
        "residency_holder_same_account": ctx.residency_holder_same_account,
        "residency_holder_owns_asked": ctx.residency_holder_owns_asked,
        # #765: the caller's side of the same three-relation read. `holder_owns_asked is False` alone is
        # a superset of the population #632's cap was ruled for — a stranger waiting behind another
        # stranger on somebody else's box reads identically — so without this column nothing could tell
        # whether the cap had ever been in play, only whether it had fired. Same relation-not-id ruling.
        "residency_caller_owns_asked": ctx.residency_caller_owns_asked,
        # #352: the displacement counterfactual for this dispatch — why holding the pin was or was
        # not worth its cache, which machine the pin named, and what a rebuild there would cost. The
        # wait a flip would have removed is this row's own `queue_wait_ms`, so the two halves of the
        # trade sit on one row and can be read against each other. NULL unless the shadow asked
        # (#66), and no verdict here moved, delayed, or reordered anything.
        # #673 adds the count the verdict was weighed against, which is what lets `no_alt` be read
        # instead of assumed: with 0 beside it the row says "late, not outranked, nowhere to move",
        # with 3 it says the case #352's rule exists for. Before this column 97 % of the shadow's
        # verdicts were that 0 with no way to tell, because the verdict is returned before the count
        # is consulted (#672).
        "flip_verdict": ctx.flip_verdict, "flip_pinned_server_id": ctx.flip_pinned_server_id,
        "flip_cost_ms": ctx.flip_cost_ms, "flip_outranking": ctx.flip_outranking,
        # #475: the trade #314's order just made — which machine this dispatch passed over while it still
        # had the model resident, how long that machine was projected to free up, and what the machine it
        # chose instead is expected to pay rebuilding this client's prompt. This row's own `server_id` is
        # the chosen machine, so both sides of the choice sit together and read against each other exactly
        # as #352's flip pair does. NULL unless a trade was observed (#66), and no verdict here moved,
        # delayed, or reordered anything.
        "warm_wait_verdict": ctx.warm_wait_verdict,
        "warm_wait_spared_server_id": ctx.warm_wait_spared_server_id,
        "warm_wait_ms": ctx.warm_wait_ms, "warm_wait_cost_ms": ctx.warm_wait_cost_ms,
        "warm_wait_drain_measured": ctx.warm_wait_drain_measured,
        # #344: the eviction counterfactual for this candidate — what was resident here, what pushing
        # it out costs the conversation that comes back, and what queueing that load removes. On a row
        # that reached an engine it says what this dispatch spent; on a refusal it says what the router
        # chose not to spend. NULL unless the shadow asked this candidate (#66).
        "shadow_evict_verdict": ctx.shadow_evict_verdict, "shadow_evict_model": ctx.shadow_evict_model,
        "shadow_evict_cost_ms": ctx.shadow_evict_cost_ms, "shadow_evict_saved_ms": ctx.shadow_evict_saved_ms,
        "shadow_evict_waiters": ctx.shadow_evict_waiters,
        # #381: the lease counterfactual for this candidate's machine — who the grace half of the rule
        # says the machine is kept on or released from, whom that delays and for how long, and how long
        # it has been rotating. On a
        # served row it says what this dispatch cost the machine's other traffic; on the row of a request
        # the quiet period queued, it says the wait was the rule acting. NULL unless the shadow asked
        # this candidate (#66), and no verdict here held, delayed, or dispatched anything.
        "shadow_lease_verdict": ctx.shadow_lease_verdict, "shadow_lease_owner": ctx.shadow_lease_owner,
        "shadow_lease_hold_ms": ctx.shadow_lease_hold_ms, "shadow_lease_wait_ms": ctx.shadow_lease_wait_ms,
        "shadow_lease_waiters": ctx.shadow_lease_waiters, "shadow_lease_age_ms": ctx.shadow_lease_age_ms,
        # #315: what one fleet-wide queue would have handed this machine's slot, recorded beside the
        # wait this row actually paid. On a served row it says who was preferred over this request and
        # how long that one had waited; on `idle_fill` the row is the waiter that was preferred and
        # dispatched elsewhere. NULL unless the shadow asked this dispatch (#66), and no verdict here
        # moved, delayed, or reordered anything.
        **_backlog_fields(ctx.backlog_shadow),
        # #355: what this chained turn's body carried and whether anywhere else could have started
        # it. On a served sticky row the alternate pair is usually NULL — the holder took the turn,
        # so nothing was withheld and the question was not asked; a non-NULL pair on a served row
        # says the holder was busy and the turn went anyway, which is the shape #355's ruling would
        # act on. NULL on every non-chained row, which is not an answer about chains (#66).
        #
        # The two re-home columns are the same instrument after the ruling was acted on (#355): the
        # row of a turn that continued cold elsewhere names the machine it left and why that machine
        # could not serve, and `chain_replay_cost_ms` on the same row is the price the move paid.
        **_chain_fields(ctx.chain_shadow, ctx.chain_rehome),
    })
    # The turn just ended on this (server, model) pair: tell the shadow planner, so its horizon
    # runs from a real completion and its turn-cost EMA comes from real served turns. Off is a
    # no-op, and a planner fault must never affect the response (§8 Phase-2 contract).
    try:
        # #569: the account rides here too, for the one case `note_dispatch` cannot cover — a pair
        # whose resident this call has to create. Recording nobody there would leave the pair's holder
        # permanently unknown on a pair that has just proven it is warm.
        residency_planner.note_completion(
            ch.server.id, resolved, ctx.conv_fingerprint_id, ok=status < 400, latency_ms=latency_ms,
            account_id=ctx.principal.user_id,
        )
    except Exception:  # shadow telemetry is never allowed to break a request
        pass


# #341: a refusal the queue produced names the machine it waited on and the reason it stopped. Codes
# the queue does not answer with ride through as themselves — an unknown reason sorts last in the note
# rather than costing a refusal its explanation.
_TERMINAL_REFUSAL_REASONS = {
    "queue_timeout": QUEUE_TIMEOUT,      # 504: the wait ran out (docs/routing.md §6)
    # #616: the same shape of answer from the other clock — not that machine's line, but this caller's
    # own ceiling over its whole life. Terminal because there is no time left to try elsewhere with.
    "request_timeout": REQUEST_TIMEOUT,
    "server_offline": SERVER_OFFLINE,    # the machine died, or was switched off (#406), mid-wait
    "client_cancelled": CANCELLED,       # #169/#322: nobody is left to answer, and nobody caused it
}


def _admission_note_of(trace: AdmissionTrace | None) -> str | None:
    """Render a request's admission trace for its refusal row (#341).

    ``None`` when there is no trace or nothing was excluded — the column's "nothing was ruled out",
    which is a different fact from an empty string (#66's absent-is-not-a-value rule).
    """
    return trace.render() if trace is not None else None


def _hop_ids_of(trace: AdmissionTrace | None) -> str | None:
    """#314's hop, on the row the hop produced (#609): the ids of the machines walked past.

    Read from the same trace #341 renders, filtered to `queue_full`, so the ledger's two records of one
    exclusion cannot disagree about which machines they name. It is written on the rows a dispatch
    produced — the served row the hop saved, and any engine-attempt row after it — and not on the
    out-of-queue refusals, where the note already carries the same ids beside their reason: writing them
    twice would let one admission be counted twice.
    """
    return trace.ids_for(QUEUE_FULL) if trace is not None else None


def _displacement_fields(displacement: QueueDisplacement | None) -> dict[str, object]:
    """#513's ledger fields for one wait, defined once.

    Both recorders need them — the served row whose wait ended in a slot, and the terminal queue refusal
    that ended a wait without one — and a request can be pushed back *and* take a place on the way in, so
    the three columns travel together rather than being spelled out twice. None in, three NULLs out: the
    request never reached the depth bound, so neither question was asked of it, which must stay
    distinguishable from "asked and nothing happened" (#66).
    """
    if displacement is None:
        return {"queue_displacements": None, "queue_times_displaced": None,
                "queue_pushed_by_rank": None}
    return {"queue_displacements": displacement.displacements,
            "queue_times_displaced": displacement.times_displaced,
            "queue_pushed_by_rank": displacement.pushed_by_rank}


def _chain_fields(shadow: ChainShadow | None,
                  rehome: ChainRehome | None = None) -> dict[str, object]:
    """SPEC-C1's ledger fields for one chained turn (#355 comment 13434), in one place.

    Both recorders need the four shadow fields — the row a served sticky dispatch wrote, and the
    `sticky_target_unavailable` refusal that ended a chained turn before it reached an engine, which
    is the row #355 is most read for. Since #633 a third writer adds them: a served turn whose identity
    came from its own prefix hash, through `_shadow_chain_for_conversation`. Defining the column names
    once keeps the three from drifting.

    No shadow is all four NULL when the switch was on: `chain_reconstructable` is answered from any body
    either `chain_shadow` classifier could read, and the alternate pair goes NULL only when the
    machine holding the chain could take the turn itself, so nothing was being withheld (#66).

    The two re-home fields are the acting half: whichever recorder passes one, that chained turn had
    already been let go of the machine holding its prefix. A refusal row passes it only when the fleet
    then had nowhere to put the turn — the pair is what keeps "the holder was gone and another box
    answered" apart from "the holder was gone and nothing else could take it", and both are answers
    #355's priced half has to be judged on.
    """
    fields: dict[str, object] = {
        "chain_reconstructable": None, "chain_replay_cost_ms": None,
        "chain_alt_startable": None, "chain_alt_count": None,
        "chain_rehome_server_id": None, "chain_rehome_reason": None,
    }
    if shadow is not None:
        fields["chain_reconstructable"] = shadow.reconstructable
        fields["chain_replay_cost_ms"] = shadow.replay_cost_ms
        fields["chain_alt_startable"] = shadow.alt_startable
        fields["chain_alt_count"] = shadow.alt_count
    if rehome is not None:
        fields["chain_rehome_server_id"] = rehome.server_id
        fields["chain_rehome_reason"] = rehome.reason
    return fields


def _backlog_fields(shadow: BacklogShadow | None) -> dict[str, object]:
    """#315's six ledger fields for one shared-backlog verdict, in one place.

    Both recorders need them — the served row a dispatch wrote and the refusal row a wait ran out on —
    and the column names are defined here once so the two cannot drift apart. No verdict is all six
    NULL: an unasked question is not a verdict that the two queues agree (#66).

    The sixth is #397's `backlog_alt_startable`: not whether this machine's rules permitted the
    alternative, which is what the other five describe, but whether it could have begun that model.
    """
    if shadow is None:
        return {"backlog_verdict": None, "backlog_alt_rank": None, "backlog_alt_wait_ms": None,
                "backlog_alt_model": None, "backlog_alt_count": None,
                "backlog_alt_startable": None}
    return {"backlog_verdict": shadow.verdict, "backlog_alt_rank": shadow.alt_rank,
            "backlog_alt_wait_ms": shadow.alt_wait_ms, "backlog_alt_model": shadow.alt_model,
            "backlog_alt_count": shadow.alt_count, "backlog_alt_startable": shadow.alt_startable}


def _record_refusal(
    principal: KeyPrincipal, requested: str, virtual_profile: str | None,
    *, status: int, error_class: str, model_resolved: str | None = None,
    request_priority: KeyPriority | None = None, queue_wait_ms: int | None = None,
    identity: IdentityResolution | None = None, streamed: bool, admission_note: str | None = None,
    flip_verdict: str | None = None, flip_pinned_server_id: int | None = None,
    flip_cost_ms: int | None = None, flip_outranking: int | None = None,
    shadow_evict_verdict: str | None = None, shadow_evict_model: str | None = None,
    shadow_evict_cost_ms: int | None = None, shadow_evict_saved_ms: int | None = None,
    shadow_evict_waiters: int | None = None,
    shadow_lease_verdict: str | None = None, shadow_lease_owner: str | None = None,
    shadow_lease_hold_ms: int | None = None, shadow_lease_wait_ms: int | None = None,
    shadow_lease_waiters: int | None = None, shadow_lease_age_ms: int | None = None,
    backlog_shadow: BacklogShadow | None = None, chain_shadow: ChainShadow | None = None,
    chain_rehome: ChainRehome | None = None,
    displacement: QueueDisplacement | None = None,
    queue_bound: str | None = None,
) -> None:
    """One RequestLog row for an out-of-queue refusal (#133).

    The router answered 5xx — or 499 `client_cancelled` (#169) — before any engine attempt:
    `model_unavailable`, `model_warming`, `model_load_failed` (#312: a machine inside the window
    where its load attempt failed), `model_swap_cooldown` (#333: a machine is being kept on the model
    it holds rather than swapping for this request), `server_offline`, `queue_full`, `queue_timeout`,
    `client_cancelled`, and the sticky-chain `sticky_target_unavailable`. The row carries
    the refusal, not an attempt: `server_id`
    stays NULL because a refusal is the router's admission decision, not any server's
    failure (per-server views exclude these rows on purpose — the fleet views and the
    `server_id IS NULL` query own them); no engine latency, no pin or warmth semantics.
    `ts` is stamped here, at the refusal itself, so outage windows are honest even between
    log flushes. Attribution follows the request: key, user, IP, priority, and the model or
    profile name the client asked for — which is what makes capacity loss queryable after
    the fact instead of only through live queue snapshots. `streamed` (#215) is the request's
    own transport, not a constant: a 503 on the SSE path and a JSON refusal are different
    faults (#126 scores transports separately), and a realtime turn is a streamed turn.

    `admission_note` (#341) is the refusal's other half: which hosts were ruled out on the way here
    and under which rule, as the `server_id:reason` pairs `proxy/admission` renders. It belongs to the
    refusal, not to a server — `server_id` stays NULL, and the note is what makes that silence
    readable. Callers pass `None` when nothing was excluded; an empty string would claim that
    something was ruled out and say nothing about it (#66).

    The three `flip_*` fields (#352) ride a refusal that **ended a wait**: the displacement shadow's
    verdict about the machine this request held its pin on, and what leaving it would have cost. Only
    the terminal queue refusals pass them — `queue_timeout`, `server_offline`, #169's
    `client_cancelled` — because they are the refusals that paid queue time, and that wait is exactly
    what flipping this client to a startable peer would have removed. A refusal that never waited
    (nothing advertised the model, every queue full, the model warming) passes None: there was no
    dispatch boundary at which anything was weighed, so a verdict would be an invented one (#66).
    `server_id` stays NULL for the same reason it always does — the wait is the queue's decision, not
    that server's fault — and `flip_pinned_server_id` is what keeps the starved machine countable
    anyway.

    The five `shadow_evict_*` fields (#344, #165's Phase 3) answer a different question, so they ride
    a narrower set of refusals than the flip fields do: only `model_swap_cooldown` and the refusals
    that **ended a wait**. `model_swap_cooldown` is the refusal the eviction shadow exists to explain
    — the router left a machine on the model it holds, and the verdict says whether that model was
    genuinely unused and what a swap would have cost against the queueing it would have removed. The
    queue refusals carry it for the same reason #352's fields do: the wait is what evicting would have
    shortened, and on those rows the verdict is the same candidate's, taken from the walk context. A
    refusal that was never about a swap passes None even when a candidate produced a verdict earlier
    in the walk — `model_load_failed` rules a machine out before the shadow is asked, `model_warming`
    means a load is already running, and `queue_full` is a slot problem an eviction cannot fix, so a
    verdict on those rows would describe an act the refusal is not about (#66).

    `backlog_shadow` (#315) is the shared-backlog verdict the **waiter itself** carried. It arrives on
    the error that ended the wait rather than from the walk's context, because the verdict is about this
    request's place in a queue and not about any machine's cache: `idle_fill` means the waiter was
    entitled to a slot that freed on another machine while it stayed queued here, and that is the fact
    worth reading on a `queue_timeout` row — the wait ran out on a machine while a machine this request
    was allowed to use had room for it, which is exactly the rule §4.5 writes down today and #315's body
    records as reversed. Only the refusals that waited can carry it, and a refusal that never queued
    passes None: nothing was held up, so nothing was weighed (#66).

    `displacement` (#513, SPEC-F4) arrives on the same channel and obeys the same rule, because it is the
    same kind of fact: what the queue did to this waiter's place, and what this waiter's priority cost
    somebody else's. Only the refusals that **waited** can carry it — `queue_timeout`, `server_offline`,
    #169's `client_cancelled` — and a refusal answered at the door carries none, because a caller refused
    without joining the line neither took a place nor had one taken from it. The row that ends a wait is
    the one a livelock is read from: `queue_times_displaced` rising on refused rows is the pattern the
    ruling asked to be visible rather than inferred.

    `queue_bound` (#642) says **which depth bound refused this caller** — `fleet` for
    `queue_global_depth`, `per_key` for #342's `queue_per_key_depth` — and it exists because both bounds
    answer with the one `queue_full` class #393 comment 13464 ruled them to. Without it a fleet refusing
    on one hammering credential and a fleet at its depth are the same row, and the operator reads the
    first as a capacity problem. It is written from the exception the scheduler raised, never inferred
    from the message wording, so the two refuse paths cannot drift from the column. Every refusal that is
    not a depth refusal passes None, including the three that ended a wait: a caller that queued was
    admitted past both bounds, so naming one would invent a rule that never spoke (#66).
    """
    enqueue_log({
        "ts": utcnow(),
        "key_id": principal.key_id, "user_id": principal.user_id, "server_id": None,
        "auth_source": _logged_auth_source(principal),  # #208: keyless traffic is named, not blank
        "model_requested": requested, "model_resolved": model_resolved,
        "virtual_profile": virtual_profile,
        "status": status, "error_class": error_class,
        # #341: which hosts admission ruled out, and under which rule. NULL when nothing was, which is
        # the difference between "no candidate was lost" and a storm whose every refusal lost the same
        # host — the aggregate #338 could not build from `error_class` alone.
        "admission_note": admission_note,
        "key_priority": principal.priority,
        "request_priority": _logged_request_priority(principal, request_priority),
        "streamed": streamed, "client_ip": principal.client_ip,
        "queue_wait_ms": queue_wait_ms,
        # #642: which depth bound spoke, on the row it produced. NULL on every other refusal — see the
        # argument in the docstring above, which is also why this is a column rather than a second class.
        "queue_bound": queue_bound,
        # #513: the same three facts the served row carries, because the refusal that ended a wait is the
        # row a livelock is read from — a caller pushed back repeatedly and finally timed out is exactly
        # the case the ruling asks to be visible, and it has no served row to carry them.
        **_displacement_fields(displacement),
        # #165 Phase 1: refusals carry the conversation identity too — a conversation that
        # *waited* (queue_full/queue_timeout/client_cancelled) is exactly what Phase 2's thrash
        # analysis must see alongside the served rows. (#133's null-server semantics unchanged.)
        # Since #514 this is the resolved identity, so a refusal says the same thing about which
        # conversation the caller meant as the row a served turn of the same chain would.
        "conversation_id": identity.conversation_id if identity else None,
        "conv_turn_no": identity.turn_no if identity else None,
        "conv_prefix_blocks": identity.prefix_blocks if identity else None,
        "conv_chain_chars": identity.chain_chars if identity else None,
        "conv_parent_verdict": identity.parent_verdict if identity else None,
        # #352: the displacement verdict for the wait this refusal ended, if one was weighed.
        # #673's count rides with it: this is the row where the answer matters most, because the wait
        # that ended in a refusal is the one an operator asks about, and 0 against a `no_alt` verdict
        # is what tells "outranked and stuck" from "late and stuck".
        "flip_verdict": flip_verdict, "flip_pinned_server_id": flip_pinned_server_id,
        "flip_cost_ms": flip_cost_ms, "flip_outranking": flip_outranking,
        # #344: the eviction counterfactual on the refusal a swap decision produced (#333's cooldown)
        # or ended a wait on. NULL on every other refusal, where nothing was weighed (#66).
        "shadow_evict_verdict": shadow_evict_verdict, "shadow_evict_model": shadow_evict_model,
        "shadow_evict_cost_ms": shadow_evict_cost_ms, "shadow_evict_saved_ms": shadow_evict_saved_ms,
        "shadow_evict_waiters": shadow_evict_waiters,
        # #381: the lease counterfactual on the refusal a swap decision produced. Where #344's verdict
        # says whether the eviction was worth it, this says which model the rule keeps the machine on,
        # how long the refused caller waits behind it, and whose waiting that buys — which on a
        # `model_swap_cooldown` row is the whole content of the refusal. NULL on every other refusal,
        # where the question was never in play (#66).
        "shadow_lease_verdict": shadow_lease_verdict, "shadow_lease_owner": shadow_lease_owner,
        "shadow_lease_hold_ms": shadow_lease_hold_ms, "shadow_lease_wait_ms": shadow_lease_wait_ms,
        "shadow_lease_waiters": shadow_lease_waiters, "shadow_lease_age_ms": shadow_lease_age_ms,
        # #315: what the shared backlog would have done with this waiter, riding the refusal that ended
        # its wait. NULL on every refusal that never queued, where nothing was held up (#66).
        **_backlog_fields(backlog_shadow),
        # #355: what this chained turn's body carried, what replaying it elsewhere would cost, and
        # how able the rest of this key's fleet was to start the chain's model — riding the refusal
        # that ended it, because "the machine holding my conversation cannot take my turn" is the row
        # the ruling is read for. The two re-home fields ride the same row when the turn had already
        # been let go of its holder and the fleet then had nowhere to put it: without them a reader
        # sees an ordinary `model_unavailable` where the truth is "the chain moved and still could not
        # be served", and the moving half of SPEC-C1 is measured from exactly that pair. NULL on every
        # request that never named a `previous_response_id`, which is not an answer about chains (#66).
        **_chain_fields(chain_shadow, chain_rehome),
    })


def _record_sticky_refusal(
    principal: KeyPrincipal, label: str, *, status: int, error_class: str, start: float,
    resolved_model: str | None = None, state: ResponseState | None = None,
    server: Server | None = None,
) -> None:
    """One RequestLog row for a refusal the Responses-API state door makes about a chain it holds (#670).

    `server` is the machine the chain named, when the door had resolved one. It goes on the row as
    `relay_server_id` and **not** as `server_id` (#752): the row stays the null-server refusal shape
    #133 asks for, while the machine gains a route-level fact it can report. Every caller here knows
    which machine it was talking about — that is what a chain is — so a refusal that names no machine
    at all is leaving an operator with a class count and no place to look.

    `GET`/`DELETE /v1/responses/{id}` and `POST …/cancel` (§6.8) had exactly one row-writing
    statement — the `enqueue_log` in `_relay`'s `finally`, which runs only once an engine has
    answered. Every refusal this door made on its own (the machine behind the chain went offline or
    belongs to a parked owner, its stored key cannot be read, the engine could not be reached)
    therefore wrote nothing: no analytics window, no refusal count, no by-model row. That is not a
    cosmetic gap, because this is the only door that can answer for a chain that already exists — a
    machine that dies mid-conversation failed every follow-up read and left no trace in the place an
    operator looks. #650 gave it a log line precisely *because* it had no row.

    Two of this door's refusals deliberately do **not** come here. `response_not_found` (404) and
    `request_too_large` (413) are answers about the caller's request, not the router failing at a
    chain, and this ledger's family rule is that those log nothing — `model_not_found` does not log
    either (#133, restated in `tests/test_refusal_log.py`). The 404 is also the one refusal a caller
    can produce without limit by asking for ids it does not have, and #338 measured what a storm of
    refusal rows costs the Analytics window. Whether either should be logged, here and on every door,
    is a question left open on #670 rather than answered by this helper.

    The row is the dispatch door's refusal shape, and follows the same three rulings:

    * **`server_id` stays NULL** (#133), which is what the ticket's sketch ("server_id where the
      target was resolved") would have broken. `analytics._failed`'s own reading of that rule is
      what makes this row do its job and do no harm: null-server rows enter every window aggregate —
      outage windows, refusal counts, the errors-by-class table — while per-server views exclude
      them, "a refusal was the router's admission decision, not the server's fault". So the class
      word the ticket worried about cannot charge a machine's error rate here whatever it is: this
      door asked a machine nothing in the routing sense, and no row of this helper says it did. What
      the machine *is* named by is #650's `relay_transport_failure` line, and — since the channel the
      ruling asked for exists — `relay_server_id`, which is #752's per-server column: a route-level
      fact that reports on the machine without entering the rate that measures its answers.
    * **`error_class` is the refusal's own `code`.** The dispatch door's three refusal sites all
      write `exc.code or "server_error"`, and #432's ruling for `upstream_timeout` states why in
      general: "the code is the same word the ledger writes in `error_class`, so the client, the
      request log and the Analytics errors-by-class table name one condition the same way". The one
      new word this adds to the ledger is `upstream_error`, which is what this door answers with;
      the dispatch door records the same underlying fact as an *attempt* row — `transport_error`, or
      since #613 `upstream_timeout` where the walk can prove the wait ran out before the engine's
      first byte — because it has a walk to attribute the attempt to, and this door has none.
    * **`status` is the caller's answer**, not 0. Status 0 is this ledger's word for "nothing came
      back" (§10); here the caller was answered, with a refusal.

    `model_requested` is the route template rather than the concrete path — the convention `_relay`
    already sets for its served rows, so 10,000 reads of 10,000 response ids are one row in the
    by-model table and not 10,000. `state` is the chain the refusal was about, and its conversation
    identity rides the row so the conversation that lost its machine appears in the ledger beside the
    turns it did get; a caller with no resolved chain gets NULL, which is "not recorded" and never a
    guessed identity (#66).
    """
    enqueue_log({
        "ts": utcnow(),  # stamped at the refusal, like every other refusal (#155, #133)
        "key_id": principal.key_id, "user_id": principal.user_id, "server_id": None,  # #133
        # The machine the chain named, on a column of its own: #752's ruling that a route-level failure
        # belongs on the machine's row without becoming a per-server attempt. NULL when no machine was
        # resolved, which is "this refusal was not about one" rather than a guess (#66).
        "relay_server_id": server.id if server is not None else None,
        "auth_source": _logged_auth_source(principal),  # #208: keyless traffic is named, not blank
        "model_requested": label, "model_resolved": resolved_model, "virtual_profile": None,
        "status": status, "error_class": error_class,
        "latency_ms": int((time.monotonic() - start) * 1000), "ttft_ms": None,
        "key_priority": principal.priority, "request_priority": None,
        "streamed": False,  # all three routes are JSON
        "client_ip": principal.client_ip, "queue_wait_ms": None,
        # "sticky" only where a chain really was resolved and its machine was the subject of the
        # refusal. A refusal that says "no such response" was never routed by the chain route at all,
        # and §6.4's pin_state values are outcomes of a route, not decorations.
        "pin_state": "sticky" if state is not None else None,
        "model_status": None,
        "conversation_id": state.conversation_id if state is not None else None,
        "conv_turn_no": state.conv_turn_no if state is not None else None,
    })


def _record_failure(ctx: _Ctx, ch: Choice, resolved: str | None, status: int, error_class: str,
                    start: float, *, count_error: bool = True,
                    gap_reason: str | None = None) -> None:
    """One failed engine attempt: the health verdict (unless ``count_error`` says otherwise) and the
    ledger row.

    ``gap_reason`` (#234 Part 2) belongs on a gap-shaped ``error_class`` only, and must be read from
    the gap table **before** the answer is `note`d — it describes why the router chose to ask, not
    what the asking produced.
    """
    latency_ms = int((time.monotonic() - start) * 1000)
    if count_error:
        metrics_registry.get(ch.server.id).update(latency_ms=latency_ms, ok=False)
    if (
        error_class == "upstream_5xx"
        and resolved is not None
        and ch.server.single_model_mode
        and latency_ms <= get_settings().warm_instant_failure_ms
    ):
        # Warmth feedback (#103 Tier 3): an upstream 5xx that arrives in a few
        # milliseconds is the swap-window signature — the engine refused because it was
        # loading, not because the request was wrong. Forget the verdict that this server
        # is warm for that model, so the next arrival re-checks (or probes) before real
        # traffic hits the engine again.
        warmth.demote(ch.server.id, resolved)
    _log_row(ctx, ch, resolved, status=status, error_class=error_class,
             latency_ms=latency_ms, ttft_ms=None, streamed=False, gap_reason=gap_reason)


def _route_answered(ctx: _Ctx, ch: Choice) -> None:
    """This engine answered ``ctx.engine_path`` with something other than "no such route" (#234 Part 2).

    A served 2xx, an outright 4xx rejection and a cold-model 503 all mean the route is mounted — the
    engine took the request and had an answer about it — so the gap entry for this pair is stale and
    goes, and the positive answer is recorded in its place. Without this, a host that gained the route
    would keep saying `forgotten_*` for a gap it no longer has. A 5xx or a transport failure is
    deliberately not here: neither says anything about whether the route exists.

    The helper logs when a remembered gap actually went (#924), which is what lets an operator see a
    machine come back; on the ordinary request, where nothing was remembered, it says nothing.
    """
    if ctx.engine_path is not None:
        note_route_answered(ch.server.id, ctx.engine_path)


def _record_rejection(ctx: _Ctx, ch: Choice, resolved: str | None, start: float,
                      resp: httpx.Response) -> None:
    """Upstream 4xx that is an answer rather than a fault (§7): the engine took the request
    and said no. Latency is sampled, but no success or failure verdict is recorded — a
    client's bad payload is not the server's error, and treating it as a success would let
    a server that rejects half its traffic look healthier than one that serves it.
    No pin either: pinning the key here would send every follow-up to the server that just
    refused it.
    """
    latency_ms = int((time.monotonic() - start) * 1000)
    metrics_registry.get(ch.server.id).update(latency_ms=latency_ms, ttfb_ms=latency_ms, count=False)
    _route_answered(ctx, ch)  # it refused the request, but it has the route (#234 Part 2)
    _log_row(ctx, ch, resolved, status=resp.status_code, error_class="upstream_4xx",
             latency_ms=latency_ms, ttft_ms=None, streamed=False)


async def _note_logprobs_complaint(ch: Choice, path: str, body: bytes | None) -> None:
    """Record a decision door's logprobs complaint on that machine's route-matrix card (#913, ruled A).

    Ruled by the maintainer in chat on 2026-12-22 (comment 28358): relay the engine's sentence **and**
    record it as a note — "may explain a failure to an operator; may never exclude a host from routing,
    and no capability is inferred from error text (#317's tier rule stands)". The relay was already true
    of §7; this is the half that was missing, and it is deliberately narrow:

    * decision doors only. A `/v1/chat/completions` logprobs complaint is somebody's sampling parameter,
      not a fact about a surface, and there are ten thousand of them an hour;
    * a complaint about **logprobs** specifically, matched on the engine's own word. Whether the door is
      mounted is a route verdict the battery answers, and whether the *model* has a decision head is the
      declared #64 flag. Neither is read from an error string here, and neither can be, because this
      writes `unmeasured` from `native-read` and nothing trusts that source (#330);
    * never a refusal of anything. The row this can create has no verdict for routing to act on, and a
      second complaint from the same door rewrites the same sentence rather than growing anything.

    A fault here is swallowed. The caller has already been answered with the engine's own words; a note
    that fails to land is a card with one line missing, not a request that fails.
    """
    if path not in DECISION_DOOR_PATHS or not logprobs_complaint(body):
        return
    route = ROUTE_BY_PATH[path].name
    quoted = " ".join((body or b"").decode("utf-8", "replace").split())[:200]
    try:
        written = await record_route_note(
            ch.server.id, route, f"the engine refused a caller's request over its logprobs mode: {quoted}"
        )
    except Exception as exc:  # a note is never allowed to break a served request
        log.warning("route_note_failed", server_id=ch.server.id, server=ch.server.name,
                    route=route, error=type(exc).__name__)
        return
    if written:
        log.info("route_note_recorded", server_id=ch.server.id, server=ch.server.name, route=route,
                 note=quoted)


async def _buffered_answer(resp: httpx.Response, handle: ClientHandle, ctx: _Ctx,
                           ch: Choice, resolved: str | None, start: float,
                           slot: Slot) -> bytes:
    """Read an answer the router has to hold, under the response cap (#266).

    Every caller of this needs the body in memory — to relay an upstream rejection or a cold-model
    503 verbatim, to keep a 5xx body in case the whole walk fails, or to serve a non-streaming
    request — and before this helper existed each of those pulled the engine's whole answer into RAM
    with `resp.aread()` and no ceiling. #106's pass measured 48 MB of an engine's choosing costing
    the router +50 MB RSS. The ceiling is `max_response_body_bytes`; `proxy.body_limit` explains the
    two ways it is detected.

    A refusal is terminal for this request rather than a failover trigger. The answer has already
    been generated — walking on costs a second full generation on another server for an outcome
    nobody can predict — and there is no body to hand to `last_failure`, so the honest answer is the
    router's own 502. It is attributed to the server that produced it: an upstream whose answers
    cannot be held is failing, and the Requests page should say which one and why.

    On refusal the upstream is closed before anything is recorded, capacity first (#264), and the
    exception is re-raised for the door's error handler. Closing the response also aborts a tunnel
    server's in-flight engine request, so an answer nobody is reading stops being produced. On
    success the caller closes both, exactly as it did with `aread()`.
    """
    limit = get_settings().max_response_body_bytes
    try:
        return await read_answer(resp, limit)
    except OpenAIAPIError:
        await resp.aclose()
        await handle.release()
        slot.release()
        _record_failure(ctx, ch, resolved, 502, ANSWER_TOO_LARGE, start)
        raise


def _reassemble_refusal() -> OpenAIAPIError:
    """The caller's answer when the router's own stream→body translation failed (#434).

    502 because the request was fine and the fault is above the caller; `upstream_error` because it is
    the exchange with the engine that came apart, and `code=stream_not_reassemblable` so the client's own
    branch, the Requests page filter and the ledger row say one thing in one word (#271's vocabulary).

    The message names what the caller can act on — ask for a stream yourself, or have this server's owner
    take the lever off — and quotes nothing from the engine. The reason the reassembler raised (`no
    finish_reason on choice 0`, a data line that is not JSON) is an operator fact, so it goes to the log
    line beside this refusal: #206 keeps a shared machine's internals off a caller's error, and an engine's
    half-written payload is exactly such an internal.

    The row is attributed to the machine that sent the stream and it is charged to that machine's error
    rate, the same call #266 makes for an answer it cannot hold: an engine whose stream cannot be turned
    into a body is not serving this caller, whatever the router's translation is doing. It is not
    `upstream_5xx`, because a caller who retries as a streamed request may well be answered by the same
    machine.
    """
    return OpenAIAPIError(
        502,
        "The router asked this engine to stream the answer and its stream did not add up to one complete "
        "body. Retry as a streamed request, or ask this server's owner to switch stream-to-upstream off",
        "upstream_error", code=NOT_REASSEMBLABLE,
    )


async def _reassembled_answer(resp: httpx.Response, handle: ClientHandle, ctx: _Ctx,
                              ch: Choice, resolved: str | None, start: float, slot: Slot,
                              path: str) -> dict[str, object]:
    """Read an engine stream back into the one body a non-streamed caller asked for (#434).

    The lever is on for this server and this door, so the request went upstream as `stream: true` and the
    engine answered with `text/event-stream`. Nothing of that reaches the caller: this consumes the stream,
    returns the object the engine would have sent had it been asked for a body, and the caller's response
    is built from that.

    Three things it has to keep doing while it reads:

    * **the response cap (#266)** — reassembly holds the answer, so it is bounded by
      `max_response_body_bytes` exactly as a buffered body is, counted on the bytes the engine sent rather
      than on the object being built. Over it the refusal is the same `502 response_too_large` and the same
      row, because the caller's fact is "this engine's answer is too big for the router to hold", whichever
      shape it arrived in.
    * **the terminal checks** — `Reassembler.body_dict()` refuses a stream that stopped mid-choice rather
      than returning a short answer with a 200. That is the one failure mode this feature must never ship,
      and it is why the refusal is terminal: the generation is already paid for, so walking on buys a second
      full answer for an outcome nobody can predict, exactly as `_buffered_answer` reasons for an oversized one.
    * **the engine's own failures** — a read error from the transport is re-raised untouched, because that is
      the dispatch loop's failover arm and it decides whether the machine is charged. Swallowing it into a
      reassembly refusal would have made a dead engine look like a bad translator.

    A stream that carried no `usage` at all is logged and otherwise passes: the ledger row then reads NULL
    tokens, which is the truth, and `scripts/loadtest/streamprobe.py` is what tells an operator whether the
    family they switched on is one of the families that answers unasked.
    """
    limit = get_settings().max_response_body_bytes
    acc = Reassembler(path)
    seen = 0
    try:
        async for piece in resp.aiter_bytes():
            seen += len(piece)
            if seen > limit:
                raise answer_too_large(limit)
            acc.feed(piece)
        data = acc.body_dict()
    except OpenAIAPIError:
        # Same order as `_buffered_answer`: close the upstream first (a tunnel's `aclose` cancels the
        # agent's engine request), then the slot, then the row — #264's rule that capacity is returned
        # before bookkeeping, so a fault inside the row cannot strand it.
        await resp.aclose()
        await handle.release()
        slot.release()
        _record_failure(ctx, ch, resolved, 502, ANSWER_TOO_LARGE, start)
        raise
    except StreamNotReassemblable as exc:
        await resp.aclose()
        await handle.release()
        slot.release()
        # The reason lives here and not in the refusal above: the caller is told the kind (#206), and this
        # is the only place the sentence that says *which* check fired exists.
        get_logger("proxy").warning(
            "stream_reassembly_failed", server_id=ch.server.id, server=ch.server.name,
            model=ch.model, reason=exc.reason)
        _record_failure(ctx, ch, resolved, 502, NOT_REASSEMBLABLE, start)
        raise _reassemble_refusal() from None
    # One line per reassembled answer, at DEBUG: the lever is inferred per request and the caller cannot
    # see it (#159's invisibility), so this is the only place an operator can confirm the engine really
    # streamed rather than ignoring the ask and answering a body. `scripts/loadtest/streamprobe.py` reads
    # it to decide whether a family has earned its default, because a default earned on an engine that
    # never streamed would be a lie about that family rather than a no-op.
    get_logger("proxy").debug(
        "stream_answer_reassembled", server_id=ch.server.id, server=ch.server.name,
        model=ch.model, path=path, bytes_read=seen, usage_present=acc.saw_usage)
    if not acc.saw_usage:
        # Not a fault and not a refusal: an engine whose stream omits usage is answered with the body it
        # sent, and the cost columns go empty. Stated once per answer because that silence is otherwise
        # indistinguishable from an engine that served zero tokens, which is the reading #66 forbids, and
        # kept separate from the line above because the DEBUG line only exists when somebody asks for it.
        get_logger("proxy").info(
            "stream_reassembled_without_usage", server_id=ch.server.id, server=ch.server.name,
            model=ch.model, bytes_read=seen)
    return data


def _record_abandon(ctx: _Ctx, ch: Choice, resolved: str | None, start: float) -> None:
    """One ledger row for an attempt its **caller** abandoned (#322, #321's ledger half).

    Same class #169 writes while queued — `499 client_cancelled` — so "the caller hung up" is one
    bucket across both phases rather than two. The row keeps its `server_id`, unlike #169's
    null-server refusal, because an engine really was asked and really spent the time: #321's
    measured run burned 900 s of a two-slot machine on three requests whose clients had already
    timed out, and a row that names no machine cannot answer "which one was held". `latency_ms` is
    the attempt's real wall time, which is exactly that capacity.

    What the row does **not** do is call anything a fault. `metrics_registry` is not touched at
    all — no EWMA latency sample (a truncated attempt is not a latency), no success/failure
    outcome, no warmth movement — because a client closing its socket says nothing about an engine.
    `client_cancelled` is likewise out of Analytics' fault predicate (`monitor/analytics._faults`)
    for the same reason #234 took the route-gap rows out of it: an operator's error column answers
    "is this machine failing?", and a caller leaving is not an answer to that question. The row
    still counts as a failed request (#125's `_failed`), so the Requests page, the error-class
    listing and the outage windows keep seeing it.
    """
    _log_row(ctx, ch, resolved, status=499, error_class=CLIENT_CANCELLED,
             latency_ms=int((time.monotonic() - start) * 1000), ttft_ms=None, streamed=False)


async def _watched_step[T](
    work: Awaitable[T], ctx: _Ctx, ch: Choice, resolved: str | None,
    start: float, handle: ClientHandle, slot: Slot,
    disconnect_check: Callable[[], Awaitable[bool]] | None,
    *, resp: httpx.Response | None = None,
) -> T:
    """Await one long step of a non-streaming attempt while watching for its caller (#322).

    #169 stopped looking once the slot was granted, so an attempt outlived its client by as much as
    `upstream_read_timeout`: on #321's run that held both slots of a two-slot engine for 300 s and
    starved every later request into `queue_timeout`. The same poll — `client_disconnect_poll_s`,
    `routing/scheduler.watch_client_disconnect`, no second cadence — now runs across the two awaits
    that can be long: the engine's response head and the buffered answer.

    Three states, because a dispatched attempt does not always have a client behind it: connected,
    gone, and **nothing to poll** (an internal load — #334's pre-warm, arriving through #315's
    shared queue). The third is `disconnect_check is None` and is *not* a disconnect: reading it as
    one would cancel every pre-warm the instant it started.

    A confirmed disconnect ends the walk, not just this step: close in #264's order
    (`resp.aclose()` — the tunnel transport turns that into the agent's `cancel` frame and a direct
    transport aborts httpx — then `handle.release()`, then `slot.release()`), record the
    caller's own class, and raise. No failover, no fault attempt, no penalty (#214's rule for
    refusals: there is nobody left to answer). The engine's side of what follows is the engine's
    business — closing the connection is the whole obligation (#322 item 7).
    """
    if disconnect_check is None:
        return await work

    task = asyncio.ensure_future(work)
    poller = asyncio.ensure_future(watch_client_disconnect(disconnect_check, task))
    try:
        done, _ = await asyncio.wait((task, poller), return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            # Answered, or failed on its own: whatever the engine said is still the fact the
            # dispatch loop acts on, including the `httpx.HTTPError` that becomes a failover.
            return task.result()
        task.cancel()
        # The cancelled step's own error is nobody's answer, and its cancellation is a
        # `CancelledError`, not an `Exception`: swallowing only the former would let an abandoned
        # attempt cancel the request task instead of answering with the caller's own refusal.
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        if resp is not None:
            await resp.aclose()
        await handle.release()
        slot.release()
        _record_abandon(ctx, ch, resolved, start)
        raise OpenAIAPIError(
            499, "Client disconnected during dispatch", "server_error", code=CLIENT_CANCELLED,
        )
    finally:
        poller.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await poller
        # #616: this helper's await can now be cancelled from outside — the request's own ceiling
        # (`request_timeout_s`) expired while its engine was still composing. `asyncio.wait` has not
        # cancelled the engine send on the way out since 3.11, so without this the send runs on after
        # the patience arm above has given the client back: #264's orphan attempt, in a third coat.
        # Since #529 the cancellation is the whole abort — the client is shared and stays open, and a
        # direct-mode send dies with its own httpcore connection.
        # On every other path out of here the task is already settled — answered, or cancelled and
        # drained above — so this is a no-op unless someone upstream cancelled us.
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _patience_log(ctx: _Ctx, ch: Choice, patience: RequestPatience, *, where: str,
                  attempts: int | None = None) -> None:
    """One operator-facing line for a request its own ceiling ended (#616), naming where it stopped.

    The refusal the caller gets deliberately says nothing about which machine it was waiting on (#206),
    so the log line is the only place a diagnosis can tell a fleet that is genuinely too slow from a
    caller whose ceiling is too short. `where` names the phase, because the three places the ceiling is
    asked have different remedies: `between_candidates` says the walk had a machine left and no time for
    it, `after_warm_gate` says the load wait ate the patience, `head_wait` says the engine was asked and
    had not begun its answer. `overdrawn_s` is how far past the ceiling the walk ran to notice, which is
    how a window that should have been clamped would first show up.
    """
    log.warning("request_patience_spent", server_id=ch.server.id, server=ch.server.name,
                model=ch.model, ceiling_s=patience.ceiling_s, where=where,
                overdrawn_s=round(max(0.0, -patience.left_s()), 3), attempts=attempts,
                key_id=ctx.principal.key_id)


async def _head_within_patience[T](
    step: Awaitable[T], *, patience: RequestPatience, ctx: _Ctx, ch: Choice,
    resolved: str | None, start: float, handle: ClientHandle, slot: Slot,
) -> T:
    """Await one attempt's response **head**, cut short by the request's own ceiling (#616 option A).

    Shared by both doors since #877 ruled that the ceiling attaches per realtime *turn*: the HTTP walk and
    `proxy/realtime.py::_run_turn` call this same helper, so "the ceiling bounds waiting, never an answer" is
    one implementation with one boundary rather than two that can drift. `handle` is the pooled connection
    this attempt was made on, from #529's per-server cache; both doors have one since the realtime door moved
    onto that cache, so the give-back below is unconditional.

    This is the last point in an attempt where the ceiling may act, and the boundary is the ruling's own:
    it bounds waiting, so the instant an engine's status line and headers exist the request is being
    *served* and nothing here ends it. Cutting a stream mid-answer would turn a served request into a
    short one, and usage accounting for a truncated answer is the half of #432 this ruling explicitly
    leaves out — which is also why no clamp of this kind appears on the body read that follows.

    Only this ceiling can produce the `TimeoutError` caught below, which is what makes the attribution
    safe. The engine's own windows end as httpx types: `TunnelHeadTimeout` derives from
    `httpx.ConnectTimeout` and is answered by the walk as #432's `upstream_timeout`, and a direct-mode
    read timeout is `httpx.ReadTimeout`; neither is a `TimeoutError`. The tunnel transport's own
    `asyncio.wait_for` already converts its deadline into `TunnelHeadTimeout` for the same reason
    (`tunnel/transport.py`), so nothing inside `step` raises the bare type this arm reads.

    The step is run as a task the helper owns, and cancelled on the way out. That is not decoration:
    `asyncio.wait_for` would cancel only this helper's own await, leaving `_watched_step`'s engine send
    running on as an orphan attempt whose exception nobody retrieves — which is #264's leaked-slot problem
    in a different coat. So the task is cancelled and drained here, with its errors suppressed, because the
    caller has already been answered. Since #529 the cancellation is the **whole** abort: the attempt's
    client is shared and stays open, so the old `client.aclose()` that used to sit in this arm and drag
    the connection down with it is gone. Both transports honour the cancellation — a tunnel send's
    `except BaseException` sends the agent its `cancel` frame (`tunnel/transport.py`), and a direct send
    dies with its httpcore connection — and `tests/test_upstream_clients.py` holds the direct half,
    because a pool that kept a cancelled connection busy would be a ceiling quietly shrinking.

    Cleanup is the disconnect arm's order (#264): give the handle back, then give the slot back, then
    record, then raise — so a fault inside the bookkeeping cannot strand capacity. The row names this
    machine and is charged to no fault column, for the reason #432 gives its own head wait: an engine that
    was asked and had not begun answering says nothing about whether it is unwell. What is different is
    the answer: the caller is told the router ended the wait, in its own ceiling's number, and is sent with
    no `Retry-After` because a retry joins the line at the back and pays it fresh (#805's ruling).
    """
    step_task = asyncio.ensure_future(step)
    try:
        async with asyncio.timeout(max(0.0, patience.left_s())):
            return await step_task
    except TimeoutError:
        step_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await step_task
        # The connection this attempt was made on goes back before anything else, in #264's order, because a
        # pool that kept a cancelled connection busy would be a ceiling quietly shrinking. Both doors hand a
        # handle now (#529 took the realtime door onto the per-server cache), so nothing here branches on who
        # called: whoever's client this is, it goes back before the slot.
        await handle.release()
        slot.release()
        _record_failure(ctx, ch, resolved, 0, "request_timeout", start, count_error=False)
        _patience_log(ctx, ch, patience, where="head_wait")
        raise patience.refusal() from None


async def _complete_success(ctx: _Ctx, ch: Choice, resolved: str | None, start: float,
                            resp: httpx.Response,
                            usage_hook: Callable[[dict], tuple[int | None, int | None, int | None]]
                            | None = None,
                            data: dict[str, object] | None = None,
                            ) -> None:
    """Non-streaming completion: metrics + log + pin refresh + Responses response_id.

    ``usage_hook`` (#163 Phase 5, docs/anthropic.md §8): the endpoint wire adapter's
    (prompt, completion, cached) extractor for this response body — which usage spellings
    mean what is wire knowledge, so it comes from ``proxy.wire`` exactly like the stream
    scanner. Defaults to the OpenAI adapter's mapping.

    ``data`` (#434): the answer's object, already in hand, read instead of ``resp.json()``. Only a
    reassembled stream passes it — the engine answered that request with `text/event-stream`, so there is
    no body on the response for `json()` to read, and the reassembler's object *is* the answer the ledger
    has to price. Every metric here is measured the same either way: the row says `streamed=False`
    because the caller asked for one body and got one (#159), whatever the engine was asked to do.
    """
    latency_ms = int((time.monotonic() - start) * 1000)
    _route_answered(ctx, ch)  # the engine served this route (#234 Part 2)
    prompt_tokens = completion_tokens = cached_tokens = None
    if data is None:
        try:
            data = resp.json()
        except (ValueError, json.JSONDecodeError):
            data = None
    if isinstance(data, dict):
        prompt_tokens, completion_tokens, cached_tokens = (
            usage_hook or wire_for(OPENAI).usage)(data)
    tps = None
    if completion_tokens and latency_ms > 0:
        tps = completion_tokens / (latency_ms / 1000.0)
    metrics_registry.get(ch.server.id).update(latency_ms=latency_ms, ttfb_ms=latency_ms, tps=tps, ok=True)
    if resolved:
        last_used_registry.record(ch.server.id, resolved)  # stickiness signal for virtual pools (#82)
        # Warmth feedback (#103 Tier 3): a completed dispatch proves the engine served
        # this model; on a single-model server the other models just became cold.
        warmth.confirm(ch.server.id, resolved, single_model=ch.server.single_model_mode,
                       engine_type=ch.server.engine_type)
    _log_row(ctx, ch, resolved, status=resp.status_code, error_class=None,
             latency_ms=latency_ms, ttft_ms=latency_ms, streamed=False,
             prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
             cached_tokens=cached_tokens)
    # #643: this is the flip #352's window exists to bound. `set` refuses it while the pair is
    # cooling, so the setting limits how often the client is moved, not how often the shadow reports
    # a move. Nothing here reads the answer: the hold is the behaviour, and its count is on
    # `GET /admin/api/v1/pins`.
    #
    # #868: keyed on `ctx.conversation_id`, the resolved identity this row carries. Read and write are
    # therefore the same value by construction — `_order_choices` is handed `identity.conversation_id` and
    # `_Ctx` is built from that same object — so a turn can only ever refresh the pin its own conversation
    # holds. `key_id` rides along for the flip window alone, which #352 still counts per credential.
    pin_table.set(ctx.conversation_id, ctx.requested, ch.server.id, get_settings().pin_ttl_s,
                  key_id=ctx.principal.key_id)
    if ctx.path in RESPONSES_FAMILY and isinstance(data, dict):
        rid = data.get("id")
        # A keyless turn records no chain (#208): a response id is a capability, and recording it
        # against no key would let any later stranger replay it and be routed to this server.
        if isinstance(rid, str) and rid and resolved and not ctx.principal.is_anonymous:
            # The chain records the identity this turn resolved to (#514), so the next turn that names
            # this id has the router's own record of which conversation the caller meant — including a
            # turn whose identity came *from* its parent, which is how a `/v1/responses` chain keeps
            # counting turns when nothing here ever fingerprinted its messages.
            await sticky.record(rid, ch.server.id, ctx.principal.key_id, resolved,
                                conversation_id=ctx.conversation_id, conv_turn_no=ctx.conv_turn_no)


def _make_completion(ctx: _Ctx, ch: Choice, resolved: str | None, start: float, slot: Slot):
    """Streaming completion: returns (on_complete, on_first_chunk, on_usage) hooks.

    Reaching this point means the engine answered with 2xx headers, which also settles the route
    question (#234 Part 2): whatever the gap memory held about this (server, path) is now stale. The
    stream may still die later, but the engine demonstrably mounted the route, and a mid-stream fault
    is not a capability answer.
    """
    _route_answered(ctx, ch)
    state: dict[str, int | None] = {
        "ttft_ms": None, "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None,
    }

    def on_first_chunk() -> None:
        if state["ttft_ms"] is None:
            state["ttft_ms"] = int((time.monotonic() - start) * 1000)
            if resolved is not None:
                # Warmth feedback (#103 Tier 3): the first delta arrived, so the engine
                # served this model — confirm warmth for follow-up admissions.
                warmth.confirm(ch.server.id, resolved, single_model=ch.server.single_model_mode,
                       engine_type=ch.server.engine_type)

    def on_usage(prompt_tokens: int | None, completion_tokens: int | None,
                 cached_tokens: int | None = None) -> None:
        # Best-effort usage from a stream that carries it — an OpenAI usage chunk
        # (stream_options.include_usage) or an Anthropic message_start / message_delta pair;
        # engines that omit usage leave these None. The scanner is the endpoint's wire adapter.
        if prompt_tokens is not None:
            state["prompt_tokens"] = prompt_tokens
        if completion_tokens is not None:
            state["completion_tokens"] = completion_tokens
        if cached_tokens is not None:
            state["cached_tokens"] = cached_tokens

    async def on_complete(*, ok: bool = True, status: int = 200) -> None:
        latency_ms = int((time.monotonic() - start) * 1000)
        ttft_ms = state["ttft_ms"]
        completion = state["completion_tokens"]
        tps = None
        # Decode throughput = completion tokens over the generation window (first token →
        # last token); whole-request rate when TTFT is unavailable.
        if completion and completion > 0:
            window_ms = (latency_ms - ttft_ms) if (ttft_ms is not None and latency_ms > ttft_ms) else latency_ms
            if window_ms > 0:
                tps = completion / (window_ms / 1000.0)
        metrics_registry.get(ch.server.id).update(
            latency_ms=latency_ms, ttfb_ms=ttft_ms, tps=tps, ok=ok
        )
        slot.release()
        _log_row(ctx, ch, resolved, status=status if ok else 502,
                 error_class=None if ok else "stream_error",
                 latency_ms=latency_ms, ttft_ms=ttft_ms, streamed=True,
                 prompt_tokens=state["prompt_tokens"], completion_tokens=completion,
                 cached_tokens=state["cached_tokens"])
        if ok:
            if resolved:
                last_used_registry.record(ch.server.id, resolved)  # stickiness signal for virtual pools (#82)
                # Raw (non-SSE) streams never fire on_first_chunk; confirm warmth here too.
                warmth.confirm(ch.server.id, resolved, single_model=ch.server.single_model_mode,
                       engine_type=ch.server.engine_type)
            # The streamed twin of the write above, with the same key (#868): the conversation this
            # request's row carries, and the credential only for the flip window.
            pin_table.set(ctx.conversation_id, ctx.requested, ch.server.id, get_settings().pin_ttl_s,
                          key_id=ctx.principal.key_id)

    return on_complete, on_first_chunk, on_usage


# --------------------------------------------------------------------------- streaming
def _is_usage_only_event(part: bytes) -> bool:
    """True for a complete SSE data event carrying a usage object with no choices — exactly
    the metadata-only event ``stream_options.include_usage`` adds to a stream."""
    s = part.strip()
    if not s.startswith(b"data:"):
        return False
    payload = s[len(b"data:"):].strip()
    if not payload or payload == b"[DONE]":
        return False
    try:
        obj = json.loads(payload)
    except (ValueError, json.JSONDecodeError):
        return False
    return isinstance(obj, dict) and isinstance(obj.get("usage"), dict) and not obj.get("choices")


def _sse_relayed_boundary(chunk: bytes, tail: bytes) -> tuple[bytes, bool]:
    """Where the relayed stream stands after one chunk: the bytes to remember, and whether a
    comment is safe to write.

    SSE's event boundary is a blank line, so a frame the relay injects is a frame of its own only
    when the stream ends at one. ``tail`` carries the last terminator across chunks because the
    boundary can arrive as a chunk of itself: ``…\\n`` followed by ``\\n`` is a boundary and neither
    chunk says so alone. CRLF is normalised the way ``proxy.reassemble`` normalises it — llama.cpp
    and several proxies write it, and reading ``\\r\\n\\r\\n`` as no boundary would mute every
    keep-alive on those engines.
    """
    merged = (tail + chunk).replace(b"\r\n", b"\n")
    return merged[-2:], merged.endswith(b"\n\n")


def _strip_usage_event(chunk: bytes) -> bytes | None:
    """Drop usage-only SSE events from one relayed chunk (#159).

    The router injected ``stream_options.include_usage`` because the requester did not ask for
    usage; the engine's usage-only event must not leak into the client's stream — the client
    sees what an engine without usage reporting would have sent it. Only fully framed chunks
    (ending at an SSE blank line) are rewritten: every surviving event keeps its exact bytes,
    content-bearing events are never touched, and a chunk left empty is dropped outright.
    Unframed (partial) chunks pass through untouched — never re-framed.
    """
    if not chunk.endswith(b"\n\n"):
        return chunk
    head = chunk[:-2].split(b"\n\n")
    kept = [p for p in head if not _is_usage_only_event(p)]
    if len(kept) == len(head):
        return chunk  # nothing to drop: the byte-identical common case
    if not kept:
        return None
    return b"\n\n".join(kept) + b"\n\n"


async def _sse_stream(resp: httpx.Response, handle: ClientHandle,
                      on_complete, on_first_chunk, on_usage,
                      suppress_usage: bool = False,
                      scan: Callable[[bytes], tuple[int | None, int | None, int | None]] = _scan_sse_usage,
                      error_event: Callable[[BaseException], bytes | None] = _sse_error_event,
                      *, server: str | None = None, model: str | None = None,
                      ) -> AsyncIterator[bytes]:
    """SSE passthrough: inject a keep-alive comment at an event boundary on upstream silence; end
    mid-stream failure with the wire adapter's terminal frame; release the slot when the stream ends.

    ``suppress_usage`` (#159): when the router injected ``stream_options.include_usage`` for a
    requester who did not ask for usage, the engine's usage-only events are stripped from the
    relayed stream. The usage scan and ``on_usage`` run first, so the log capture is unaffected.

    ``scan`` (#192 Seam B): the endpoint wire adapter's SSE usage scanner — which protocol
    events carry usage is wire knowledge, so it comes from ``proxy.wire``, not from here.

    ``error_event`` (#163 Phase 3, docs/anthropic.md §6): the wire adapter's terminal frame
    for a dying engine stream. The OpenAI wire injects its shipped error event; the Anthropic
    wire answers ``None`` — the relayed stream simply ends where the engine stopped.

    ``server`` and ``model`` are for the operator's log line and nothing else (#650): a dying
    stream's refusal names the *kind* of failure and quotes no transport, so without these the
    one place the reason survives would be the exception text, which says which machine died
    only on a tunnel.
    """
    keepalive = get_settings().keepalive_interval_s
    it = resp.aiter_bytes()
    read_task = asyncio.ensure_future(it.__anext__())
    ok = True
    # Nothing relayed yet, so a comment injected now opens an event of its own. #1154: this flag is
    # the difference between a keep-alive and a corrupt frame — written while a `data:` line is still
    # arriving, the comment's newline ends that half-written line and its blank line dispatches the
    # incomplete event, so the client is handed invalid JSON where it expected a chunk. Waiting out
    # one more interval is the cheaper failure; the client cannot recover from a broken event.
    relay_tail, at_boundary = b"", True
    try:
        while True:
            done, _ = await asyncio.wait({read_task}, timeout=keepalive)
            if read_task not in done:
                if at_boundary:
                    yield b": keep-alive\n\n"
                continue
            try:
                chunk = read_task.result()
            except StopAsyncIteration:
                break
            except Exception as exc:  # httpx read error or tunnel ConnectionError
                ok = False
                # The caller's frame names the *kind* and quotes nothing (#650), so this is the one
                # place the reason survives at all: `on_complete` below writes
                # `error_class="stream_error"`, which is a class word, and nothing else sees `exc`.
                # The log is operator-facing, which is precisely why the tunnel's server id and the
                # agent's own wording belong here and not on the frame — #206 constrains the refusal,
                # not the diagnosis. Losing it would make a mid-stream tunnel death unobservable to
                # the person who has to fix it. The logger is resolved here rather than using this
                # module's: `configure_logging()` caches bound loggers and the lifespan re-runs it on
                # every start (`admin/login_guard.py` documents the trap), and nothing is logged on
                # the path that works.
                get_logger("proxy").warning(
                    "engine_stream_died", server=server, model=model, error=repr(exc))
                frame = error_event(exc)
                if frame is not None:  # #163 Phase 3: None = the stream just ends (§6)
                    yield frame
                break
            on_first_chunk()
            prompt, completion, cached = scan(chunk)
            if prompt is not None or completion is not None or cached is not None:
                on_usage(prompt, completion, cached)
            if suppress_usage:
                stripped = _strip_usage_event(chunk)
                if stripped is None:
                    read_task = asyncio.ensure_future(it.__anext__())
                    continue
                chunk = stripped
            relay_tail, at_boundary = _sse_relayed_boundary(chunk, relay_tail)
            yield chunk
            read_task = asyncio.ensure_future(it.__anext__())
    finally:
        if not read_task.done():
            read_task.cancel()
        await resp.aclose()  # tunnel: sends cancel to the agent; direct: aborts httpx
        await handle.release()
        await on_complete(ok=ok, status=resp.status_code)


async def _raw_stream(resp: httpx.Response, handle: ClientHandle, on_complete) -> AsyncIterator[bytes]:
    ok = True
    try:
        async for chunk in resp.aiter_bytes():
            yield chunk
    except Exception:
        ok = False
        raise
    finally:
        await resp.aclose()
        await handle.release()
        await on_complete(ok=ok, status=resp.status_code)


# --------------------------------------------------------------------------- selection
def _pin_has_capacity(server: Server, model: str) -> bool:
    sched = scheduler_registry.peek(server.id)
    if sched is None:
        return True
    # #98: a single-model server busy on a different model cannot admit this request
    # until the served model drains — don't let a pin jump ahead of candidates that
    # could take it now.
    if sched.single_model_mode and sched.active_by_model and model not in sched.active_by_model:
        return False
    # #122: "has capacity" must mean usable headroom. A saturated pinned server — or
    # one with waiters already queued, where a fresh grab would overtake them — is not
    # worth the pin when idle candidates sit behind it: let the pin fall through to
    # the candidate ranking instead of queueing the request on the busy server.
    #
    # That is the whole test. It used to end with `not sched.queue_full()`, which was the
    # per-machine waiting cap asking the same question a second time — SPEC-R1 (#393 comment
    # 14939) retired that cap, and what is left here already covers the case: a machine with
    # waiters on it falls through to the ranking whether or not its line had room left.
    return sched.headroom(model) > 0 and sched.queued == 0


def _can_start_now(server: Server, sm: ServerModel | None, model: str) -> bool:
    """#314: could this candidate *begin* the request this instant — a slot it may take, no
    waiter ahead of it, and the model already resident.

    Deliberately synchronous and engine-free: it is read once per candidate on the hot path,
    so it consults only the scheduler's counters and the stored load-state column that warmth
    keeps current between health cycles (#227 rule 4). `ready` is the same fact the ranking
    tier and #122's pin gate already trust; a model the router has not proven resident is not
    startable, because the alternative to queueing behind a warm server is paying a load —
    and #312's whole premise is that a load dwarfs generation speed.

    `headroom(model)` is already 0 on a single-model server busy with a different model (#98),
    and a model with a warm-up probe in flight cannot be granted a slot (#103), so both of
    those engine facts are included by reuse rather than re-derived here.
    """
    sched = scheduler_registry.peek(server.id)
    if sched is not None:
        if sched.closed or model in sched.probing:
            return False
        if sched.queued > 0 or sched.headroom(model) <= 0:
            return False
    return sm is None or sm.status == ModelStatus.ready


def _startable_flags(choices: list[Choice], engine_path: str | None) -> list[bool]:
    """#314's startability read over the whole candidate list, in candidate order.

    Split out of `_prefer_startable` so #352's shadow asks the pinned machine the *same* question the
    walk's order is built from, rather than a near-copy that can drift away from it: "could this
    candidate begin this request this instant" is one rule, and a displacement verdict that disagreed
    with the order would be a verdict about a fleet the router was not using.

    Re-read per dispatch rather than cached, because the counters behind it are live: a candidate that
    was startable when the walk was ordered may have filled in the meantime, and the shadow's job is
    to report what it saw at the dispatch boundary (#227 rule 4 — counters only, nothing awaited).
    """
    return [
        not route_gaps.has(c.server.id, engine_path) and _can_start_now(c.server, c.sm, c.model)
        for c in choices
    ]


def _shadow_displacement(ctx: _Ctx, choices: list[Choice], engine_path: str | None,
                         rank: int) -> None:
    """#352: ask, once per request, whether the pinned machine is worth this client's cache.

    Called after #314 has built the walk order and before the first candidate is tried, because the
    question is about the choice the walk is about to make: the pinned machine is weighed against
    the same candidate list, with the same startability rule (`_startable_flags`), at the same
    dispatch boundary the residency shadow uses below the slot grab. Once per request rather than
    once per candidate is deliberate — a failover to a second machine must not arm the flip window
    and then read `cooldown` on that same request's next attempt.

    Records only: `ctx.flip_*` is written and nothing here reorders, delays, or moves a request.
    Returns without recording when the switch is off, when no pin was present at dispatch, or when
    the pin names a server this walk has no candidate for — an absent verdict means "not evaluated",
    never "no flip needed" (#66).
    """
    if not get_settings().pin_flip_shadow_enabled:
        return
    if ctx.sticky:
        # §6.8's hard constraint: the response state is on the engine that produced it, so a flip
        # is not a candidate here. It is still worth recording when the turn is actually being held
        # up — a chain machine that cannot take its own turn is exactly the case #355 needs to
        # count. What #352 could not answer at all — whether another machine could have taken the
        # turn — is no longer unknown: #355's own shadow answers it on the row beside this verdict,
        # from the same startability projection, so this verdict stays the cheap "why is the pin not
        # a choice here" marker and says nothing about the other machines.
        chain = choices[0] if choices else None
        if chain is None or _can_start_now(chain.server, chain.sm, chain.model):
            return
        ctx.flip_verdict = displacement.VERDICT_CHAIN
        ctx.flip_pinned_server_id = chain.server.id
        ctx.flip_cost_ms = _prefix_cost_ms(ctx.conv_chain_chars)
        return
    if ctx.pinned_id is None:
        return  # no pin at dispatch (first request for the pair, or #208's keyless caller)
    pinned = next((c for c in choices if c.server.id == ctx.pinned_id), None)
    if pinned is None:
        return  # the pin names a server this walk has no candidate for (offline, unauthorized,
                # or it never offers the model): there is nothing to weigh it against
    flags = _startable_flags(choices, engine_path)
    alt_count = 0
    pinned_startable = False
    for c, ok in zip(choices, flags, strict=True):
        if c.server.id == ctx.pinned_id:
            pinned_startable = ok
        elif ok:
            alt_count += 1
    sched = scheduler_registry.peek(ctx.pinned_id)
    # The pinned machine's live waiters that beat this request on rank alone (§6.1): the difference
    # between "this client is behind traffic that outranks it" and "this client is merely late",
    # which is the distinction the maintainer's rule turns on.
    outranking = sched.outranking_waiters(rank, ctx.principal.user_id) if sched else 0
    decision = displacement.decide(
        key_id=ctx.principal.key_id, model=ctx.requested, pinned_id=ctx.pinned_id,
        pinned_startable=pinned_startable, outranking=outranking,
        alt_count=alt_count, chain_chars=ctx.conv_chain_chars)
    if decision is None:
        return
    ctx.flip_verdict = decision.verdict
    ctx.flip_pinned_server_id = ctx.pinned_id
    ctx.flip_cost_ms = decision.cost_ms
    # #673: the number this verdict was weighed against, on the same row as the verdict. Taken here,
    # after the `decision is None` return, so the column is NULL on exactly the rows where the count was
    # never read — switch off, no pin, the pin startable — rather than a 0 that would read as an answer
    # of "nobody outranks them" (#66). The `chain` verdict above returns before this line for the same
    # reason: that door knows nothing about rank. Keeping it beside the verdict also means the row and
    # the `pin_flip_shadow` line below describe one population, so neither can be read as the other's
    # census.
    ctx.flip_outranking = outranking
    # The clock is armed by the verdict alone, after the decision: `displaced` re-arms the window,
    # every other verdict leaves it to run out (#352 item 3). Nothing reads the return value — the
    # shadow has no `Retry-After` to give — so the hold is visible on the log line below instead.
    hold = displacement.note(decision.verdict, ctx.principal.key_id, ctx.requested)
    # #672: the line is news only when the verdict weighed something. `no_alt` with nobody outranking
    # the caller says "the pin is busy and there is nowhere else", which is not a fact about priority
    # and, on a fleet where each model lives on one authorized machine, is every pinned request: the
    # live instance measured 130 of its last 500 log lines doing exactly that, 126 of them with
    # `outranking: 0`. The ledger row is the census of every verdict either way, so the line the
    # operator reads without the ledger now reports the case the rule turns on and lets the rest go to
    # `debug` — the shape #618 gave the residency floor's per-poll line, for the same reason.
    report = log.info if outranking > 0 or alt_count > 0 else log.debug
    report("pin_flip_shadow", key_id=ctx.principal.key_id, model=ctx.requested,
             server_id=ctx.pinned_id, verdict=decision.verdict,
             # `alt_startable_count`, not `alt_startable`: that key means a *state* everywhere else —
             # `shared_backlog_shadow` logs one of `startability.START_STATES` under it, and so do the
             # ledger's `backlog_alt_startable` and `chain_alt_startable` columns. This path has a count
             # (`_startable_flags` answers yes/no per candidate, never a state), and a reader grepping
             # `alt_startable=` across the two shadows would read `2` as a startability verdict.
             alt_startable_count=alt_count, outranking=outranking, flip_window_s=hold)


def _prefix_cost_ms(chain_chars: int | None) -> int | None:
    """Price rebuilding this client's prompt with #165's prefill rate, or None when there is no
    instrumented chain to price (#66). The same rate as the residency shadow, so the two shadows quote
    one fleet number rather than each inventing their own — and since #476 the same function too, which
    is what makes that one number rather than one per shadow that happens to need it."""
    if chain_chars is None:
        return None
    return int(claims.prefix_cost_ms(chain_chars, get_settings()))


def _shadow_warm_wait(ctx: _Ctx, choices: list[Choice], engine_path: str | None) -> None:
    """#475: ask, once per request, what the order #314 just built gave up.

    Called at the same dispatch boundary as `_shadow_displacement` and for the same reason — the
    question is about the choice the order is about to make, so it has to be asked of the same candidate
    list with the same startability rule (`_startable_flags`) that the order was built from. Once per
    request rather than once per candidate, so a failover to a second machine does not report a trade the
    first machine's admission already made.

    Records only: `ctx.warm_wait_*` is written and nothing here reorders, delays, or moves a request.
    The trade is narrow on purpose. A candidate counts as *spared* only when #314 put someone else ahead
    of it **and** this model is `ready` on it — a machine that already has the model resident and lost
    only to being busy. Anything else was passed over for a reason the rule already weighs deliberately:
    a model that is not resident means the alternative to waiting really is the minutes-long load #312's
    premise was written about, and counting it here would bury the case #475 is looking for in verdicts
    where waiting was obviously the wrong answer. When several such machines were passed over, the one
    recorded is the one projected to free up soonest, which is the most favourable to waiting and so the
    hardest version of the question to answer.

    Returns without recording when the switch is off, when there is nothing to reorder, when the first
    candidate could not start this request this instant (so `_prefer_startable` left the order alone and
    no choice was made), or when no passed-over candidate had the model resident. An absent verdict means
    "not evaluated", never "the order was right" (#66).
    """
    if not get_settings().warm_wait_shadow_enabled or len(choices) < 2:
        return
    flags = _startable_flags(choices, engine_path)
    if not flags[0]:
        return  # nothing was startable: the order is #314's untouched ranking, and nobody was spared
    spared: tuple[int, int, bool] | None = None  # (server_id, wait_ms, measured?) of the soonest-to-free one
    for ch, ok in zip(choices, flags, strict=True):
        if ok or ch.sm is None or ch.sm.status != ModelStatus.ready:
            continue
        server_id = ch.server.id
        if server_id is None:
            continue  # an unsaved candidate row: nothing to time and nothing to record (#422)
        sched = scheduler_registry.peek(server_id)
        if sched is None:
            # No scheduler means no queue and no slots held, which makes such a candidate startable
            # anyway; it cannot be the machine the order passed over, so there is nothing to time.
            continue
        # #362's own estimate, read with this machine's own depth (`depth_ahead=None`): the router tells a
        # refused caller this number, so a shadow that quietly modelled the in-flight turn as well would
        # be a second truth about the same machine (#227 rule 4). It is the whole-seconds floor that makes
        # a box with one turn in flight and nobody queued read `1000`, and that resolution is part of what
        # gets read back, not a rounding to hide. Which kind of figure it is comes back with it.
        hint_s, measured = queue_full_hint(sched)
        wait_ms = hint_s * 1000
        if spared is None or wait_ms < spared[1]:
            spared = (server_id, wait_ms, measured)
    if spared is None:
        return
    obs = warm_wait.observe(
        spared_server_id=spared[0], wait_ms=spared[1],
        cost_ms=_prefix_cost_ms(ctx.conv_chain_chars), drain_measured=spared[2],
    )
    ctx.warm_wait_verdict = obs.verdict
    ctx.warm_wait_spared_server_id = obs.spared_server_id
    ctx.warm_wait_ms = obs.wait_ms
    ctx.warm_wait_cost_ms = obs.cost_ms
    ctx.warm_wait_drain_measured = obs.drain_measured
    log.info("warm_wait_shadow", key_id=ctx.principal.key_id, model=ctx.requested,
             chosen_server_id=choices[0].server.id, spared_server_id=obs.spared_server_id,
             verdict=obs.verdict, wait_ms=obs.wait_ms, cost_ms=obs.cost_ms,
             drain_measured=obs.drain_measured)


def _warm_wait_for_hold(ctx: _Ctx, server: Server,
                        hold_s: int) -> warm_wait.WarmWaitObservation | None:
    """#381's ruling (comment 27428): price the trade a rotation-cooldown defer is about to make.

    The same comparison #475's shadow records — *wait for the machine that is warm on this model, or pay
    a start elsewhere* — read here for **this** candidate, because the defer is decided per machine while
    the shadow prices one machine per request (the one #314's order passed over, which need not be the one
    the guard is holding). The classification is the shadow's own `observe`, tie rule and all, so no second
    arithmetic of the same comparison enters routing (#476's point), and the ruling's ¶1 refusal to mint an
    invented `saved_ms` is honoured by using no new quantity at all.

    **The wait side is the guard's own deadline, not #362's drain estimate.** On the shadow's path the
    spared machine is resident *and running*, so its projected drain is the wait. Here the machine holds a
    different model and this pair is refused for the rest of the hold, so what the caller would pay if the
    candidate were kept is exactly `hold_s` — the same number the other branch puts in `Retry-After`, which
    is what makes the two branches quote one clock rather than two opinions. Substituting the drain figure
    would have been the arithmetic error of this design: an idle held machine projects a one-second drain,
    so every hold in the fleet would have read as "waiting is cheap" and the switch would have quietly
    disabled #333. `drain_measured` is True on this path because the figure is a deadline this process set
    and can read back, which is stronger evidence than either state the ledger column describes; nothing
    here writes to the ledger at all, so #475's population is untouched (¶5).

    The cost side is #165's fleet prefill rate over this request's own instrumented chain, whose known
    cheapness (#438 measured 4.7× on one box) makes the comparison a direction-finder rather than a price —
    which is why the acting half ships behind its own switch, and off by default.

    Returns ``None`` when there is nothing to price: an unsaved candidate row (nothing to name, #422), or
    no instrumented chain to rebuild (#66: absent is not a verdict, and a missing price must never read as
    "waiting is cheap"). Returning the observation rather than a boolean keeps ``unpriced`` visibly a third
    answer in the log instead of collapsing into the defer.
    """
    if server.id is None:
        return None  # an unsaved candidate row: nothing to name and nothing to price (#422)
    cost_ms = _prefix_cost_ms(ctx.conv_chain_chars)
    if cost_ms is None:
        return None
    return warm_wait.observe(spared_server_id=server.id, wait_ms=int(hold_s) * 1000,
                             cost_ms=cost_ms, drain_measured=True)


async def _chain_alternates(db: AsyncSession, principal: KeyPrincipal, model: str,
                            protocol: str, *, exclude_server_id: int,
                            requirements: Requirements | None = None) -> tuple[str | None, int]:
    """#355: could **another** machine have started this chained turn — and how many were in play?

    The question #352's `chain` verdict left unanswered, in the shape #355's ruling needs it: not a
    boolean "somewhere else exists", but the *best* startability state among the other machines this
    key may use that offer the chain's model, beside the count of those machines. `resident` there
    means a machine that could have begun the turn this instant; `0` for the count means nobody else
    hosts the model at all, which is a finding and not a gap.

    Read through the same eligibility rules a fresh request would travel — share scope, liveness,
    the door's protocol, #99's availability mode, #64's explicit capability denials — so the answer
    describes machines this caller really could have used, not every machine in the fleet. Counting a
    machine that would have refused the turn on capability would overstate the ruling's "elsewhere",
    which is the one direction this instrument must not err in: a future move is priced off it.
    Deliberately **untraced**: these are not this request's candidates, and letting them into #341's
    note would say a chained turn was refused because of hosts that were never offered to it.

    One database read, and the caller takes it only when the chain's own machine cannot start the
    turn, so an ordinary served chain pays nothing here.
    """
    servers = [s for s in await authorized_servers(db, principal) if s.id != exclude_server_id]
    if not servers:
        return None, 0
    cands = await candidates_for_model(db, servers, model, protocol, requirements)
    states = [scheduler_registry.startability(s.id, model).state for s, _sm in cands]
    return chain_shadow.best_state(states), len(cands)


def _chain_shadow_body(payload: dict | None) -> chain_shadow.ChainBody | None:
    """Classify one request body for SPEC-C1's shadow, in whichever envelope it arrived (#633).

    `messages` first, then `input`: the same order `routing/conversation.chain_from_body` reads them
    in, so the shadow describes the conversation the request's own identity was computed from rather
    than whatever other field the body happens to carry. #633 option A is the reason both are read at
    all — a declared chain is a Responses body, but a prefix-hash conversation on this fleet is a
    `messages` body, and a shadow that read `input` alone reported nothing about it.
    """
    body = chain_shadow.inspect_chat(payload)
    return body if body is not None else chain_shadow.inspect(payload)


def _chain_shadow_of(body: chain_shadow.ChainBody, *, alt_startable: str | None,
                     alt_count: int | None) -> ChainShadow:
    """Assemble the three readable facts from a classified body and an alternate answer.

    The price is taken here rather than by each caller so the two triggers quote one rate —
    `conv_prefill_ms_per_kchar`, the same #165 number the residency and displacement shadows price
    with — and pass `alt_startable`/`alt_count` NULL together when the holder could take the turn,
    which is "nothing was being withheld" rather than a zero (#66).
    """
    return ChainShadow(
        reconstructable=body.carries,
        replay_cost_ms=chain_shadow.replay_cost_ms(body.carried_chars,
                                                   get_settings().conv_prefill_ms_per_kchar),
        alt_startable=alt_startable, alt_count=alt_count)


async def _shadow_chain(db: AsyncSession, principal: KeyPrincipal, payload: dict | None,
                        model: str, protocol: str, *, server_id: int, startable_now: bool,
                        requirements: Requirements | None = None) -> ChainShadow | None:
    """SPEC-C1's shadow half on one **declared** chained turn (#355 comment 13434).

    Three of the ruling's four facts, from two reads: what the body in hand carries
    (`routing/chain_shadow`'s classification), what replaying it elsewhere would cost at #165's rate,
    and — **only when the machine holding the chain cannot take the turn this instant** — how able
    the rest of this key's fleet is to start the chain's model. The fourth fact, how long the turn
    waited on its pinned machine, is the row's own `queue_wait_ms`: a chained turn has exactly one
    candidate, so there is one wait and the ledger says so once. (The widened trigger #633 adds does
    not share that premise, and `routing/chain_shadow.ChainShadow` says what its waits do mean.)

    `server_id` names the machine the turn would have gone to and `startable_now` whether that machine
    could begin the turn this instant. This branch takes the holder a `previous_response_id` declared
    and the refusal or hard route that followed it; the other trigger reads its own holder the same way
    and is a separate reader (`_shadow_chain_for_conversation`), because its turn has candidates enough
    to read the alternates off and this one does not.

    The switch off asks nothing and returns None, which leaves the four columns NULL — "not
    evaluated", never "nowhere to go" (#66). A body neither classifier reads (no `input`, no
    `messages`, or a shape that is neither) is the same silence.
    """
    if not get_settings().chain_shadow_enabled:
        return None
    body = _chain_shadow_body(payload)
    if body is None:
        return None
    if startable_now:
        # Nothing was being withheld: the holder can begin the turn, so the alternate question was
        # never in play and its columns stay NULL rather than showing a zero (#66).
        return _chain_shadow_of(body, alt_startable=None, alt_count=None)
    alt_startable, alt_count = await _chain_alternates(db, principal, model, protocol,
                                                       exclude_server_id=server_id,
                                                       requirements=requirements)
    return _chain_shadow_of(body, alt_startable=alt_startable, alt_count=alt_count)


def _shadow_chain_for_conversation(payload: dict | None, *, choices: list[Choice],
                                   pinned_id: int | None) -> ChainShadow | None:
    """#633 option A: SPEC-C1's shadow on a turn whose identity came from its own prefix hash.

    Ruling 23078 widens #355's instrument to the conversation traffic this fleet actually has, because
    armed on a declared `previous_response_id` alone it fired on none of it — the switch on, and every
    one of 14,142 rows in the read window NULL across all four columns. What the widening costs is the
    one thing the ruling names: the holder is no longer declared by a caller, it is inferred. So this
    function's whole job is to say which machine that is, in the least inventive way available.

    **The inferred holder is the machine this turn would have been offered first**: the server §6.4's
    pin holds for this key and model when the key holds one, and the walk's first choice when it does
    not. Those are one rule, not two — `_order_choices` moves a live, ready, unsaturated pin to the
    front — and the pin is the router's own answer to "which machine did this key's last turn on this
    model complete on", which is as close to "which machine holds this conversation's prefix" as this
    router may read without storing a conversation (#355's privacy boundary is why it may not read
    closer). A pin whose machine is not among the candidates at all — gone, or no longer eligible for
    this request — is a holder that cannot take the turn, which is the same reading the sticky branch
    brings to its own refusal, and the alternate question is then the one worth asking.

    That order is read **before** §5's startability pass runs, and that is a choice. `_prefer_startable`
    (#314) moves any machine that can start now ahead of one that can only queue, and it is not
    pin-aware, so on a busy fleet "who the walk really tried first" and "who probably still holds this
    prefix" come apart. Nothing about startability says where a conversation's KV lives, and guessing
    that is this function's only job, so it guesses from the preference order and pays for it on the
    row: when #314 sends the turn elsewhere, `server_id` names the machine that answered while
    `chain_alt_*` were read against the guess beside them.

    **The alternate answer comes from this request's own candidate list**, which is the one way the
    widened trigger is cheaper than the declared one: a declared turn has a single candidate, so
    `_chain_alternates` must go and ask eligibility what else serves the model, while this turn is
    already standing in front of the full list eligibility produced for it. Same population, same
    requirements, and no second query — deliberately, because this trigger runs on every conversation
    turn the router serves. Nothing here touches the database or an engine either: `startability` and
    `_can_start_now` read the counters and the projection the health cycles already wrote, which is
    also why this reader is synchronous where the declared one awaits.

    What it does cost is one canonical serialisation of the body, and that was measured rather than
    assumed before a trigger this broad was accepted: 0.15 ms on a 47 KB agent turn with a 25-entry
    `tools` array, against the 0.23 ms `routing/conversation` already spends fingerprinting the same
    body two lines earlier. So the widened read adds about two thirds of a cost this path already pays
    — the same order as the identity instrument it inherits scope from, which is the standard #633's
    trigger had to meet, since the identity of every one of these turns was being computed anyway.

    The figure then means what the ruling says it means: not "can a declared chain be replayed" but
    "would a guessed one have been", which is why the two populations stay separable on the row
    (`conv_parent_verdict` names the declared trigger and NULL is this one). Nothing acts on it:
    `_chain_rehome_forced` still reads a declared body only, so #355's acting half — and with it
    SPEC-C1's hard route — is untouched by this ticket.
    """
    if not choices:
        return None
    if not get_settings().chain_shadow_enabled:
        return None
    body = _chain_shadow_body(payload)
    if body is None:
        return None
    holder_id = pinned_id if pinned_id is not None else choices[0].server.id
    holder = next((ch for ch in choices if ch.server.id == holder_id), None)
    # Each machine is asked in *its own* engine-side model id rather than the public name the client sent
    # (a profile-fronted request names a profile, and the id behind it is what a machine holds), which is
    # also what `Choice.model` carries per candidate and what the scheduler itself keys on.
    if holder is not None and _can_start_now(holder.server, holder.sm, holder.model):
        # Nothing was being withheld, exactly as the declared branch reads its own hard route.
        return _chain_shadow_of(body, alt_startable=None, alt_count=None)
    # Every candidate but the holder, in `startability`'s own words — the identical read
    # `_chain_alternates` makes, from the list this request was already offered. A pin pointing off the
    # list leaves the whole list in, which is right: nothing on it is the holder.
    states = [scheduler_registry.startability(ch.server.id, ch.model).state
              for ch in choices if ch.server.id != holder_id]
    return _chain_shadow_of(body, alt_startable=chain_shadow.best_state(states),
                            alt_count=len(states))


def _chain_rehome_forced(payload: dict | None, exc: OpenAIAPIError,
                         requested: str | None) -> str | None:
    """SPEC-C1's forced half (#355): may this chained turn continue on another machine?

    Returns the reason word to record (`offline`, `owner_parked`, `availability`) or None for "no".

    Ruling 3 on #386 says `previous_response_id` is a hint, and #355 chose the option that makes it
    one: the chain may move, but only when the conversation can be reconstructed, and that is decided
    from the request in hand. The maintainer ruled on 2026-11-29 which half of that is approved without
    #414's hand-over price: **this** half — the forced one, where the machine holding the prefix cannot
    serve the turn at all, so the choice is refuse-or-answer-cold and no cost comparison is involved.
    The priced swap (holder up, but busy, and moving looks cheaper) stays gated on #414.

    Four conditions, all of them the ruling rather than preference:

    * The refusal must name a holder that **cannot** take the turn. `ChainHolderUnavailable` is raised
      for exactly those three causes; a 400 from the ownership check or from #64's capability denial
      carries no cause and is not a forced case, because re-homing it would change a refusal the caller
      was given a reason for.
    * The body must carry the conversation (`routing/chain_shadow`'s `replayable`), which is the whole
      of #355's option 2: `turn-only` and `referenced` have nothing to replay, so the turn keeps
      waiting for the machine that holds its state, exactly as §6.8 always answered.
    * The request must name a model. With no model in the body there is nothing to resolve elsewhere —
      §6.8 inherits the chain's model *because* it is sending the turn to the machine that recorded it.
      A model-less continuation of a dead chain stays refused rather than having a model invented for
      it.
    * `chain_rehome_enabled`, so a deployment can put §6.8's hard route back without a rollback.

    Nothing here decides *where* the turn goes: returning a reason only lets the ordinary eligibility
    and scoring path run, which is the same path a fresh request travels. That is what "re-homed, never
    refused" costs — one cold re-prefill on a machine the fleet already picks.
    """
    if not get_settings().chain_rehome_enabled:
        return None
    cause = getattr(exc, "cause", None)
    if not isinstance(cause, str) or not cause:
        return None
    if requested is None:
        return None
    body = chain_shadow.inspect(payload)
    return cause if body is not None and body.replayable else None


def _shadow_eviction(ctx: _Ctx, server: Server, wanted: str,
                     swap_reason: str) -> EvictionDecision | None:
    """#344 (#165's Phase 3): would pushing this machine's resident model out be worth the swap?

    Asked at the one point in the walk where the answer exists — after #333's guard has decided
    whether a swap may happen at all, and before a candidate that fails that guard is skipped. A
    verdict gathered only from candidates that *pass* the guard could never explain the refusal the
    guard produces, and that refusal is the row #344 exists to read: a machine left on the model it
    holds while requests wait for the model it does not.

    Evaluation only, the same contract as the two shadows beside it: `ctx.shadow_evict_*` is written
    and nothing here evicts, delays, loads, or reorders. Every fact it needs is already in this
    process — residency and its rivals from `routing/warmth`, the per-server queue from the
    scheduler, live pins from the pin table, #333's own reason from the guard above — so the shadow
    asks nothing of an engine and nothing of the database, and its verdict is the *same* residency
    answer the guard decided with rather than a second opinion.

    Returns without recording when there is no question to ask for this candidate: a host that really
    holds several models evicts nothing to load another, a model already resident is loaded without a
    swap, a machine with nothing resident has nothing to push out, and a machine this router has never
    queued on has no queue to price against. All four leave the columns NULL, which reads "not
    evaluated", never "nothing worth evicting" (#66). The decision is returned as well so the walk can
    keep one of them for the refusal row below; the attempt rows get this candidate's answer through
    `ctx`.
    """
    try:
        # Only a single-model host swaps to load a second model. A host that really holds several
        # loads this one alongside the rest, so there is no resident to evict and no price to ask —
        # the same scope #333's guard keeps (its scope 4), so the two read the same machines.
        if not server.single_model_mode:
            return None
        if warmth.resident(server.id, wanted):
            return None
        rivals = warmth.resident_rivals(server.id, wanted)
        if not rivals:
            return None
        sched = scheduler_registry.peek(server.id)
        # No scheduler means this machine has never been queued on, so its queue is not empty — it is
        # absent. A verdict priced from `(0, 0.0)` there would claim "nothing to gain" from a fact
        # this process does not have (#66), so the question is not asked at all.
        if sched is None:
            return None
        # Price the model the machine is *serving* when the queue says so. A machine batched on X
        # while an older Y is merely believed resident pushes X out, and pricing Y would record a
        # rebuild cost for a conversation nobody is losing.
        rival = sched.current_model if sched.current_model in rivals else rivals[0]
        rival_waiters, _ = sched.wait_facts(rival)
        wanted_waiters, wanted_waited = sched.wait_facts(wanted)
        # #400: `cooldown` in the planner means **refused** — it stops the weighing and writes
        # VERDICT_COOLDOWN, "no price was taken because the guard declined the swap". A quiet period does
        # not decline it: the request is queued on this machine and the load happens when the period ends,
        # so writing that verdict here would put #333's veto on a row where the router goes on to pay the
        # eviction. That column is the evidence this whole shadow exists to produce, so a deferred swap is
        # priced like the un-refused swap it is. Which guard held it is the operator's fact and still rides
        # the log line below, where naming it is useful and mislabelling nothing.
        refused = "" if swap_reason == warmth.QUIET_REASON else swap_reason
        decision = residency_planner.evict_verdict(
            server.id,
            rival,
            rival_inflight=sched.active_by_model.get(rival, 0),
            rival_pinned=pin_table.holds(server.id, rival),
            rival_waiters=rival_waiters,
            wanted_waiters=wanted_waiters,
            wanted_waited_s=wanted_waited,
            cooldown=refused,
        )
    except Exception:  # shadow telemetry is never allowed to break a request, as in #165 and #352
        return None
    if decision is None:
        return None  # the switch went off between the caller's read and this one
    ctx.shadow_evict_verdict = decision.verdict
    ctx.shadow_evict_model = decision.rival
    ctx.shadow_evict_cost_ms = decision.cost_ms
    ctx.shadow_evict_saved_ms = decision.saved_ms
    ctx.shadow_evict_waiters = decision.waiters
    # The verdict is the operator's fact, not the caller's (#206 withholds a foreign shared server's
    # load state, and which model sits on which machine is that state). It rides the log line the
    # same way #352's `pin_flip_shadow` does, so a live shadow period can be read without the ledger.
    log.info(
        "model_evict_shadow",
        server_id=server.id, model=wanted, rival=decision.rival, verdict=decision.verdict,
        swap_cost_ms=decision.cost_ms, queue_saved_ms=decision.saved_ms,
        wanted_waiters=decision.waiters, swap_guard=swap_reason or None,
    )
    return decision


def _shadow_lease(ctx: _Ctx, server: Server, wanted: str,
                  swap_reason: str) -> lease.LeaseDecision | None:
    """#381 Phase 1: who owns this machine next, and who waits — asked, never acted on.

    Runs beside `_shadow_eviction` and for the same reason: this is the one point in the walk where the
    router has decided, or is about to decide, whether the machine may change hands, so a verdict
    gathered anywhere else would be missing the candidates the guard skipped — and those refusals are
    where the lease rule's cost lands. #344 asks the pairwise question, whether pushing *this* resident
    out is worth *this* load; #381's ruling asked for the per-machine one, over the whole set of models
    a machine's traffic interleaves across, which is what `routing/lease` answers.

    Evaluation only, in the same contract as the two shadows beside it: `ctx.shadow_lease_*` is written
    and nothing here holds, delays, loads, reorders or dispatches. Every input is already in this
    process — residency and the per-model serve stamps from `routing/warmth`, the machine's own swap
    history, the queue from the scheduler, #333's reason from the guard above — so the shadow asks
    nothing of an engine and nothing of the database, and its account of whether a burst is open is the
    *same* stamp #400's quiet period decides with rather than a second opinion on it.

    `swap_reason` is that guard's answer for this exact candidate, passed in for the same reason: one
    component owns the guard, and a shadow running its own copy would be a second guard that happens not
    to act. The columns stay NULL when `routing/lease` finds no question to ask, which #66 reads as "not
    evaluated", never as "the rule would have let it go".

    The decision is returned as well as recorded, so the walk can keep the first candidate's answer for
    the all-candidates `model_swap_cooldown` refusal, exactly as it keeps #344's: when every machine is
    being kept on its current model, the caller's 503 should describe the machine the router preferred,
    not the last one the loop reached.
    """
    try:
        decision = lease.lease_verdict(server, wanted, swap_reason)
    except Exception:  # shadow telemetry is never allowed to break a request, as in #165 and #352
        return None
    if decision is None:
        return None  # switch off, not a single-model host, already resident, or nothing resident to hand over
    ctx.shadow_lease_verdict = decision.verdict
    ctx.shadow_lease_owner = decision.owner
    ctx.shadow_lease_hold_ms = decision.hold_ms
    ctx.shadow_lease_wait_ms = decision.wait_ms
    ctx.shadow_lease_waiters = decision.waiters
    ctx.shadow_lease_age_ms = decision.age_ms
    # The machine's own story, for the operator who owns it (#206): which model the rule keeps, whom
    # that delays and by how much, and how long the rotation has been running. A live shadow period is
    # readable from these lines without the ledger, exactly as #352's and #344's shadows are.
    log.info(
        "model_lease_shadow",
        server_id=server.id, model=wanted, verdict=decision.verdict, owner=decision.owner,
        hold_ms=decision.hold_ms, wait_ms=decision.wait_ms, waiters=decision.waiters,
        rotation_age_ms=decision.age_ms, swap_guard=swap_reason or None,
    )
    return decision


def _prefer_startable(choices: list[Choice], engine_path: str) -> list[Choice]:
    """#314: put the candidates that can start now ahead of the ones that can only queue.

    Two groups, each keeping its own ranked order. Reordering rather than dropping is the
    point: a busy candidate stays the fallback when every startable one fails, so a flaky
    resident peer cannot cost the request the queue it would have been served from today.
    Every read is synchronous and the list is short — one entry per authorized server
    offering the model.

    This is #122's rule generalised from the pin to every candidate: a request must not be
    parked behind waiters on a busy machine while an idle, resident one is available. A hard
    route is untouched, because a `previous_response_id` turn resolves to exactly one
    candidate (§6.8) and there is nothing to reorder.
    """
    startable = _startable_flags(choices, engine_path)
    if not any(startable):
        return choices
    ready = [c for c, ok in zip(choices, startable, strict=True) if ok]
    return ready + [c for c, ok in zip(choices, startable, strict=True) if not ok]


def _held_for_this_pair(conv: ConvIdentity | None, ch: Choice) -> bool:
    """#876's "unless": is there a compelling reason to wait for *this* machine?

    The ruling left the test to the build — *"unless theres some kind of compelling reason to hold it for a
    server"* — and named residency as its example, so the one reason built is the one it named: this
    conversation is what the pair on this machine is warm for, so the wait defends bytes this caller would
    otherwise pay to re-prefill anywhere else. Read through `resident_conv`, the same read #446's
    `pair_waiters` exclusion makes, so "whose pair is this" has one answer in the codebase.

    Three things are deliberately **not** reasons, each worth the sentence:

    * **A machine warm for somebody else.** That is #475's trade — wait for the warm box or start now on
      another that is just as ready — and the maintainer ruled it stays unpriced: `routing/warm_wait.py`
      records both sides and dispatches nothing. Making it a hold-back would restore the stacking this
      ticket exists to remove, because a machine the score ranks first is almost always warm for someone.
    * **The connection pin.** The pin already jumped this machine to the front of the list. Making a full
      machine unpassable for a *preference* is the behaviour #868 exists to remove, and #868 rules the pin
      follows a conversation rather than a key — until it lands, a key's pin must not hold a conversation's
      request out of an idle machine.
    * **#624's `must_queue`.** That rule says this machine's free slot belongs to the pair's new owner, so
      join its line. Walking on to an idle machine is not overtaking anyone, and #876 says the idle machine
      takes the request.
    """
    if conv is None or ch.model is None or not ch.server.residency_enabled:
        return False
    return residency_planner.resident_conv(ch.server.id, ch.model) == conv.conversation_id


def _could_wait_for(ch: Choice, engine_path: str | None) -> bool:
    """#922's ruling B: is this machine worth *waiting* on, when nothing can begin now?

    The same reads `_can_start_now` makes, minus its two counter checks — `queued` and `headroom` are what
    say "not yet", and a machine that is merely not yet is exactly the queue worth joining. What stays is
    the part of #314 that is not about capacity, because a wait there buys nothing the claim is for:

    * **not resident** — a model the router has not proven resident does not hold this conversation's
      prefix, so parking here re-prefills on someone else's box while wearing the warm machine's slot;
    * **a remembered route gap** (#233) — the caller would take a slot and be answered with a 404, and the
      walk would then move on having spent its queue turn for nothing;
    * **a closed scheduler, or a probe in flight for this model** (#103) — the box is not going to start
      this model soon; the probe is the load, and a prefix evicted for that load is not the bytes the aim
      is steering toward.
    """
    if route_gaps.has(ch.server.id, engine_path):
        return False
    sched = scheduler_registry.peek(ch.server.id)
    if sched is not None and (sched.closed or ch.model in sched.probing):
        return False
    return ch.sm is None or ch.sm.status == ModelStatus.ready


def _aim_resident_claim(choices: list[Choice], engine_path: str | None,
                        conv: ConvIdentity | None, pinned_id: int | None) -> list[Choice]:
    """#535's ruling (comment 27380): aim a conversation at the machine its prefix is warm on.

    **Aim, do not overtake** — the maintainer's own words for what this is, and for why it is worth
    anything: *"it's not a sign of priority, nor is it a sign that it can't go anywhere else, it's just
    one steering signal"*, and *"Some systems persist Prefixes to disk, so still benefits from going to
    the same machine."* The claim's machine therefore goes to the front of the candidates that **can
    begin this request now**, and nothing else about the walk moves: it is one more input to the order,
    not a mechanism, not a second per-conversation pin (Q3-C asked for exactly that), and not an
    exclusion — when the claimed machine cannot take the request, the request goes where #314 sends it.

    **When nothing can begin now, the aim ranks home inside the queue-only group** (#922, ruled option B,
    comment 29350: *"when a request can start now, it'll go to a free box, but when it has to wait anyway,
    it'll try and wait for the 'home' box"*). Ruling ¶4 said the claim *"persists as a ranking input when the
    box has waiters — it ranks, and the request queues normally behind them"*, and #314's `queued > 0`
    clause made it silent in exactly that case: a warm machine with waiters is not startable, so the aim
    returned the list unchanged and the go-home signal disappeared. The ruling keeps ¶1's word *"now"* where
    it has meaning — anything startable still wins, SPEC-Q2's "never parked where another candidate could
    start it" is untouched, and #475's unpriced trade stays unpriced — and adds the second range where the
    caller is going to wait whatever the order says: then the choice in front of them is **where to wait**,
    and home is first among the machines that could only queue. The list here is already split by
    `_prefer_startable`, so "first among the queue-only group" is position 0 of a list with no startable
    entry, and the caller joins the back of home's own line behind its own waiters — overtaking nobody,
    because there is nobody ahead of them who was not already there.

    Two reads it reuses rather than re-derives:

    * **`_startable_flags`** is the read `_prefer_startable` built this very list from, and #314's
      `queued > 0` clause inside it is what makes the ruling's *never overtaking a waiter* true by
      construction: a machine with someone waiting on it is not startable, so there is no position this
      aim could put the request into that is in front of them.
    * **`_held_for_this_pair`** is the read #876's hold-back and #446's `pair_waiters` exclusion both
      make, so "whose pair is this warm for" keeps one answer in the codebase (#476). It goes through
      the planner's `resident_conv`, which answers `None` once a resident has idle-expired — an aged-out
      claim stops steering on its own, with no second expiry written here.

    **The pin keeps precedence.** Ruling ¶5 calls this *"a second, softer conversation-scoped steering
    input alongside the per-conversation pin"*, and the pin is the fresher fact about where this
    conversation's bytes are — it is written when a turn completes on that machine — while #864's window
    exists to stop one client being displaced twice. So where the pin has already jumped a machine that
    can start now, the aim ranks its machine next rather than in front of it; where the pin is silent, or
    its machine cannot begin this instant, the aim's machine is first.

    **It reads `conv_residency_enabled`, not the pair table.** That table is filled by three switches —
    #446's residency shadow, #344's eviction shadow, and enforcement — and two of them measure and decide
    nothing. An order built off those would let a measurement choose which machine a caller lands on,
    which is #66's rule and the reason #381's acting half carries its own switch: enforcement is the
    switch that says residency decides admission, so it is the one this asks.
    """
    if conv is None or not get_settings().conv_residency_enabled:
        return choices
    startable = _startable_flags(choices, engine_path)
    ranked = list(zip(choices, startable, strict=True))
    # #922 B: which group the aim may reorder depends on whether anything can begin now. Both ranges leave
    # #122's no-overtake true by construction — the startable range promotes inside the group that has no
    # waiters in it, and the queue-only range moves a candidate no earlier than the front of the list the
    # score already built, where the walk parks rather than starts.
    queue_only = not any(startable)
    target = next((i for i, (ch, ok) in enumerate(ranked)
                   if ok and _held_for_this_pair(conv, ch)), None)
    if target is None and queue_only:
        target = next((i for i, (ch, _) in enumerate(ranked)
                       if _held_for_this_pair(conv, ch) and _could_wait_for(ch, engine_path)), None)
    if target is None:
        return choices
    home = 0
    if pinned_id is not None:
        # A pinned machine keeps the front when it is startable. In a fleet where nothing is, §6.4's gate
        # already stopped it jumping, so it holds the front only if it is standing there — and the aim
        # ranks beside it rather than over it, as ¶5 rules.
        pinned_at = next((i for i, (ch, ok) in enumerate(ranked)
                          if ch.server.id == pinned_id and (ok or (queue_only and i == 0))), None)
        if pinned_at is not None:
            home = pinned_at + 1
    if target <= home:
        # Already first, or already ranked just behind the pin: the order is what the aim wanted.
        return choices
    choices.insert(home, choices.pop(target))
    return choices


def _park_is_owed_elsewhere(conv: ConvIdentity | None, choices: list[Choice], from_i: int,
                            engine_path: str | None, asked: Choice) -> bool:
    """#876: at the instant this walk would join `asked`'s line, does a candidate still ahead beat it?

    SPEC-Q2's **Decides:** line says the walk *reorders*; #876's ruling (2026-12-19, option A) is that a
    machine which turns out not to be able to start the request is stepped past rather than waited on, even
    when the order said otherwise: *"if theres a free machine, a new request should hit it, unless theres
    some residency pinning"*, and *"unless theres some kind of compelling reason to hold it for a server,
    then it makes no sense to wait"*. §5's ordering asked this once, before the first grab; this asks it
    again where the answer is acted on, which is the only point the ruled sentence can be true.

    * **Forward only** — `choices[from_i + 1:]`, hence the `enumerate` on the walk's `for`. SPEC-Q2's other
      half is *"the walk reorders, it never drops"*, and a fall-through that could look backwards has no
      last machine to park on. Reading forward is what makes the walk terminate: the final candidate always
      parks, whatever the earlier ones concluded, so a busy candidate stays the fallback exactly as #314
      left it, and #314's mutation-proof (*filter rather than reorder* turns a parked caller into a refused
      one) stays red.
    * **The same rule, not a near-copy** — `_startable_flags` is the read `_prefer_startable` built this
      very list from, so the two ends of the walk cannot disagree about what "can begin now" means, and both
      carry #233's `route_gaps` memory (a machine the origin has already refused this route is not headroom,
      it is a 404) and #103's probe window. That is also what keeps #475 out of this: a fall-through only
      ever lands on a box that can begin this instant, never on one that would have to load or swap, so
      nothing here prices a wait for warmth against the cost of a re-prefill.
    * **Not away from our own warm pair** — `_held_for_this_pair`, the ruling's "unless".
    """
    if _held_for_this_pair(conv, asked):
        return False
    return any(_startable_flags(choices[from_i + 1:], engine_path))


def _forward_body_for(ch: Choice, resolved: str | None, requested: str | None, raw_body: bytes,
                      payload: dict | None, endpoint: _Endpoint, path: str,
                      stream: bool, ignore_prev: bool,
                      stream_upstream: bool = False,
                      profile: VirtualProfile | None = None) -> tuple[bytes, bool]:
    """The bytes to send to `ch.server`, and whether #159's usage was asked for in them (#497).

    Everything in it is a fact about the *candidate*, not about the request: `resolved` is this
    candidate's engine model id, #150's stored defaults come from this candidate's model row, and #159's
    `stream_options` is only offered to engine types this router has seen accept it. The walk built it
    inline for the candidate it was about to ask; when SPEC-Q1's award comes from a different machine than
    the one the caller queued on, the same three rules have to be re-applied to the machine that actually
    holds the slot, which is why this is a function rather than a stretch of the loop. The second value is
    what `_sse_stream` suppresses on the way back, so it travels out rather than being re-derived.

    `stream_upstream` (#434) is the fourth such fact, and again a candidate one: this server's lever is on,
    so a caller who asked for one body is served from a streamed engine answer. It rewrites `stream` to
    `true` — the only field here that came from the caller's own payload — and it is what makes the usage
    ask apply to a request whose caller never asked to stream at all, since a reassembled body has to carry
    the same `usage` the ledger prices from or the answer is priced wrong rather than refused.

    Raises the same 400 the walk raised for a multipart form whose `model` field cannot be rewritten.
    """
    # A rewrite needs an id to write. On the route-only path nothing resolves — the walk sets
    # `requested = None` there (see the "leave `model` untouched in the body" branch), but #981 keeps
    # the caller's own spelling in `raw_requested`, which is what reaches this parameter. Writing
    # `resolved` in that state sends `"model": null` where the caller's name should travel untouched,
    # which is what #1171 found on `/v1/moderations`.
    rewrite_model = requested is not None and resolved is not None and resolved != requested
    defaults = stored_params(ch.sm) if endpoint.gen_params and payload is not None else {}
    if endpoint.gen_params and payload is not None and profile is not None:
        # #992: a profile default is a pool-wide override above the answering model row's
        # stored default, field by field; the caller's own payload still wins via setdefault.
        defaults = {**defaults, **stored_params(profile)}
    inject_usage = (
        (stream or stream_upstream)
        and payload is not None
        and path in _USAGE_INJECT_PATHS
        and ch.server.engine_type in _USAGE_INJECT_ENGINES
        and "stream_options" not in payload
    )
    if not (rewrite_model or ignore_prev or defaults or inject_usage or stream_upstream):
        return raw_body, inject_usage
    if payload is None:  # multipart: splice the model part, keep the file bytes intact
        if rewrite_model:
            rewritten = multipart.rewrite_model(raw_body, resolved)
            if rewritten is None:
                raise OpenAIAPIError(
                    400, "Could not rewrite the 'model' form field: send the model as a "
                         "plain form field named 'model'", "invalid_request_error", param="model",
                )
            return rewritten, inject_usage
        return raw_body, inject_usage
    new_payload = dict(payload)
    if rewrite_model:
        new_payload["model"] = resolved
    if ignore_prev:
        # The chain is dropped: forwarding a foreign previous_response_id would only
        # make the target engine reject a response it never produced.
        new_payload.pop("previous_response_id", None)
    for key, value in defaults.items():
        # setdefault is the whole #150 contract: stored defaults fill gaps the
        # requester left, and never touch a field the requester chose to send.
        new_payload.setdefault(key, value)
    if stream_upstream:
        # #434: the lever's whole ask in one line — this engine is to stream an answer its caller asked to
        # receive in one piece. It overwrites whatever the caller put in `stream` (usually `false`, sometimes
        # nothing), and the caller's response is assembled from the stream so the field never comes back.
        new_payload["stream"] = True
    if inject_usage:
        # OpenAI's own spelling of "finish the stream with a usage chunk";
        # _sse_stream strips the resulting event again for this client (#159).
        new_payload["stream_options"] = {"include_usage": True}
    return json.dumps(new_payload).encode("utf-8"), inject_usage


def _caller_named_server(requested: str | None, profile: object | None,
                         choices: list[Choice]) -> bool:
    """True when the client's own model string named the machine it is being routed to (#340).

    `<server>/<model>` is a caller choosing a host (§6.4); a bare engine id is not, even when it
    contains a slash (`meta-llama/Llama-3` splits to a prefix that matches no server name), and
    neither is a virtual model whose members carry `server/` prefixes — that is the profile owner's
    pin, not this client's choice, which is the same distinction #327's `caller_named` makes. The
    comparison is against the servers about to be dispatched to, so a prefix naming a server this
    principal may not use can never turn this on.
    """
    if profile is not None or requested is None:
        return False
    parts = split_prefixed(requested)
    if parts is None:
        return False
    prefix = parts[0]
    # #797: the folded prefix *does* name the machine, so it counts here — a caller who typed
    # `box-d/llama` chose that host as surely as one who typed `Box-D/llama`, and a flag that
    # recognised only one spelling would apply #340's rules by the caller's capitalisation. The answer
    # is yes/no, so it needs no exact-first ordering: any spelling that names one of these hosts names
    # the same machine.
    return any(names_match(ch.server.name, prefix) for ch in choices)


async def _order_choices(
    cands: list[tuple[Server, ServerModel]], profile, request_priority: KeyPriority,
    requested: str,
    requirements: Requirements | None = None, protocol: str = OPENAI,
    *, conversation_id: str | None = None,
) -> tuple[list[Choice], int | None]:
    """Turn eligibility's candidate list into the order the walk will try.

    No principal: nothing here consults the credential any more. #868 took the last read of it — the pin
    lookup that used to key on `key_id` — and a `KeyPrincipal` parameter left in the signature would say
    the opposite of what is now true.

    `requirements` and `protocol` (#519): eligibility sorted that list by §6.9's capability
    tier, and both orderings below sort it again — by the score, or by the pool's strategy. A
    tier this function does not carry is a tier the request never sees, so the tier is passed
    down instead of left behind. A request with no requirement gives every candidate tier 0,
    which is the order as it was.

    `conversation_id` (#868) is the identity the pin is keyed on: the resolved conversation this
    request's own row will carry, so the pin a caller benefits from is the one its own traffic
    wrote. `None` is a request with no conversation to keep — the single-shot routes (#690), a
    keyless caller (#208, which the identity instrument is scoped away from), and the realtime
    door, which has no conversation identity at all and therefore stopped reading the
    credential's pin when the pin stopped being the credential's.
    """
    if profile is not None:
        choices = [Choice(s, sm.model_id, sm)
                   for (s, sm) in order_pool(cands, profile.strategy, requirements, protocol)]
    else:
        choices = [Choice(sc.server, sc.model.model_id, sc.model)
                   for sc in rank_candidates(cands, request_priority, requirements, protocol)]

    # PIN (§6.4): a valid pin jumps to the front when eligible, ready, and not saturated.
    pinned_id = pin_table.get(conversation_id, requested)
    if pinned_id is not None:
        for i, ch in enumerate(choices):
            if ch.server.id == pinned_id:
                if (ch.sm is None or ch.sm.status == ModelStatus.ready) and _pin_has_capacity(ch.server, ch.model):
                    choices.insert(0, choices.pop(i))
                break
    return choices, pinned_id


async def _capability_candidates(
    db: AsyncSession, principal: KeyPrincipal, engine_path: str | None = None,
    trace: AdmissionTrace | None = None,
) -> list[tuple[Server, ServerModel]]:
    """Candidates for an endpoint that names no model (moderations): every authorized live
    server, scored the same way a model request is. The synthesized `ServerModel` is a
    scoring placeholder — it is never forwarded, and `retry_on_missing` routes around any
    server whose engine does not actually implement the endpoint (§7).

    #327: the route axis applies here too, and with no model in the request there is nothing for a
    caller to have named, so every host a trusted verdict rules out for this surface is dropped — the
    engine's own answer or the shipped matrix's (#330). When that leaves nothing, the answer is the same
    named 404 the model path gives, saying which of the two ruled each server out: these servers are
    hosted-and-excluded rather than unknown, and an operator needs to know which rows to refresh.

    ``trace`` (#341) is the request's admission note, as on the model path: a server that does not
    speak this door and a host a verdict rules this surface out are both recorded, since this is the
    only place those exclusions happen for a request that names no model.
    """
    servers = []
    for s in await authorized_servers(db, principal, trace=trace):
        if OPENAI in parse_protocols(s.protocols_json):  # #192: an OpenAI-only route never
            # reaches an anthropic-only server — same eligibility rule as model candidates.
            servers.append(s)
        elif trace is not None:
            trace.exclude(s.id, PROTOCOL)
    if not servers:
        raise OpenAIAPIError(
            404, "No server is available to this key", "invalid_request_error",
            code="model_not_found", param="model",
        )
    if engine_path is not None:
        absent = await route_absent_servers(db, [s.id for s in servers], engine_path)
        if absent:
            if trace is not None:
                for server_id, source in absent.items():
                    trace.exclude(server_id, f"{ROUTE}({source})")
            if len(absent) == len(servers):
                raise OpenAIAPIError(
                    404, absent_route_refusal(
                        engine_path,
                        sorted(s.name for s in servers if absent[s.id] == SOURCE_ORIGIN_ANSWER),
                        sorted(s.name for s in servers if absent[s.id] == SOURCE_KNOWN_BY_VERSION),
                    ),
                    "invalid_request_error", code="endpoint_not_supported",
                )
            servers = [s for s in servers if s.id not in absent]
    return [
        (s, ServerModel(server_id=s.id, model_id=_CAPABILITY_MODEL, status=ModelStatus.ready))
        for s in servers
    ]


async def _chain_matches(db: AsyncSession, principal: KeyPrincipal, requested: str | None, state: ResponseState) -> bool:
    """Does this request continue `state`'s chain on the same model? (§6.8)

    `state.model` is the engine's bare model id recorded when the chain was created. A request
    matches when it names that same model — bare (``gpt-4``) or server-qualified to the chain's
    own server (``server/gpt-4``). A request naming a different model, or a different server,
    does not match: the caller then honors the client's explicit model choice and drops the
    chain rather than overriding the model they asked for.
    """
    if requested is None:
        return True  # model omitted: inherit the chain's model
    parts = split_prefixed(requested)
    if parts:
        prefix, rest = parts
        # #797: a chain continuation typed in another spelling of the same server name is the same
        # continuation. `state.server_id` is the only thing that decides where the state lives, so
        # folding the prefix here cannot send the turn anywhere the exact spelling would not have gone.
        hosts = await authorized_servers(db, principal, require_live=False)
        named = match_names(hosts, prefix, attrgetter("name"))
        if named:
            # An explicitly-named server must be the chain's own server, on the same model. `any`
            # rather than `named[0]`: with a case twin live, a folded third spelling matches both, and
            # the question asked here is "does this prefix name the holder", not "which row is first".
            return any(s.id == state.server_id for s in named) and rest == state.model
        # Prefix is not an authorized server: the whole string is a bare engine id.
        return requested == state.model
    return requested == state.model


async def _sticky_choices(db: AsyncSession, state: ResponseState, principal: KeyPrincipal,
                          requirements: Requirements | None = None,
                          protocol: str = OPENAI,
                          trace: AdmissionTrace | None = None) -> list[Choice]:
    """Hard-route a chain turn to the server holding its conversation state (§6.8). The model is
    already known to match the request (checked by ``_chain_matches``); the chain's model is
    served and the request's ``previous_response_id`` is forwarded so the engine continues it.

    #327's route axis is deliberately not applied here. This is not the pin #327 refuses to exempt
    (`pin_ttl_s`, which only reorders candidates): the caller is holding a handle to state that exists on
    this machine alone, so this is closer to naming a machine than to letting the router choose, and
    routing the turn elsewhere would strand the chain. The engine's own answer stays the client's answer.
    """
    # A chain belongs to the key that opened it. #208 makes that unconditional for a keyless
    # caller: it never records a chain, so it must never continue one either — there is no
    # identity that could own the conversation state this routes against.
    if principal.is_anonymous or (state.key_id is not None and state.key_id != principal.key_id):
        raise OpenAIAPIError(
            400, "previous_response_id does not belong to this key", "invalid_request_error",
            code="previous_response_id_not_found", param="previous_response_id",
        )
    server = await db.get(Server, state.server_id)
    inactive = await inactive_owner_ids(db)
    if server is None or not is_live(
        server, owner_active=server.owner_id not in inactive
    ):
        # #292: the machine behind this chain belongs to an account that may not route — the same
        # exclusion a fresh request gets, whether this turn continues the chain or only reads a
        # response from it. 503 stays honest: reactivating the owner brings the server back.
        # #355: all three of these are "this machine cannot take this turn", which is the condition
        # SPEC-C1's forced re-home reads. Named on the error rather than left to be inferred from the
        # status code, because the caller has to be able to tell a box being rebooted from an account
        # being parked from a model being blocked, and write the same word on the row.
        gone_cause = OFFLINE
        if trace is not None and server is not None:
            # Two causes of the same 503, named apart because the fix is different: the machine is
            # down (#32/#33) or its owner's account is parked (#292). A chain whose server row is gone
            # has no id to name, so nothing is recorded.
            owner_active = server.owner_id not in inactive
            gone_cause = OWNER_PARKED if not owner_active else OFFLINE
            # #938: the *note* names the switch (`offline(disabled)`) — a chained turn refused by a
            # machine the operator switched off is the same misleading string #934 read on a fresh
            # request. `cause` above stays one of the three bare names #355's `chain_rehome_reason`
            # documents, so that column's vocabulary is unchanged.
            trace.exclude(server.id, admission_offline_reason(server, owner_active=owner_active))
        raise ChainHolderUnavailable(
            503, "The server that produced this response is currently unavailable",
            "server_error", cause=gone_cause, code="sticky_target_unavailable",
        )
    if not model_is_available(server, state.model):
        # #99: the chain's model was blocked on this server after the chain was created — sticky
        # routing must not serve around the availability control, which means it must not send this
        # turn to *this* machine. Whether the turn goes elsewhere is SPEC-C1's forced case (#355),
        # and the re-home resolves candidates under the same availability rule, so the control binds
        # wherever the turn lands. Named on the error so the row can say which of the three the holder
        # failed for.
        if trace is not None:
            trace.exclude(server.id, AVAILABILITY)
        raise ChainHolderUnavailable(
            404, "The model of this response chain is no longer available on its server",
            "invalid_request_error", cause=AVAILABILITY,
            code="model_not_found", param="model",
        )
    # #150: prefer the persisted row — a synthetic one carries no stored generation defaults,
    # and a sticky turn must see the same defaults as the turn that opened the chain.
    sm = (await db.exec(
        select(ServerModel).where(
            ServerModel.server_id == server.id,
            ServerModel.model_id == state.model,
            ServerModel.deleted_at.is_(None),
        )
    )).first()
    if sm is None:
        sm = ServerModel(server_id=server.id, model_id=state.model, status=ModelStatus.ready)
    if requirements is not None and not requirements.is_empty():
        gaps = requirements.missing(capability_view(sm, protocol))
        if gaps:
            # §6.8 pins a chain to the server holding its state, so there is no other candidate to try:
            # a server that refuses this request's capability must be refused rather than sent an engine
            # request it will reject (#64). The client hears which capability, and the chain stays intact
            # for a turn that does not need it.
            if trace is not None:
                trace.exclude(server.id, f"{CAPABILITY}({','.join(sorted(gaps))})")
            raise capability_denied(state.model, requirements)
    return [Choice(server, state.model, sm)]


# --------------------------------------------------------------------------- dispatch
def _route_label(request: Request) -> str:
    """The template a request was matched to, for a row about a request that never got parsed.

    Starlette puts the matched route in the scope, so this is the declared path with its
    `{parameters}` still in it — `/v1/chat/completions`, `/v1/responses/{response_id}/cancel`. It is
    the same label `_relay` has long used for the reason that it is the only name available and the
    right one anyway: the concrete path is the caller's capability (a response id, a file id), so
    putting it in `model_requested` would turn 10,000 calls into 10,000 rows in the by-model table.
    Falls back to the concrete path only if no route matched, which is a 404 that never reaches here.
    """
    route = request.scope.get("route")
    return getattr(route, "path_format", None) or getattr(route, "path", None) or request.url.path


def _record_body_refusal(request: Request, principal: KeyPrincipal, *, start: float) -> None:
    """One null-server row for a body the router refused to hold (#751).

    The request-side ceiling used to be pure control flow: `_read_body` raised 413, `main.py`'s
    handler rendered the envelope, and nothing recorded that the operator's own bound had fired. The
    answer-side ceiling (`max_response_body_bytes`, #266) has written a row since the day it shipped,
    and `docs/api.md` presents the two caps as one pair. So the same operator could count how often an
    engine's answer outgrew the buffer and could not count how often a client's upload outgrew theirs —
    no Requests-page row, no refusal count, no by-model row, and an oversized-upload client invisible.

    #751's ruling puts the request cap beside the answer cap, and it is a narrow ruling on purpose.
    The ledger's family rule is that a caller-side 4xx writes nothing — `model_not_found` does not
    log (#133), `response_not_found` does not (#670) — because of what #338 measured: one throwaway key
    produced **140,742 rows in one hour** from a loop the router kept refusing, and that hour is still
    24 % of a live fleet's ledger, costing the Analytics page 274 ms per load against 0.1 ms on a quiet
    day. The distinction the maintainer drew is between the caller being wrong about the fleet's
    contents, which is unlimited and cheap to fake, and the router's own memory protection firing,
    which is a fact about this box worth losing otherwise. `queue_full` is the precedent: a router-side
    protection that writes one row per refusal, and the request cap joins that family, not the 4xx
    family. The rejected option was every 4xx class at once, which reopens the storm shape wholesale.

    The shape is the dispatch door's refusal shape and follows the same rulings as
    `_record_sticky_refusal`: `server_id` stays NULL because nothing was routed, so per-server views
    exclude the row while every fleet window and the errors-by-class table include it (#133), and
    `relay_server_id` stays NULL with it because this refusal was not about a machine either — that
    column names the target a chain resolved, and a body refused unread never reached one (#752); `status`
    is the caller's answer, 413, not the ledger's `0` for "nothing came back"; `error_class` is the
    refusal's own `code`, which is the word the client's envelope already carries (#432's rule);
    `auth_source` names keyless traffic rather than leaving it blank (#208), which matters here because
    the keyless cap is the one that fires on the public door. `model_requested` is the route template,
    because the body was refused unread — the model name is genuinely not known, and the endpoint the
    caller addressed is the next truest thing (#66: never a guessed identity). `latency_ms` measures
    what this function spent, which on a chunked upload is the read up to the ceiling: honest, since
    that is the work the cap was there to bound.
    """
    enqueue_log({
        "ts": utcnow(),  # stamped at the refusal, like every other refusal (#155, #133)
        "key_id": principal.key_id, "user_id": principal.user_id, "server_id": None,  # #133
        "auth_source": _logged_auth_source(principal),  # #208: keyless traffic is named, not blank
        "model_requested": _route_label(request),
        "model_resolved": None, "virtual_profile": None,
        "status": 413, "error_class": "request_too_large",
        "latency_ms": int((time.monotonic() - start) * 1000), "ttft_ms": None,
        "key_priority": principal.priority, "request_priority": None,
        "streamed": False,  # the refusal is a JSON envelope on every transport; nothing was streamed
        "client_ip": principal.client_ip, "queue_wait_ms": None,
        "pin_state": None, "model_status": None,
    })


def _body_too_large(limit: int, *, anonymous: bool) -> OpenAIAPIError:
    """The refusal for a body over the ceiling that applies to *this* request.

    The two doors say different things on purpose (#208). A keyless caller is told the limit is the
    keyless one, because presenting a credential really does lift it; without that the answer reads
    like a hard ceiling on the model and the client gives up. The shape stays OpenAI's
    (`invalid_request_error`, `request_too_large`, 413) — the Anthropic door maps to the same code
    and status (§7), so both doors say the same thing in their own envelope. The cap is phrased by
    `errors.fmt_cap`, the same formatter the realtime frame refusal uses (#271), so the two surfaces
    cannot drift apart again.
    """
    cap = fmt_cap(limit)
    if anonymous:
        return OpenAIAPIError(
            413, f"Request body exceeds the {cap} limit for requests without a client key",
            "invalid_request_error", code="request_too_large",
        )
    return OpenAIAPIError(
        413, f"Request body exceeds the {cap} limit",
        "invalid_request_error", code="request_too_large",
    )


def _body_limit(principal: KeyPrincipal) -> tuple[int, bool]:
    """(byte ceiling, whether the keyless cap is what set it) for this request.

    Taking the smaller of the two is what makes the public door never looser than the credentialed
    one, whatever an operator sets (`anonymous_max_request_body_bytes` can be raised past
    `max_request_body_bytes` and simply stops mattering there). The second half is honesty about the
    message: a keyless caller is only told "the keyless limit" when that cap is the one it hit, so a
    request refused by the general ceiling does not claim a tighter door than it was refused at.

    Read per request, so a Settings edit applies to the next one without a restart.
    """
    general = get_settings().max_request_body_bytes
    if principal.is_anonymous:
        keyless = get_settings().anonymous_max_request_body_bytes
        if keyless < general:
            return keyless, True
    return general, False


async def _read_body(request: Request, principal: KeyPrincipal) -> bytes:
    """Read the request body with the size cap enforced *before* buffering it (§7): an
    oversized Content-Length is refused outright instead of being pulled into memory. The
    chunked-transfer case (no Content-Length) is caught by the post-read check.

    The limit is the caller's, not a constant (#208): a request admitted with no credential is
    held to the tighter of the two caps, and the refusal is raised here — before eligibility,
    queue admission and any engine call — so an oversized keyless body costs the fleet nothing.

    Both refusals write a row before they raise (#751), so the ceiling the operator set is a thing
    they can count. Every `/v1` route that takes a body reads it through this one function — the chat,
    completions, embeddings, responses and compaction doors, the capability endpoints (images, audio,
    moderations), the Anthropic door and its token-count route, and the Responses-API state relay's
    *cancel* (#258) — which is why one call here is the whole surface. The realtime socket's per-frame
    refusal stays a rowless refusal: it fires inside a session that is already logged, and a client can
    produce it without limit per frame, which is the shape #338 says not to write.
    """
    start = time.monotonic()
    limit, by_keyless_cap = _body_limit(principal)
    announced = request.headers.get("content-length")
    if announced and announced.isdigit() and int(announced) > limit:
        _record_body_refusal(request, principal, start=start)
        raise _body_too_large(limit, anonymous=by_keyless_cap)
    raw = await request.body()
    if len(raw) > limit:
        _record_body_refusal(request, principal, start=start)
        raise _body_too_large(limit, anonymous=by_keyless_cap)
    return raw


# --------------------------------------------------------------------------- count_tokens estimate
def _estimate_input_tokens(payload: dict) -> int:
    """Documented heuristic for count_tokens when no engine serves the route (§9):
    ``max(1, ceil(chars / 4))`` over the compact JSON serialization of the parts that really
    consume context — ``system``, ``messages`` (tool results included), and the ``tools``
    schemas. Enough for a context-budget UI, never billed data."""
    chars = 0
    for key in ("system", "messages", "tools"):
        value = payload.get(key)
        if value is not None:
            chars += len(json.dumps(value, separators=(",", ":")))
    return max(1, (chars + 3) // 4)


def _record_estimate(ctx: _Ctx, resolved: str | None, latency_ms: int) -> None:
    """The estimate's RequestLog row (§9, #66): a completed 200 with every token column
    NULL — a router-side estimate must not pollute usage/cost analytics. The failed engine
    attempts each already left their own gap row behind: `unsupported_endpoint` for a real
    404/405/406/501, or #231's `unsupported_error_body` for a 200 whose body was an error.

    #617 gives this row `error_class = router_estimate`. It used to carry no class, which made it the
    only row satisfying #614's definition of *served* (`status < 400` **and** no class) with no engine
    behind it: the digest's `totals.served` and the denominators of `warm_ready_rate` and `pin_hit_rate`
    counted a router-side answer as an engine's, so the fleet half of one report disagreed with its own
    per-machine half by exactly the number of estimates — the shape #614 exists to erase. The class is
    the repo's pattern for a row that is neither a success nor a fault (#334's `prewarm_load`, #231's
    `unsupported_error_body`), and unlike #334's it stays in the traffic aggregates: a client made this
    request, was answered, and waited, so this is a request that happened. It is out of the fault
    columns only, and stays visible in the errors-by-class listing and on the Requests page under this
    name. See `models.py` for the ruling and `monitor/analytics.py` for the predicates."""
    enqueue_log({
        "ts": utcnow(),
        "key_id": ctx.principal.key_id, "user_id": ctx.principal.user_id, "server_id": None,
        "auth_source": _logged_auth_source(ctx.principal),  # #208: keyless traffic is named, not blank
        "model_requested": ctx.requested, "model_resolved": resolved,
        "virtual_profile": ctx.virtual_profile,
        "status": 200, "error_class": ROUTER_ESTIMATE, "latency_ms": latency_ms, "ttft_ms": None,
        "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None,
        "key_priority": ctx.principal.priority,
        "request_priority": _logged_request_priority(ctx.principal, ctx.request_priority),
        "streamed": False, "client_ip": ctx.principal.client_ip,
        "queue_wait_ms": ctx.queue_wait_ms,
        # Carried like the queue wait above: the attempts that failed before this estimate ran may have
        # passed the warm gate, and that wait happened on this request. A router-side estimate has no
        # gate of its own, so an attempt that never reached one leaves this NULL (#66).
        "warm_gate_ms": ctx.warm_gate_ms,
        "conversation_id": ctx.conversation_id, "conv_turn_no": ctx.conv_turn_no,
        "conv_prefix_blocks": ctx.conv_prefix_blocks, "conv_chain_chars": ctx.conv_chain_chars,
        # #514: an estimate row carries the verdict too, because the request named a parent and that
        # is a fact about the conversation the estimate is for (#133's "the row the decision is read
        # for" discipline).
        "conv_parent_verdict": ctx.conv_parent_verdict,
    })


def _patience_refusal(stream: bool, head_timeout_s: float | None, *, direct: bool = False) -> OpenAIAPIError:
    """The caller's answer when every candidate ended on the router's own wait running out.

    504, because a wait ran out: that is already what this API's 504 means (`queue_timeout` is the
    queue's half of the same fact), and the code is the same word the ledger writes in
    `error_class`, so the client, the Analytics errors-by-class table and the request log name one
    condition with one name. The 502 `upstream_error` beside it stays what it was — a candidate that
    could not be reached at all, or an answer that began and stopped — because the two have different
    remedies, and a client that cannot tell them apart retries the wrong thing.

    One class, two windows, and four sentences (#613's ruling: same fact, two wordings). The window
    is `tunnel_head_timeout_s` on a tunneled server and `upstream_read_timeout` on one the router
    dials directly; the fact is the same — the engine was reached and had not begun its answer — so
    the remedy wording differs only because the remedies do. A hint must name the knob that actually
    applies to the request it is refusing: a longer `upstream_read_timeout` is not "raise the tunnel
    head timeout", and #432's discipline of not deciding what the caller's machine meant holds the
    naming to the window the router itself measured.

    `head_timeout_s` is the window that expired on the attempt that failed, carried on the exception
    rather than read off the setting when the answer is rendered: the setting is runtime-editable, and
    since #529 it reaches a live transport only when that server's client is rebuilt, so the setting
    and the window the caller's request was actually held to can legitimately disagree. The number a
    caller is told has to be the one their own request was held to. The tunnel carries its window on
    `TunnelHeadTimeout` and names it; a direct read timeout carries none, so `direct=True` sends the
    sentence **without** a number — an unnamed window is honest where a wrong one would not be, and
    naming the knob still tells the operator which wait to lengthen.

    Within each mode, two messages, because the two requests mean different things by the same
    window. A non-streaming request is answered in one piece, so the window ending says the answer did
    not fit inside it, and the remedies are a streamed request or a longer window. A streaming
    request's head rides with its first token, so silence there means the engine took the request and
    produced nothing: busy, or wedged.
    """
    if direct:
        if stream:
            return OpenAIAPIError(
                504, "No server sent any data after accepting this request; its engine may be busy "
                     "or wedged. The wait closed on the router's upstream read timeout",
                "server_error", code=UPSTREAM_TIMEOUT,
            )
        return OpenAIAPIError(
            504, "No server began its answer within the router's upstream read timeout. The engine "
                 "was reached and had not begun, so this is an answer that did not fit the window "
                 "rather than a machine that failed: retry as a streamed request, or raise the "
                 "upstream read timeout",
            "server_error", code=UPSTREAM_TIMEOUT,
        )
    waited = f"{head_timeout_s:g}"
    if stream:
        return OpenAIAPIError(
            504, f"No server sent any data within {waited} seconds of accepting this request; "
                 "its engine may be busy or wedged",
            "server_error", code=UPSTREAM_TIMEOUT,
        )
    return OpenAIAPIError(
        504, f"No server began its answer within {waited} seconds. A non-streamed request over a "
             "tunnel is answered in one piece, so this is an answer that did not fit the window "
             "rather than a machine that failed: retry as a streamed request, or raise the tunnel "
             "head timeout",
        "server_error", code=UPSTREAM_TIMEOUT,
    )


def _trip_refusal(retry_after_s: int) -> OpenAIAPIError:
    """#1111: the fast refusal for a request whose every candidate is inside its engine trip.

    Uses the same 503 `model_unavailable` shape #32 gives an offline/backoff-only model, with the
    remaining trip window as `Retry-After`: the breaker's backoff is the retry hint, and the first
    request after expiry is the re-test.
    """
    seconds = max(1, int(retry_after_s))
    return OpenAIAPIError(
        503, "The model's server is temporarily unavailable; retry later",
        "server_error", code="model_unavailable", param="model",
        headers={"Retry-After": str(seconds)},
    )


def _transport_failure_error(exc: httpx.HTTPError | None) -> OpenAIAPIError:
    """The caller's answer when a candidate could not be reached, or was reached and would not answer.

    Interpolating the transport exception was the obvious thing to write, and it produced three different
    refusals under one name. `httpx.ConnectError` says "All connection attempts failed" — the only case
    where the transport had something a caller could not already infer from a 502. `httpx.ReadTimeout`
    says nothing: its `str()` is empty, so the message was the literal `Upstream request failed: `, a 502
    whose text stopped at a colon. And the tunnel transport's failures do have content — `tunnel failed
    for server 12: …` — which is a machine the caller has no business seeing: #206 ruled that a shared
    machine's failures are not disclosed through a caller's refusal, and #432 stopped quoting that sentence
    on the head-timeout path this function sits beside.

    So each branch names the **kind** of failure, because that is the whole of what a caller can act on,
    and no branch quotes the transport. No number is quoted either: the windows are runtime-editable, and
    since #529 a live transport carries the value its server's client was built with rather than whatever
    the page says now, so the rule #432 wrote for the head timeout — the figure a caller is told is the
    one their own request was held to — cannot be met here without carrying the window on every transport
    failure, and an unnamed window is honest where a wrong one would not be.

    Since #613 the one failure this function used to speak for and no longer does is a read timeout
    taken **before** any of the engine's bytes arrived: that wait is the same fact the tunnel's head
    timeout is, and the walk answers it above with `504 upstream_timeout`. What still arrives here is
    a reached engine's answer that began and stopped, an unreachable engine, and the single-target
    Responses state door (§6.8), which has no candidate walk to prove which wait expired and so names
    the kind and nothing more.
    """
    if exc is None:
        # Defensive, not a measured path: every caller reaches this from a dispatch that recorded an
        # attempt, so there is a transport fact to name. Naming none of them honestly beats inventing one.
        said = "no server answered this request"
    elif isinstance(exc, httpx.ReadTimeout):
        # A read window that closed on a server the router dials directly, after its answer began —
        # the wait that ran out **before** any bytes arrived is the same fact the tunnel's head
        # timeout is and is answered `504 upstream_timeout` above, never here (#613). The Responses
        # state door (§6.8) still arrives with its first-byte wait: it has no walk, so it cannot
        # prove which wait expired, and naming the kind without blaming anyone is what it can say.
        said = "the engine did not answer within the router's upstream read window"
    elif isinstance(exc, httpx.ConnectTimeout):  # `TunnelHeadTimeout` derives from this and is answered earlier
        said = "the engine could not be reached within the router's connect window"
    elif isinstance(exc, httpx.PoolTimeout):
        said = "the router had no upstream connection free for this request"
    elif isinstance(exc, httpx.TimeoutException):
        said = "the request ran out the router's patience with its upstream"
    elif isinstance(exc, httpx.ConnectError):
        said = "the engine could not be reached"
    else:  # a link that broke mid-exchange: `RemoteProtocolError`, `ReadError`, and the tunnel's own `ConnectError`
        said = "the connection to the engine failed"
    return OpenAIAPIError(502, f"Upstream request failed: {said}", "upstream_error",
                          code="upstream_error")


async def _handle(request: Request, principal: KeyPrincipal, db: AsyncSession, path: str) -> Response:
    # #616 option A (ruling 23139): one ceiling over this request's whole life in the router, taken at
    # the door. Everything below spends from it — the queue's wait, the residency hold, each candidate's
    # wait for its response head — so the sum #616 measured has a bound: `queue_wait_timeout_s` plus
    # `tunnel_head_timeout_s` plus #104's pause plus a second head wait was about twenty minutes with
    # nothing bounding it, and that sum is what `request_timeout_s` now caps.
    #
    # Read per request, like every other runtime setting here, so a Settings edit applies to the next
    # request and never changes the ceiling one already in flight is held to. Taken before the body is
    # read, because "the whole life of a request" is the ruling's scope and a caller streaming a large
    # upload is inside it; what it does not do is refuse anything for being slow on its own — the ceiling
    # is consulted only at a wait, so a 400 on a malformed body stays a 400 however long the body took.
    # And it never cuts an answer: the clamp below bounds the wait for a response **head** (#432's
    # reassembly half is explicitly out of this ruling, and its usage accounting is why).
    patience = RequestPatience.started_now(get_settings().request_timeout_s)
    endpoint = _ENDPOINTS[path]
    wire = wire_for(endpoint.protocol)  # #192 Seam B: per-protocol wire knowledge (proxy.wire)
    engine_path = wire.upstream_path(path)  # a pass-through pair: identical to the client path
    raw_body = await _read_body(request, principal)
    # The client's content-type decides the body kind, so a JSON body posted to a
    # multipart-capable endpoint (some engines accept base64 images that way) still works;
    # only when it says nothing do we fall back to what the endpoint is declared to take.
    content_type = request.headers.get("content-type", "")
    if "multipart/form-data" in content_type:
        is_multipart = True
    elif "application/json" in content_type:
        is_multipart = False
    else:
        is_multipart = endpoint.multipart

    payload: dict | None = None
    conv: ConvIdentity | None = None
    raw_requested: str | None = None
    if is_multipart:
        requested = multipart.form_model(raw_body)
        raw_requested = requested
        if requested is not None:
            # #981 A: normalise a leading slash once, before conversation identity and the pin
            # lookup (#439), and remember the body spelling so the wire still rewrites the model.
            requested = await normalise_requested_model(db, principal, requested, endpoint.protocol)
        stream = False  # upload endpoints do not stream
    else:
        try:
            parsed = json.loads(raw_body) if raw_body else {}
        except json.JSONDecodeError as exc:
            raise OpenAIAPIError(400, "Request body is not valid JSON", "invalid_request_error") from exc
        if not isinstance(parsed, dict):
            raise OpenAIAPIError(400, "Request body must be a JSON object", "invalid_request_error")
        payload = parsed
        model = payload.get("model")
        requested = model if isinstance(model, str) and model else None
        raw_requested = requested
        if requested is not None:
            # #981 A: normalise a leading slash once, before conversation identity and the pin
            # lookup below (#439); the wire still gets `raw_requested` so the engine body is
            # rewritten from `/model` to the resolved concrete id.
            requested = await normalise_requested_model(db, principal, requested, endpoint.protocol)
        stream = bool(payload.get("stream"))
        # #165 Phase 1: conversation identity telemetry, computed from the client's own
        # `messages` right here — before any later body rewrite (#150 stored defaults, the
        # resolved-model swap, #159 stream_options injection) would pollute the fingerprint.
        # Bucketed on `requested`, the model/profile name the client itself sent. Instrument
        # only: dispatch never consults it, and a failure here can never fail the request.
        # Keyless traffic is not instrumented (#208): the identity is keyed on the key, and every
        # anonymous stranger hitting one model would merge into a single "conversation" whose turn
        # counts and residency numbers describe nobody's actual chat.
        # #690 adds the second half of that exclusion: an endpoint whose request is a single shot is
        # not a conversation either, whatever its body happens to contain. Skipping the lookup here is
        # how the speech and image routes stay out of the residency holds — every consumer of `conv`
        # below already treats None as "nothing to defend".
        if (get_settings().conv_telemetry_enabled and not principal.is_anonymous
                and endpoint.conversation_turn):
            # #514: read the conversation out of whichever wire shape it arrived in. `messages` is
            # canonicalized exactly as before, so every existing identity witness is untouched; `input`
            # is read only on the surface that defines it as conversation input, because that is the
            # surface `previous_response_id` belongs to — without it a chain's first link had no
            # identity for its children to be resolved against, and on any other surface `input` means
            # something else.
            chain = chain_from_body(payload, conversation_surface=path in RESPONSES_FAMILY)
            if chain is not None:
                try:
                    conv = conversation_registry.lookup(principal.key_id, requested, chain)
                except Exception:  # telemetry must never break a request
                    conv = None

    if requested is None and endpoint.requires_model:
        raise OpenAIAPIError(
            400, "Missing 'model' form field" if is_multipart else "Missing 'model' field",
            "invalid_request_error", param="model",
        )
    # §2 (docs/anthropic.md) thin validation (#163 Phase 4): only the endpoint's required
    # fields must be present — values are not interpreted, the rest of the envelope is
    # forwarded to the engine exactly as sent.
    if payload is not None:
        for field in endpoint.required_fields:
            if payload.get(field) is None:
                raise OpenAIAPIError(
                    400, f"Missing '{field}' field", "invalid_request_error", param=field,
                )

    # #64: what this request needs of the model, read from its door and its body before any later
    # rewrite (stored defaults, the resolved-model swap) changes it. It gates candidacy — a server
    # that declares `false` is not a candidate, one that stayed silent only ranks last — and it is
    # why a capability refusal here is the router's own answer instead of an engine's opaque 4xx.
    requirements = requirements_for(endpoint.protocol, path, payload)

    request_priority = parse_request_priority(request.headers.get("x-priority"))
    if principal.is_anonymous:
        # #208: a keyless client cannot raise itself. The header is dropped, so candidate scoring
        # sees the neutral weight, and `priority_rank` answers the keyless tier for a principal
        # with no key priority — a claimed `high` changes nothing anywhere in the router.
        request_priority = KeyPriority.medium
    rank = priority_rank(principal.priority, request_priority)

    # STICKY (§6.8) for the Responses API; otherwise resolve + filter + order.
    prev_id = payload.get("previous_response_id") if payload is not None else None
    logged_model = requested or path  # a capability endpoint has no model to name
    profile = None
    choices: list[Choice] | None = None
    pinned_id: int | None = None
    sticky_route = False
    # #355: the chain shadow for this turn, taken on the sticky branch below and carried to `_Ctx`
    # because the branch runs before `_Ctx` exists. None on every non-chained request, and on a
    # chained one when the switch is off or the body cannot be classified — "not evaluated", which
    # is never read as "this chain could not move" (#66).
    chain_verdict: ChainShadow | None = None
    # #327: set when eligibility ruled every candidate out on `/v1/messages/count_tokens`, where §9's
    # estimate is the answer instead of the exclusion's 404. Declared here, beside the other walk inputs,
    # because the sticky branch below never resolves candidates and the answer check after `_Ctx` reads it
    # on every path.
    count_estimate = False
    # A previous_response_id whose chain was built on a different model (or a different named
    # server) than the client now requests: honor the model choice and drop the chain.
    ignore_prev = False
    # #355: set on the one path that re-homes a chain, so the row can name the machine it left.
    chain_rehome: ChainRehome | None = None
    # #341: the hosts admission rules out on the way to this request, with the rule behind each one.
    # Created here — before eligibility has looked at anything — so a refusal raised on the sticky
    # branch, on resolution, or later in the walk can all render the same note. Nothing writes it on
    # a request that reaches an engine: that request was served by a host that was not excluded.
    trace = AdmissionTrace()

    # #514 (#476's ruling: "Should `previous_response_id` feed conversation identity? Yes: a supplied
    # parent counts as evidence"). The parent is read here, once, before either branch below decides
    # what to do with it as a *route* — so the identity half does not depend on whether the route half
    # honoured it, which is the distinction #476's ruling is made of. A body that names a parent the
    # router has no record of still reaches this line, and still only ever becomes `unseen` on the row.
    parent_state = await sticky.lookup(db, str(prev_id)) if prev_id else None
    identity = resolve_identity(
        conv,
        sticky.parent_evidence(parent_state, principal_key_id=principal.key_id,
                               anonymous=principal.is_anonymous),
        named_parent=bool(prev_id))

    if path in RESPONSES_FAMILY and prev_id:
        state = parent_state
        if state is None:
            raise OpenAIAPIError(
                400, "Unknown previous_response_id", "invalid_request_error",
                code="previous_response_id_not_found", param="previous_response_id",
            )
        if await _chain_matches(db, principal, requested, state):
            # The one candidate this branch hard-routes to, named here rather than re-derived from
            # `choices` below. `choices` is declared optional because the non-chained path fills it in
            # later; this branch is the one where the call already succeeded, and the local is what says
            # so to a reader and to the type checker without a cast (#422).
            sticky_choice: Choice | None = None
            try:
                choices = await _sticky_choices(db, state, principal, requirements,
                                                endpoint.protocol, trace=trace)
                sticky_choice = choices[0]  # `_sticky_choices` returns exactly the holder
            except OpenAIAPIError as exc:
                reason = _chain_rehome_forced(payload, exc, requested)
                if reason is None:
                    if exc.status >= 500 or exc.code == "capability_not_supported":
                        # Either the chain's own server went offline (`sticky_target_unavailable`,
                        # 503) or it refuses this request's capability (#64, 400). Both are
                        # out-of-queue refusals the router answered before any engine attempt: one
                        # null-server row, with the chain's model as `model_resolved` (#133).
                        #
                        # #355's shadow rides this row because it is the row the ruling is read for: the
                        # machine holding the conversation cannot take the turn, so the alternate
                        # question — what does this body carry, and could anyone else have started it —
                        # is exactly what a reader wants next. The holder is by definition not startable
                        # here, so `startable_now=False` is not an assumption but the refusal's own
                        # meaning, and the alternates are read live rather than from a stale projection.
                        _record_refusal(
                            principal, logged_model, None, status=exc.status,
                            error_class=exc.code or "server_error", model_resolved=state.model,
                            request_priority=request_priority, identity=identity, streamed=stream,
                            admission_note=_admission_note_of(trace),
                            chain_shadow=await _shadow_chain(
                                db, principal, payload, state.model, endpoint.protocol,
                                server_id=state.server_id, startable_now=False,
                                requirements=requirements),
                        )
                    raise
                # SPEC-C1's forced re-home (#355): the machine holding this chain's prefix cannot take
                # the turn and the body carries the conversation, so the turn continues cold elsewhere
                # rather than being refused. Nothing is chosen here — `choices` stays None and the
                # ordinary eligibility-and-scoring path below picks the machine, which is the whole
                # point of "a hint, not a hard route". `ignore_prev` drops the id from what is forwarded:
                # the new engine never produced it, and sending it would only earn a rejection.
                chain_rehome = ChainRehome(state.server_id, reason)
                ignore_prev = True
            if sticky_choice is not None:
                sticky_route = True
                # #355: the same three facts on the row of a chain turn that was *not* refused, taken
                # before the walk costs anything, and priced from the body in hand rather than from
                # `conv_chain_chars` — the conversation registry reads `messages`, which a
                # `/v1/responses` body does not have, so a chained turn has never had a chain size.
                chain_verdict = await _shadow_chain(
                    db, principal, payload, sticky_choice.model, endpoint.protocol,
                    server_id=sticky_choice.server.id,
                    startable_now=_can_start_now(sticky_choice.server, sticky_choice.sm,
                                                  sticky_choice.model),
                    requirements=requirements)
            else:
                # The re-homed turn's three facts are read against the machine it **left**, not the one
                # it lands on: `alt_startable`/`alt_count` are the alternates that made the re-home
                # possible, and `chain_replay_cost_ms` is what the cold prefix on the new machine costs.
                # Same call and same `startable_now=False` the refusal path makes, because the holder's
                # inability is the reason either answer was asked.
                chain_verdict = await _shadow_chain(
                    db, principal, payload, state.model, endpoint.protocol,
                    server_id=state.server_id, startable_now=False, requirements=requirements)
        else:
            ignore_prev = True

    if choices is None:
        cands: list[tuple[Server, ServerModel]] | None = None
        # #327: eligibility answers a request whose every host has proven this surface absent, before any
        # slot is taken. On the count-tokens path that answer must not be the client's answer, so it is
        # caught below and turned into §9's estimate instead — see `count_estimate`.
        if requested is not None:
            try:
                cands, profile = await resolve_candidates_full(
                    db, principal, requested, protocol=endpoint.protocol, requirements=requirements,
                    engine_path=engine_path, client_path=path, trace=trace)
            except OpenAIAPIError as exc:
                if path == _COUNT_TOKENS and payload is not None and exc.code == "endpoint_not_supported":
                    # §9: when every candidate that could serve this model has no count route, the
                    # context-budget UI gets a router-computed number marked as estimated, not a 404 it
                    # cannot use. #311 kept that answer on its own because it passed such candidates over
                    # inside the walk, where the estimate is written; eligibility raises before the walk
                    # now (#327), so the same answer is taken here rather than being preempted by the
                    # exclusion's refusal. Nothing is paid for it — no slot, no engine round trip — and the
                    # row is the estimate row the post-walk branch would have written.
                    count_estimate = True
                elif not endpoint.fanout:
                    # 5xx refusals are out-of-queue rows (#133); #64's capability refusal is too —
                    # the router answered before any engine attempt, and `server_id` stays NULL
                    # because the refusal is the router's decision, not any server's failure.
                    if exc.status >= 500 or exc.code == "capability_not_supported":
                        # `model_unavailable` (503): the model is cached on a server the
                        # principal may use, but none is live. The profile a successful
                        # pick would have produced is unobtainable here, so the profile
                        # name (when the client named one) rides in `model_requested` and
                        # `virtual_profile` stays NULL (#133). Fanout endpoints swallow
                        # this error and keep routing on capability candidates — no row.
                        _record_refusal(
                            principal, logged_model, None, status=exc.status,
                            error_class=exc.code or "server_error",
                            request_priority=request_priority, identity=identity, streamed=stream,
                            admission_note=_admission_note_of(trace),
                            # #355: a turn that had already been re-homed off its holder is refused here
                            # for a fleet-wide reason, and the row has to say both halves — that it left
                            # a machine that could not serve it, and that nothing else could start the
                            # model either. Both are NULL on a request that never named a parent, and
                            # remain so on the widened #633 trigger: that read needs the ordered
                            # candidate list before it can name a holder, so it runs after this row. A
                            # fleet-wide refusal on a prefix-hash conversation is a row with no chain
                            # figure, not one that measured nothing and said so with a zero (#66).
                            chain_shadow=chain_verdict, chain_rehome=chain_rehome,
                        )
                    raise
        if cands is None and not count_estimate:
            # No model to route on (moderations, or a moderation model this router does not
            # list): route on the endpoint instead, and leave `model` untouched in the body.
            try:
                cands = await _capability_candidates(db, principal, engine_path, trace)
            except OpenAIAPIError as exc:
                # The same §9 rule as above, for a count request that names no model: the answer is
                # the router's estimate whichever way the fleet was ruled out.
                if path == _COUNT_TOKENS and payload is not None and exc.code == "endpoint_not_supported":
                    count_estimate = True
                else:
                    raise
            else:
                profile = requested = None
        if cands is not None:
            choices, pinned_id = await _order_choices(
                cands, profile, request_priority, logged_model,
                requirements, endpoint.protocol,
                # #868: the pin is read on the identity this request's row will carry, so the affinity a
                # caller gets is the one its own conversation wrote — and a turn that resolved to no
                # conversation reads nothing, rather than falling back to its credential's.
                conversation_id=identity.conversation_id)

    # #633 option A: the widened trigger. The ruling arms #355's instrument on the conversation traffic
    # this fleet actually has, so a turn identified by its own prefix hash records the same three facts
    # a declared chain does — see `_shadow_chain_for_conversation` for which machine counts as its
    # holder, and `routing/chain_shadow.ChainShadow` for what changes in how these rows are read.
    #
    # Three conditions, and each one is the trigger rather than a preference. `chain_verdict is None`:
    # a turn whose declared chain was already read keeps that answer, because one row carries one chain
    # verdict and the declared one is about a chain its caller vouched for. `conv is not None`: this is
    # the *identity* trigger, so it inherits the identity instrument's scope whole — keyless traffic
    # (#208) and the single-shot speech and image routes (#690) stay out, which is why the widened
    # population is "every keyed conversation turn", not "every request". `choices` non-empty: with no
    # candidate there is no holder to name and no list to read alternates off, and the refusals that
    # walk never reached already log their own reason.
    #
    # Synchronous, and asking nothing of the database or an engine: the reading is a body classification
    # plus the same in-memory `startability` reads `_prefer_startable` makes unwrapped a few lines below,
    # which is what lets it ride a path this busy with no second eligibility query — and why it needs no
    # fault catch of its own. It adds no way this request can fail that the candidate walk does not
    # already have, which is the discipline #783 exists for: a NULL must mean "not evaluated", and here
    # it can only mean the switch is off or neither classifier reads this body (#66).
    if chain_verdict is None and conv is not None and choices:
        chain_verdict = _shadow_chain_for_conversation(payload, choices=choices,
                                                       pinned_id=pinned_id)

    ctx = _Ctx(principal=principal, requested=logged_model, request_priority=request_priority,
               virtual_profile=logged_model if profile is not None else None, path=path,
               engine_path=engine_path,
               pinned_id=pinned_id, sticky=sticky_route,
               # #514: the resolved identity, not the raw fingerprint — the row names the conversation
               # the caller meant, and `conv_parent_verdict` says what the named parent decided about
               # it. `conv_fingerprint_id` is the registry's own answer, which is the only one the
               # residency planner is ever shown.
               conversation_id=identity.conversation_id, conv_turn_no=identity.turn_no,
               conv_prefix_blocks=identity.prefix_blocks, conv_chain_chars=identity.chain_chars,
               conv_parent_verdict=identity.parent_verdict,
               conv_fingerprint_id=conv.conversation_id if conv else None,
               trace=trace,
               chain_shadow=chain_verdict, chain_rehome=chain_rehome)
    if count_estimate:
        # §9's answer for a fleet with no count route, taken before the walk because #327 excludes those
        # hosts at eligibility: the number is the router's own estimate and is marked as such, and the row
        # is the estimate row the post-walk branch would have written — `model_resolved` NULL (nothing
        # resolved), latency 0 (nothing dialled, nothing waited), every token column NULL so an estimate
        # cannot pollute usage or cost analytics (#66).
        _record_estimate(ctx, None, 0)
        return JSONResponse({"input_tokens": _estimate_input_tokens(payload),
                             "estimated": True}, status_code=200)
    headers = _forward_headers(request)

    # Two retry rules, split by what the engine answered (#233). A route-absent answer (404/405/406/501)
    # is an engine saying "I don't mount that route" — one round trip, no compute, nothing streamed — so
    # the walk keeps going down the candidate list until something answers or the list is exhausted.
    # That is what used to break: two LM Studio hosts with no speech route spent the whole two-attempt
    # budget and a third host that implements it, ranked third, was never tried. A genuine fault is the
    # expensive class (a connection timeout, or GPU work already spent before the 500), so faults keep
    # first candidate + one failover: with the fleet down, walking every server on every client request
    # turns one outage into a retry storm. Retries still happen only before any bytes are streamed, so
    # widening the route-absent walk cannot double-serve a response.
    # #314: the walk order. A candidate that can start the request immediately is tried before
    # one that could only queue it, so a saturated warm server no longer holds the request while
    # an idle resident peer sits unused. Ordering inside each group is unchanged, so the pin, the
    # profile strategy and the score ranking all still decide *between* comparable machines.
    choices = _prefer_startable(choices, engine_path)

    # #535's ruling (comment 27380): a conversation whose prefix is resident on a machine that can begin
    # this turn now is aimed at that machine, so the walk does not spend the turn rebuilding bytes the
    # machine already holds. It reorders inside the group above and nothing else — no candidate is added,
    # dropped or held back, and a machine with waiters on it is not startable, so this cannot place a
    # request in front of anyone (#122). #922 (comment 29350) adds the second range: when no candidate can
    # begin now the caller waits anyway, so the aim ranks home first among the queue-only group and the
    # wait is spent behind that machine's own prefix. `_aim_resident_claim` holds the rules that keep it a
    # steering signal rather than a second pin.
    choices = _aim_resident_claim(choices, engine_path, conv, pinned_id)

    # #340: did this caller ask for the machine, or for whatever can answer? That distinction is the
    # only route by which a lied-200 can reach the router on a non-count route — #327/#330 exclude a
    # host whose route is proven absent for everyone except the caller who named it — and it is what
    # decides whether such an answer is marked in the ledger. Computed once, from the client's own
    # string and the servers about to be dispatched to, rather than threaded out of eligibility.
    caller_named = _caller_named_server(requested, profile, choices)

    # #352: the pin-displacement shadow, once per request here rather than per candidate inside the
    # walk — a failover that tries a second machine must not arm the flip window and then read its
    # own `cooldown` on the next attempt of the same request. Reads the order §5 just built — #314's
    # two groups, with #535's claim-aim applied inside the startable one — and asks
    # the pinned machine the same startability question that order was built from, and writes only
    # the verdict onto the context the recorders already read.
    _shadow_displacement(ctx, choices, engine_path, rank)

    # #475: the start-now / wait-for-warm shadow, asked of the same order §5 just built. #314's rule
    # answers "can this machine begin the request now" and never asks "what does beginning here cost", so
    # this is the missing half of that same decision written down rather than changed: which machine with
    # the model already resident was passed over, how long it was projected to free up, and what the
    # machine chosen instead is expected to pay rebuilding this client's prompt. Records only, and it
    # reads the order as the walk will use it — #535's aim included, so a machine the aim kept is not
    # recorded as a pass-over the router did not make.
    _shadow_warm_wait(ctx, choices, engine_path)

    # #315: the machines this request may be served on, read once from the candidate list §4 built and
    # recorded on the waiter when it queues. Eligibility has already applied the hard rules — a
    # `previous_response_id` turn and a `<server>/` prefix each yield one candidate — so the set *is*
    # the waiter's allowed-server rule, and a pin is deliberately not subtracted from it: §6.4's pin is
    # a preference, and a shared backlog that treated a preference as an exclusion would measure a queue
    # the router does not have. Recorded per request rather than re-derived per candidate because the
    # walk may hop (#314) while the request's own eligibility does not change.
    allowed_ids = frozenset(c.server.id for c in choices)

    # #395: the request's database work ends here. Everything below this line is the walk — a queue
    # wait bounded by `queue_wait_timeout_s` (600 s since #409, deliberately a backstop rather than
    # a patience the caller is expected to reach), then an engine hop that lasts as
    # long as the model takes to answer, plus the whole stream. Under `NullPool` an idle session is
    # not free: it is a live SQLite connection and its aiosqlite thread, held for all of that, which
    # is #183's lesson read on the proxy side — a connection checked out across a network hop.
    # Committing here ends the transaction the eligibility reads opened and gives the connection
    # back for the duration of the hop. Two facts make that safe, both measured rather than assumed:
    # the rows the walk still carries — `choices`, and through them `ch.server` / `ch.sm` — stay
    # readable after the commit because the session factory uses `expire_on_commit=False`; and the
    # dependency's own teardown commit afterwards costs no new connection at all. Nothing below
    # touches `db`; if a future path did, SQLAlchemy would simply begin a new transaction, so the
    # seam degrades to today's behaviour rather than to an error.
    #
    # This is also the precondition for swapping `NullPool` for a bounded pool (#395's own step,
    # measured at +26 % throughput): one session checked out per in-flight request would make any
    # pool size below the router's own concurrency a deadlock.
    await db.commit()

    attempts = 0  # expensive attempts only — a route-absent answer never spends this (#233)
    last_error: httpx.HTTPError | None = None
    # Whether `last_error` is a read timeout the engine raised **before its response began** —
    # #613's fact, and the terminal refusal below needs it because the two read timeouts of one
    # direct connection are different facts: silence before the first byte is the same wait the
    # tunnel's head timeout is, a stall after it is an answer that stopped, and only the first of
    # those is answered as `upstream_timeout` and charged to nobody.
    last_error_read_before_head = False
    last_failure: tuple[int, dict[str, str], bytes, str] | None = None
    missing_endpoint = False
    # Both of these are assigned inside the candidate loop, and the loop can skip every candidate
    # without dispatching anything (#233's gap memory does exactly that, before the slot is grabbed).
    # The exits below then need a value, so they are initialized with the walk's other accumulators.
    # Nothing dispatched means nothing resolved: an estimate row records `model_resolved` as NULL
    # rather than inventing one (#66). And a walk with no attempt has no attempt clock, so the
    # dispatch phase is its honest latency — any queue wait is logged separately on `queue_wait_ms`.
    resolved: str | None = None
    start = time.monotonic()
    # #233: candidates skipped because this process already knows they have no such route. If nothing
    # else answered, the honest reply is still `endpoint_not_supported`, not a transport failure.
    gap_skipped = False
    # #311's pass-over used to live here. Since #327 a host the origin proved unable to answer this
    # surface is never a candidate at all — `eligibility.candidates_for_model` drops it before the walk —
    # so there is nothing to accumulate and nothing to name in the refusal below.
    # #312: candidates remembered as unable to load this model (#312's load-failure memory). The
    # names go in the log line at the refusal, not in the refusal itself — #206 withholds a foreign
    # shared server's load state, and this is that state. `load_failed_retry` is the longest window
    # left among them, which is what makes that refusal's `Retry-After` a real number.
    load_failed_servers: list[str] = []
    load_failed_retry = 0
    # #333: candidates the model-thrash cooldown passed over because serving this request would mean
    # evicting a model that machine holds. Same vocabulary as the two above and for the same reason:
    # #206 withholds a foreign shared server's load state, and "it is being kept on its current
    # model" is that state, so the names ride the log line at the refusal. `swap_cooldown_retry` is
    # the longest hold left among them — the soonest a caller could get a swap.
    swap_cooldown_servers: list[str] = []
    swap_cooldown_reasons: set[str] = set()
    swap_cooldown_retry = 0
    # #1111: candidates hard-excluded because their dispatch-path engine trip is open. Unlike the
    # swap/load skips above these are not attempted at all, sole candidate included.
    tripped_servers: list[str] = []
    tripped_retry_after: int | None = None
    tripped_model: str | None = None
    # #344: the eviction verdict of the **first** candidate the shadow asked, kept for the refusal the
    # walk raises when every candidate was held on its model. The walk order is the router's own
    # preference order (#314 put a startable machine first), so the swap worth most making is the one
    # the refusal should report, not the last machine the loop happened to reach.
    evict_note: EvictionDecision | None = None
    # #381: the same for the lease read — the first candidate's answer kept for the all-candidates
    # refusal below, because when every machine is being kept on the model it holds, the caller's 503
    # should say which model the rule keeps, whom that delays and for how long, on the machine the
    # router preferred rather than on the last one the loop reached.
    lease_note: lease.LeaseDecision | None = None
    # #103: candidates held out by the warm-handoff gate (probe cooldown / load-timeout).
    # If nothing else answers, the client gets one honest 503 model_warming rather than
    # an engine 500 it would misread as a broken request.
    warm_skipped = False
    warm_retry_after = 0
    # #247: candidates whose stored engine credential this router cannot read. They are skipped,
    # not retried, and if nothing else answers the client is told which server is misconfigured.
    unreadable_servers: list[str] = []
    # #314: candidates refused admission because their queue was full. A full queue costs nothing
    # (no slot, no wait), so the walk moves on; if nothing else answers, the refusal below says
    # that every candidate was full — it does not name them, because #206 withholds a shared
    # server's load from the caller.
    queue_full_skipped: list[str] = []
    # #362: the drain estimate each full candidate offered, so the refusal below can repeat a number
    # the router actually measured on those machines instead of the `1` it used to invent. Names stay
    # private (#206); a hint is a duration, which says nothing about which server is loaded.
    # Each entry keeps its provenance (`measured`) with it, because #548 rules that a candidate the
    # router has never measured does not get to set the wait: `fleet_drain_retry_after` takes the soonest
    # of the measured ones and answers the floor only when nothing was measured at all.
    queue_full_hints: list[tuple[int, bool]] = []
    # #642: which depth bound spoke at each candidate that refused admission. Both bounds answer the
    # caller's one `queue_full` code, so the walk has to remember the difference itself: the terminal
    # refusal below repeats the soonest hint it saw, and #642 rules that a refusal raised by the
    # caller's own share publishes no hint at all. Collecting a fleet-drain number for a per-key refusal
    # is exactly the defect at the raise site, repeated one level up.
    queue_full_bounds: list[str] = []
    # #322: #169's disconnect watch continues **over the attempt**, not only through the queue, so a
    # caller that hangs up stops holding its slot and its engine's time instead of running on to
    # `upstream_read_timeout` — #321 measured 93 % of one machine's engine time going to clients who
    # had already gone. Read per request, like the queued switch, so a Settings edit takes effect on
    # the next request. `None` is the third state #322 item 9 names — nothing to poll behind the
    # attempt, e.g. a router-authored load — and it is never read as a disconnect.
    inflight_check = (request.is_disconnected
                      if get_settings().cancel_inflight_on_disconnect else None)

    async def failover_pause() -> None:
        # #104: a transparent retry must not hammer an engine that is mid-swap or wedged.
        # A short pause before the next candidate keeps failover gentle on a struggling
        # fleet and spaces out the retry window; it is only paid when a next candidate
        # attempt will actually run.
        backoff = get_settings().failover_backoff_s
        if backoff > 0 and attempts < _MAX_ATTEMPTS and attempts < len(choices):
            # #616: the pause is part of the sum the ceiling bounds, and it is the one wait that would
            # otherwise be paid *after* a caller's patience had run out — on the way to a candidate the
            # loop-top check below is about to refuse. Clamped rather than skipped, so a caller with half
            # the pause left still gets the failover it was promised, and one with none left gets told
            # now instead of a quarter-second from now.
            await asyncio.sleep(max(0.0, patience.window_s(backoff)))

    for walk_i, ch in enumerate(choices):
        if attempts >= _MAX_ATTEMPTS:
            break
        # #616 option A: no patience left means no candidate is started, because a candidate started past
        # the ceiling is a caller hung up on a moment later and an engine paid for both. This is the only
        # place the ceiling ends a request **between** candidates, and it is where the ruling's promise
        # that failover is not shortened is kept honest: the walk stops only when the sum is spent, never
        # to save a candidate's window. The row is a null-server refusal (#133), like the queue's own
        # terminal refusals, because the decision is the router's; an attempt row here would name a
        # machine for a wait it was never asked to make. `queue_wait_ms` stays NULL for the same reason —
        # the previous candidate's wait is already on its own row, and a sum belongs to no one window.
        if patience.spent():
            trace.exclude(ch.server.id, REQUEST_TIMEOUT)  # #341: the candidate this walk stopped at
            _record_refusal(
                ctx.principal, ctx.requested, ctx.virtual_profile, status=504,
                error_class="request_timeout",
                model_resolved=ch.model if requested is not None else None,
                request_priority=ctx.request_priority, streamed=stream, identity=identity,
                admission_note=_admission_note_of(ctx.trace),
            )
            log.warning("request_patience_spent", server_id=ch.server.id, server=ch.server.name,
                        model=ch.model, ceiling_s=patience.ceiling_s, where="between_candidates",
                        overdrawn_s=round(max(0.0, -patience.left_s()), 3), attempts=attempts,
                        key_id=ctx.principal.key_id)
            raise patience.refusal()
        # #1111: a tripped server gets no dispatch attempt, even when it is the only candidate. The
        # trip's deadline expiry is the re-test; a successful probe clears it too. The exclusion is
        # recorded in the admission note so the fast refusal says which machine the breaker held out.
        reach = metrics_registry.peek(ch.server.id)
        if reach is not None and reach.engine_tripped():
            remaining = max(1, math.ceil(reach.trip_remaining_s()))
            if tripped_retry_after is None or remaining < tripped_retry_after:
                tripped_retry_after = remaining
            if tripped_model is None:
                tripped_model = ch.model if requested is not None else None
            tripped_servers.append(ch.server.name)
            trace.exclude(ch.server.id, TRIPPED)
            log.info("engine_trip_skip", server_id=ch.server.id, server=ch.server.name,
                     model=ch.model, retry_after_s=remaining)
            continue
        # #344: the eviction verdict belongs to *this* candidate's machine, so a previous candidate's
        # answer is cleared before anything here rules this one out. A candidate the shadow never
        # asked keeps all five NULL rather than inheriting a neighbour's verdict (#66).
        ctx.shadow_evict_verdict = None
        ctx.shadow_evict_model = None
        ctx.shadow_evict_cost_ms = None
        ctx.shadow_evict_saved_ms = None
        ctx.shadow_evict_waiters = None
        # #381: the lease verdict is about *this* candidate's machine too — which model it keeps, whom
        # that delays, and how long it has been rotating — so a previous candidate's answer is cleared
        # here as well, and a candidate the shadow never asked keeps all six NULL rather than inheriting
        # a neighbour's verdict (#66).
        ctx.shadow_lease_verdict = None
        ctx.shadow_lease_owner = None
        ctx.shadow_lease_hold_ms = None
        ctx.shadow_lease_wait_ms = None
        ctx.shadow_lease_waiters = None
        ctx.shadow_lease_age_ms = None
        # #315: the shared-backlog verdict belongs to the slot this candidate waited on, so a previous
        # candidate's answer is cleared here too — a hop (#314) or a skip must not carry one machine's
        # queue verdict onto the next machine's row (#66).
        ctx.backlog_shadow = None
        # #1102: the flip predicate belongs to this candidate's machine and model, so a skipped or
        # hopped candidate cannot lend its answer to the next server's row (#66).
        ctx.router_flip = None
        # #531: the residency answer is a fact about the machine that serves, and the acting gate is asked
        # per candidate, so a previous candidate's answer is cleared here like the verdicts above (#66).
        # #439's hold ceiling is read back off the two wait columns when the fleet award re-asks (#531,
        # split into one column per ask by #532's Q1 ruling), so an inherited figure would also spend a
        # ceiling the caller never paid. A candidate that paid a hold and then hopped (#314) leaves the next
        # machine's row NULL rather than wearing a hold that machine was never asked about; the wait the
        # caller spent is still in `latency_ms`.
        ctx.residency_wait_ms = None
        ctx.residency_reask_wait_ms = None
        ctx.residency_saved_ms = None
        ctx.residency_declined_by = None
        ctx.residency_wait_bound = None
        ctx.residency_pair_waiters = None
        # #532: the two machine ids above are answers about specific machines, so they are cleared with
        # the verdicts they belong to. A row that inherits a passed-over candidate's id would name a box
        # this request never queued against (#66).
        ctx.residency_asked_server_id = None
        ctx.residency_reask_server_id = None
        if route_gaps.has(ch.server.id, engine_path):
            # #233: this engine has already answered "no such route" for this path, and the answer is
            # remembered in memory. Skipping it before the slot is grabbed costs no queue time, no
            # engine round trip and no requestlog row, and leaves the fault budget for servers that
            # could answer. Nothing ages it out (#233, maintainer's decision): the engine verdict being
            # re-derived is what drops it — with a different family or version, or because an operator
            # pressed Refresh models — so a steady server keeps the answer and keeps not asking.
            gap_skipped = True
            trace.exclude(ch.server.id, GAP_MEMORY)  # #341: ruled out by remembered memory (#233)
            continue
        resolved = ch.model if requested is not None else None
        # #312: this machine already failed to load this model, and the failure is remembered for
        # `warm_cooldown_s`. Skipped before the slot like a #233 gap: a load that
        # cannot happen must not be attempted by every request queued behind the first one, so this
        # costs no queue time, no warm-up probe and no attempt row. The router's own current fact
        # about residency outranks the memory — a model proven resident on this row loaded somehow,
        # so the remembered failure is stale and goes rather than refusing a machine that can serve.
        if resolved is not None and warmth.load_failed(ch.server.id, resolved):
            if ch.sm is not None and ch.sm.status == ModelStatus.ready:
                warmth.forget_load_failure(ch.server.id, resolved)
            else:
                load_failed_servers.append(ch.server.name)
                trace.exclude(ch.server.id, LOAD_FAILED)  # #341: which machine, and why not asked
                load_failed_retry = max(
                    load_failed_retry, warmth.load_failure_retry_after(ch.server.id, resolved)
                )
                log.info("load_failure_skip", server_id=ch.server.id, server=ch.server.name,
                         model=resolved, retry_after_s=load_failed_retry)
                continue
        # #333: serving this request here would mean evicting a model this machine holds, and either
        # the ping-pong cooldown or the swap-rate cap says not yet. Skipped before the slot like the
        # memory above and for the same reason: a swap that the router can show will not be worth it
        # must not be paid by every request that arrives while it is a bad idea. Costs no queue time,
        # no warm-up probe, no engine round trip and no attempt row; the refusal below is what the
        # caller gets, and it carries the rest of the hold. The guard itself decides whether this
        # machine can swap at all (#333 scope 4), so nothing here needs to know about the flag.
        if resolved is not None:
            swap_reason, swap_hold = warmth.swap_guard_holds(ch.server, resolved)
            # #344's shadow, asked here rather than below the slot grab: the guard above is the exact
            # moment the router decides whether to evict this machine's resident model, and a verdict
            # gathered only after the slot would be missing for every candidate the guard skips — the
            # candidates whose refusal is the evidence #344 needs. Records only: the walk order, the
            # slot and the dispatch below are untouched by what this writes.
            if get_settings().model_evict_shadow_enabled:
                evicted = _shadow_eviction(ctx, ch.server, resolved, swap_reason)
                if evicted is not None and evict_note is None:
                    evict_note = evicted
            # #381 Phase 1, asked at the same instant and for the same reason: this is where the router
            # decides whether the machine changes hands, so it is where the lease rule's answer exists.
            # Its own switch, because it is a different question from #344's and a reader may want one
            # without the other. Records only — the walk order, the slot and the dispatch below are
            # untouched by what it writes, which is the whole point of the phase.
            if get_settings().lease_shadow_enabled:
                held = _shadow_lease(ctx, ch.server, resolved, swap_reason)
                if held is not None and lease_note is None:
                    lease_note = held
            if swap_reason and swap_reason != warmth.QUIET_REASON:
                # #381's ruling (comment 27428): the rotation cooldown has always deferred this machine
                # on clocks alone. Where the switch is on, #475's trade is priced first, and when
                # waiting on this machine comes out cheaper than rebuilding the prompt elsewhere the
                # candidate is **kept** and the request is admitted to its queue below — the same shape
                # #400 ruled for the quiet period immediately after, so the caller pays `queue_wait_ms`,
                # is parked by `acquire_slot` while the hold runs, and is handed the slot by the
                # dispatcher when it lapses. Nothing is counted in the refusal accumulators and the
                # machine is not excluded from #341's trace, because it was not declined: this can only
                # make a hold admit where it used to refuse, never hold a machine longer, and the grace
                # window the guard already weighed is untouched. Off — the shipped default — or when the
                # trade cannot be priced, the defer below is exactly what it has always been.
                priced = (_warm_wait_for_hold(ctx, ch.server, swap_hold)
                          if get_settings().warm_wait_enforce_enabled else None)
                if priced is not None and priced.verdict == warm_wait.VERDICT_WAIT_CHEAPER:
                    log.info("model_swap_warm_wait_queue", server_id=ch.server.id,
                             server=ch.server.name, model=resolved, reason=swap_reason,
                             wait_ms=priced.wait_ms, cost_ms=priced.cost_ms)
                else:
                    warmth.note_swap_refusal(ch.server.id)
                    swap_cooldown_servers.append(ch.server.name)
                    trace.exclude(ch.server.id, SWAP_COOLDOWN)  # #341: a hold, not a fault (#333)
                    swap_cooldown_reasons.add(swap_reason)
                    swap_cooldown_retry = max(swap_cooldown_retry, swap_hold)
                    log.info("model_swap_cooldown_skip", server_id=ch.server.id, server=ch.server.name,
                             model=resolved, reason=swap_reason, retry_after_s=swap_hold)
                    continue
            if swap_reason:
                # #400: the quiet period. Deliberately **not** a pass-over — the candidate is kept and
                # the request is admitted to this machine's queue below, where `acquire_slot` finds the
                # slot declined and parks it, and the dispatcher hands it over when the deadline passes.
                # So the caller pays `queue_wait_ms` and is answered `504 queue_timeout` only if it waits
                # past `queue_wait_timeout_s`, exactly like any other busy-server wait — never 503 for
                # this reason. That is the ruling on #400: *"eviction waits out a quiet period, it is not
                # a refusal"*. Nothing is counted in the refusal accumulators below and no machine is
                # excluded from the trace, because the candidate was not declined.
                log.info("model_swap_quiet_queue", server_id=ch.server.id, server=ch.server.name,
                         model=resolved, retry_after_s=swap_hold)
        # The bytes to send, built from *this* candidate: its engine model id, its model row's #150
        # defaults, whether its engine type is one #159's usage injection has seen accept, and whether its
        # #434 lever is on. Each of those is a fact about the machine being asked, so the lever is resolved
        # here rather than once per request: two servers behind one model can disagree about streaming.
        # Extracted into `_forward_body_for` because SPEC-Q1 (#497) can hand the request to a different
        # machine than the one this iteration queued on, and that machine needs the same rules re-applied.
        lever_on = not stream and payload is not None and stream_upstream_for(ch.server, path)
        forward_body, inject_usage = _forward_body_for(ch, resolved, raw_requested, raw_body, payload,
                                                       endpoint, path, stream, ignore_prev, lever_on,
                                                       profile)

        # #165 Phase 2b: the residency decision evaluated at this dispatch boundary — would
        # letting this request onto the pair interrupt a conversation whose cached prefix is
        # expensive to rebuild, and what holding it would have cost and saved? Evaluation only:
        # the answer rides on the log row and never delays or reorders anything here. A planner
        # fault must not affect routing, same discipline as the Phase-1 instrument.
        if conv is not None and ch.model is not None and get_settings().conv_shadow_enabled:
            try:
                shadow = residency_planner.decide(ch.server.id, ch.model, conv)
            except Exception as exc:  # shadow telemetry is never allowed to break a request
                # #783: the fault left the four shadow columns NULL, which is also how "the shadow was
                # off" reads, so nobody counting them can tell a fault for a switched-off instrument.
                # Logged, and the request still proceeds untouched.
                log.warning("residency_planner_failed", stage="shadow", server_id=ch.server.id,
                            server=ch.server.name, model=ch.model, error=type(exc).__name__)
                shadow = None
            if shadow is not None:
                ctx.shadow_conv_eligible = shadow.eligible
                ctx.shadow_hold_ms = shadow.hold_ms
                ctx.shadow_saved_ms = shadow.saved_ms
                ctx.shadow_interrupt_id = shadow.interrupt_id
                # #532's Q2 ruling: name the machine those four describe. This is the box the candidate walk
                # queued against, so on a dispatch the fleet award later moves the row carries a hold the
                # shadow would have imposed on a box the request never entered — the same ambiguity this
                # ticket's Q1 ruling removed from the acting half, and now just as countable. It travels
                # with the figures rather than being derived from `server_id`, because this family (unlike
                # #344's and #381's shadows) is not cleared between candidates: where a hopped-over
                # candidate's answer is the one on the row, the id names the box that was actually asked.
                ctx.shadow_residency_server_id = ch.server.id

        # #439 Phase 3: the acting half of the residency rule, and the only point in this walk where
        # the router makes a caller wait for something other than a free slot. Consulted per request,
        # so flipping a server's `residency_enabled` takes effect on the next dispatch with no reload
        # and no cache to invalidate.
        #
        # The wait is paid **while the caller stands in the queue**, not before it joins one. #439 put it
        # in front of `acquire_slot` so a held caller would occupy no engine, and #472 measured what that
        # cost (#473 item 1, SPEC-F2): during the hold the caller was in no queue at all, so the place its
        # rank earned was decided by the instant the hold ended, and it re-entered behind medium traffic it
        # outranks. So `acquire_slot` parks the waiter at `arrival_at` first and then awaits the hold, which
        # keeps what #439 was after and drops what it cost: the caller still occupies no engine through the
        # hold, it is counted in `queued` like any other waiter, and the queue's own patience clock
        # (`queue_wait_timeout_s`) starts when the hold ends rather than being spent on the hold. The depth
        # bounds answer the arrival **before** that first hold is paid (#342, SPEC-R1), so a caller refused
        # for depth never pays seconds it will not use; the re-entry after a fleet award is a second
        # admission, and the bound answers it there (#531). The hold is recorded in the residency wait
        # columns — `residency_wait_ms` for the box this walk asked, `residency_reask_wait_ms` for the box
        # the award granted (#532's split) — and not `queue_wait_ms`, because #211's three windows describe
        # waiting for a slot and this is waiting for a pair. Reading a held request means adding the windows.
        #
        # A planner fault must not affect routing, same discipline as the Phase-1 instrument and the
        # shadow immediately above: on an exception the request proceeds exactly as it would have.
        # #473 item 1 (SPEC-F2): the instant this caller's wait began. It is what a residency stand records as
        # its place in the queue, so the ladder ranks the request by when it asked rather than by when a hold
        # it was made to pay happened to end. Reset per candidate, like every other per-attempt fact on `ctx`
        # (#66: a value from a candidate that was passed over must not ride onto the next one).
        arrival_at = time.monotonic()

        # #624 step 2: set from an answer saying this caller's OWN residency claim on this candidate just
        # expired. It travels to `acquire_slot` below, where it turns the non-blocking slot grab off for this
        # one arrival: the conversation whose run has ended competes for the machine instead of walking back
        # onto the pair ahead of the conversation standing for it. Reset per candidate like `arrival_at` above
        # (#66: a fact from a candidate that was passed over must not ride onto the next one), and rewritten
        # by #531's second ask, because after a fleet award the machine that answered is the machine being
        # queued on.
        claim_expired = False

        def _residency_hold_for(
            asked: Choice, *, arrival_at: float, spent_ms: int = 0, after_award: bool = False,
        ) -> tuple[ResidencyStand | None, Callable[[], Awaitable[None]] | None, bool]:
            """Ask #439's acting gate of `asked`, and return what `acquire_slot` needs to pay it.

            Both returns are None when nothing is owed: residency off on `asked`, a request with no
            conversation identity, an answer that declines the hold, and — since #531 — a caller that has
            already spent its hold ceiling. When a hold IS owed, `stand` is this caller's place in
            `asked`'s queue at `arrival_at` and `hold_wait` is its own await of the hold, which
            `acquire_slot` runs after the entry is parked (#473 item 1).

            The third value is #624 step 2's: did this answer say the caller is no longer this pair's
            resident because its own run ended (`claim-expired`)? It comes back here rather than being read
            off `ctx.residency_declined_by` because it decides an admission, and the row's descriptive
            columns are written by whichever ask answered last — including a hold's release reason (#572),
            which is a different fact about a different question.

            The answer also rides on `ctx`, which is the row's only record that residency was consulted
            about *this machine* at all: NULL means never asked, `0` means asked and owed nothing (#66).
            `after_award` says **which of the row's two residency machines `asked` is** — the box this walk
            queued against, or the box SPEC-Q1's fleet award handed the slot from — and is what decides
            which of `residency_asked_server_id` / `residency_reask_server_id` the answer is written to
            (#532). Naming it matters because the two can be different boxes and the wait column sums
            them, so without it a row cannot say which box its seconds defended. It has nothing to do with
            #441's `_reask` below, which re-evaluates the *same* machine in slices.

            #531 is why the machine is an argument rather than the closure's candidate: SPEC-Q1's fleet
            award (#497) can grant the slot on a machine the walk never asked, and the residency question
            belongs to the machine that serves. `spent_ms` carries what an earlier ask already made this
            caller wait, so #439's ceiling stays one ceiling per request rather than becoming one per ask.
            Both asks are passed the **same** `arrival_at`: a request the award moved and then sent back
            through the queue keeps the place it had, which is what #473's stand exists to protect — a move
            costs it nothing in the line.
            """
            if conv is None or asked.model is None or not asked.server.residency_enabled:
                return None, None, False
            # #439's ceiling is per request, not per ask. A second question about a second machine has to
            # fit inside what is left of it; a caller that has spent it is admitted by #439's own ruling
            # rather than paying a second hold.
            cap_ms = max(0, int(get_settings().conv_residency_hold_cap_s * 1000) - spent_ms)
            if cap_ms <= 0:
                return None, None, False
            stand: ResidencyStand | None = None
            hold_wait: Callable[[], Awaitable[None]] | None = None
            expired = False

            def _pair_waiters() -> int:
                """#446 (SPEC-H1): how many requests are standing for **this machine and this model**,
                other than this one and the conversation that currently holds the pair.

                Asked here rather than inside the planner because the queue is the scheduler's; the
                planner is handed the fact, exactly as it is handed the pin table by `evict_verdict`.

                Both exclusions matter and neither is a courtesy. The owner's own next turn is not
                somebody being starved by the owner's turn — without this exclusion an agent loop would
                shorten its own claim by queueing behind its own generation, and the mechanism would
                fire against the traffic residency exists to serve. The caller is excluded because
                `pair_waiters` has to be able to answer 0: the ruling's whole purpose for the count is
                telling a hold with a real queue behind it from one without, and counting the asker
                would make every held row at least 1 and the instrument blind.
                """
                sched = scheduler_registry.peek(asked.server.id)
                if sched is None:
                    return 0
                # The id residency itself keeps — `note_dispatch` records `conv.conversation_id`, and
                # the continuation check in `hold_before_dispatch` compares against it. Reading the
                # ledger's resolved id here instead would exclude a conversation the pair has never
                # heard of, and leave the owner counted as a waiter against itself.
                exclude = {conv.conversation_id}
                owner = residency_planner.resident_conv(asked.server.id, asked.model)
                if owner is not None:
                    exclude.add(owner)
                return sched.pair_waiters(asked.model, exclude=frozenset(exclude))

            def _spare_slot() -> bool | None:
                """#896 (SPEC-H1's scope, ruled 2026-12-17): does `asked` have a slot beyond the
                resident's for **this** arrival?

                Handed in for the same reason `pair_waiters` is — `routing/residency.py` does not reach into
                the queue — and re-counted on every re-ask like it, because the event that matters here is a
                slot freeing *during* a wait: SPEC-F2's stand keeps that slot for this caller, and #896 says
                the wait for the pair is what ends when it arrives.

                Three answers, because an instrument may not answer a question it could not ask (#66).
                None means there is no scheduler to ask, and the planner holds as it did before this rule.
                Otherwise it is read off the machine's own `headroom(model)` — capacity, with #98's
                single-model gate folded in so that a box busy on another model reads as a busy box rather
                than as one with a slot to spare, and with #697's unlimited box reporting room because it has
                no ceiling to fill. #103's probe window is deliberately not asked: a model mid-load has no
                warm prefix for a hold to defend, and the arrival queues for that load whichever answer this
                gives.

                **The resident's own slot is not spare, and it is not counted twice.** The ruling's shape is
                *"the resident keeps its slot (its prefix stays warm there) and the arrival occupies a
                different slot"* — so the resident's conversation holds a slot of the machine's capacity for
                as long as its claim stands, generating or not. That is what the second test below does: an
                **idle** machine (the resident finished its turn and is in its think-gap, which is exactly
                when a grace is being spent) has one fewer slot than `max_concurrent`, not `max_concurrent`,
                because the free one is the slot its warm prefix is parked in. A one-slot residency box
                therefore keeps every answer it gave before this rule — the whole of #441, #632, #714, #664
                and #624 is unchanged on such a machine, which is also what the residency suite is written
                against — and the ruling changes a box's answers from two slots up.

                Whether the resident is generating is asked of the queue rather than of the planner, and
                conservatively: any turn running for this model on this machine is treated as the resident's
                occupying a live slot. Guessing the other way would let an idle resident's prefix be pushed
                out by an arrival the ruling never promised anywhere to put, which is #439's whole cost.

                One boundary worth naming: this is the machine's **capacity**, not the queue's turn order. A
                slot that just freed and is reserved for a better-ranked waiter mid-hold (`_stand_head`) still
                reads as room, so such an arrival is not held and then waits on rank — and its row says exactly
                that, `spare-slot` beside a non-zero `queue_wait_ms`. #896 rules what a residency claim covers,
                not who is served first; SPEC-F2's reservation stays the queue's to keep.
                """
                sched = scheduler_registry.peek(asked.server.id)
                if sched is None:
                    return None
                room = sched.headroom(asked.model)
                if room <= 0:
                    return False
                if sched.active_by_model.get(asked.model):
                    return True  # the resident's slot is one of the busy ones, so `room` is beyond it
                return room > 1  # an idle resident still owns its slot; the arrival needs one past that

            try:
                hold = residency_planner.hold_before_dispatch(
                    asked.server.id,
                    asked.model,
                    conv,
                    # The row's own reported context window (#85/#218). A prefix that cannot fit it
                    # has no warm KV to defend, so holding here would spend this caller's wait for a
                    # benefit that physically cannot exist. None stays "the engine said nothing" and
                    # declines nothing.
                    context_length=asked.sm.effective_context_length(),
                    # #446: whose claim this is being contested. Counted again on every re-ask, since
                    # the line behind a pair is not the same line it was 250 ms ago.
                    pair_waiters=_pair_waiters(),
                    # #896 (SPEC-H1's scope): does this machine have a slot for this arrival. Read from the
                    # queue at the same instant as the waiter count and for the same reason: #896 is a rule
                    # about the slots the machine has, and the planner is never handed the queue itself.
                    spare_slot=_spare_slot(),
                    # #569: the two accounts the answer's relations are computed from, both handed in
                    # rather than looked up — `routing/residency.py` reaches into neither the auth layer
                    # nor a Server row, the same discipline `pair_waiters` keeps with the scheduler.
                    # `asked.server.owner_id` is the owner of the machine this question is about, which
                    # is the box the seconds are being spent defending, not the box that will serve.
                    caller_account_id=principal.user_id,
                    asked_owner_id=asked.server.owner_id,
                    # #632 (#570 ¶1): the borrower bound is a **total**, and `spent_ms` is what an earlier
                    # residency ask already made this caller wait — the only case being a request the fleet
                    # award moved and is now asking about a second machine. Handed in rather than read from
                    # the ledger, for the same reason `pair_waiters` is: the planner reaches into neither the
                    # request context nor the database.
                    held_ms=spent_ms,
                )
            except Exception as exc:  # never let a residency decision break a request
                # #783: the catch stays, the silence goes. `hold is None` writes neither residency id,
                # neither decline reason, and no row field, so a fault reads to every consumer as what
                # `routing/residency.py` reserves `None` for — "the question was not asked". On the live
                # fleet that made 7,108 conversation rows on the one residency box indistinguishable from
                # traffic residency never consulted, with nothing in the log to tell the two apart.
                # Naming it is #66's discipline, the same one that produced
                # `fleet_award_residency_unasked`: a NULL a reader cannot explain is a defect on its own.
                # The exception's *message* is not logged — this catches anything, and the type name
                # beside the machine and model is enough to find the line.
                log.warning("residency_planner_failed", stage="hold", server_id=asked.server.id,
                            server=asked.server.name, model=asked.model,
                            ask="re-ask" if after_award else "first", error=type(exc).__name__)
                hold = None
            if hold is not None:
                # #624 step 2: does this answer say the caller's OWN run has ended while another conversation
                # stands for the pair? `expired` starts False, so "never asked" (residency off, no
                # conversation, planner fault) and "asked and still resident" both come back as no, and only
                # this answer can say yes: `claim-expired` is the one reason that means "you are no longer
                # this pair's resident", and it is written for no other population.
                expired = hold.declined_by == HOLD_DECLINED_CLAIM_EXPIRED
                # An answer was given, so the row records that it was — including the wait-free
                # answers (a continuation of the resident, a chain below the floor, the grace or the
                # window already spent), which is how a reader tells "residency consulted, nothing to
                # protect" from "residency never consulted" (#66). `declined_by` names the rule for the
                # ones that had a resident and still let the arrival through, and it records the *first*
                # answer: a release part-way through a wait shows on the row as a shorter figure in that
                # ask's own wait column, the same spent-not-planned discipline the queue's wait follows.
                ctx.residency_declined_by = hold.declined_by
                ctx.residency_saved_ms = hold.saved_ms
                # #572: this assignment is also what keeps a released hold from being mis-read on a row asked
                # twice. If the first hold ended because the award moved the caller elsewhere, that reason is
                # on the row until an ask of the granting box answers — and then that answer is the row's
                # decline, because §11 says the descriptive columns describe the machine that answered last.
                # Rows the award moved onto a box with residency off are never re-asked, so on those the
                # release reason is the row's final verdict, which is exactly the population #572 measured.
                # #532: the answer is written beside the machine it was given about. A request the fleet
                # award moved is asked twice, and since this ticket's Q1 ruling each ask's wait is in the
                # column beside its own id — `residency_wait_ms` with the first, `residency_reask_wait_ms`
                # with the second — so a row says which box its seconds defended rather than summing two
                # boxes into one number. Set wherever an answer was given, so the two ids are NULL on
                # exactly the rows where the residency verdicts are NULL (#66) and the family reads as one
                # fact.
                if after_award:
                    ctx.residency_reask_server_id = asked.server.id
                else:
                    ctx.residency_asked_server_id = asked.server.id
                # #446: how many others were standing for this pair, echoed from the planner's answer so
                # the row's count and the row's bound are facts about the same evaluation. Set even when
                # nothing was owed — a door decline with 4 requests behind it is a different situation
                # from one with none, and "nobody else wanted this machine" is the answer that makes
                # "holding here defended nothing" readable rather than assumed.
                ctx.residency_pair_waiters = hold.pair_waiters
                # #569: whose claim this answer was about, set wherever an answer was given, exactly
                # like the two machine ids above — so the relations are NULL on precisely the rows
                # where residency never answered (#66), and a reader can tell "no holder" from
                # "unknown holder" without consulting any other column.
                ctx.residency_holder_same_account = hold.holder_same_account
                ctx.residency_holder_owns_asked = hold.holder_owns_asked
                ctx.residency_caller_owns_asked = hold.caller_owns_asked
                if hold.wait_ms:
                    # #473 item 1 (SPEC-F2): the caller takes its place in the queue **before** it pays the
                    # hold, and pays the hold while standing there. `ResidencyStand` is what the scheduler's
                    # `_stand_head` reads to keep that place worth having — rank decides the machine's turn,
                    # so a freed slot does not go to lower-ranked traffic while the best-ranked candidate for
                    # it is mid-hold on this machine. Before this, the hold was awaited here and the queue was
                    # joined afterwards, which is how a High caller re-entered behind the medium turns it
                    # outranks (#472's window: 7-11 conversations served on the pair first, on all ten of the
                    # 300 s holds).
                    stand = ResidencyStand(
                        server_id=asked.server.id,
                        arrived_at=arrival_at,
                        # The hold's outer bound from *this* evaluation, which #441 warns is only an outer
                        # bound: it is re-read on every re-ask below, and the dispatcher treats it as a
                        # wake-up rather than a promise.
                        until=time.monotonic() + hold.wait_ms / 1000.0,
                        # The instant the hold is guaranteed to end, whatever the re-asks say: #439 rules a
                        # caller that paid the ceiling is admitted. It is the outer bound on how long a
                        # machine may reserve its next slot for this waiter, and since #531 it is the part
                        # of that ceiling this request has left, not the whole of it. Since #632 it can be
                        # sooner still for one population: where a borrower's warm claim is keeping the
                        # machine's own owner out, #570's ruled total is also a deadline the router
                        # enforces, and a reservation a caller could not be made to pay for is exactly the
                        # stall #165 says a guard must never become. Nothing about the resident's claim
                        # changes — only how long this box may hold its next slot for this waiter.
                        cap_at=time.monotonic() + (
                            cap_ms if hold.borrower_left_ms is None
                            else min(cap_ms, hold.borrower_left_ms)) / 1000.0,
                        # #572: the caller's own wake-up for the one release its re-ask can never see — a
                        # slot granted on another machine. Created here because the caller owns the hold loop
                        # that waits on it, and the scheduler only sets it.
                        wake=asyncio.Event(),
                    )

                    def _reask() -> ResidencyHold | None:
                        # #441: the wait is re-evaluated in slices, so a pair that frees early — the
                        # resident's turn completed, or its grace ran out — releases this caller then,
                        # not when the first figure said. A planner fault answers "claimable", because
                        # a residency error must never become a stalled request.
                        try:
                            answer = residency_planner.hold_before_dispatch(
                                asked.server.id,
                                asked.model,
                                conv,
                                context_length=asked.sm.effective_context_length(),
                                # #446: re-counted every slice. This is where the ruling bites — a pair
                                # that was uncontested when the wait began is not necessarily uncontested
                                # 100 s later, and "while another conversation waits, the claim ends at
                                # the floor or the grace" only holds if the count is live. The caller's
                                # own entry is parked on this machine by now (#473 item 1), which is why
                                # the exclusion is not decorative: without it every held caller would see
                                # itself as contention and shorten its own hold to the floor.
                                pair_waiters=_pair_waiters(),
                                # #896: re-read on every slice, which is where this rule does its work — the
                                # slot that frees during a wait is the moment the wait stops defending
                                # anything, and SPEC-F2's stand means the caller is the one that gets it.
                                spare_slot=_spare_slot(),
                                # #569: the same two accounts on every slice. The relations describe the
                                # claim this evaluation was about, and a slice that re-asks the same box
                                # with no account handed in would answer "unknown" for a fact the first
                                # ask knew — which would put an invented hole in exactly the population
                                # #570's cap has to be sized from.
                                caller_account_id=principal.user_id,
                                asked_owner_id=asked.server.owner_id,
                                # #632: the same cumulative figure on every slice. The planner cannot see
                                # this hold's own elapsed time, so what it prices is the allowance this
                                # caller had when the hold began; the wall-clock check in
                                # `_await_residency_hold` is what ends the wait at the ruled total, and the
                                # slice the planner offers is only ever an outer bound (#441).
                                held_ms=spent_ms,
                            )
                        except Exception:
                            return None
                        if answer is not None and answer.wait_ms and stand is not None:
                            stand.until = time.monotonic() + answer.wait_ms / 1000.0
                        return answer

                    async def _hold_then_open() -> None:
                        # Awaited by `acquire_slot` after the entry is parked, so the caller's queue timeout,
                        # its disconnect poll and its grant all start when the hold ends, not when it began.
                        held = await _await_residency_hold(
                            _reask,
                            cap_ms=cap_ms,
                            # Same switch as the queue's own disconnect polling (#169): a deployment that
                            # does not cancel queued callers on disconnect should not start cancelling
                            # held ones either.
                            disconnect_check=(request.is_disconnected
                                              if get_settings().cancel_queued_on_disconnect else None),
                            stand=stand,
                            # #632 (#570's ruled owner clause): what the planner said is left of the total a
                            # borrower's warm claim may keep this caller out of the machine its own account
                            # owns. Carried from the answer that imposed the wait rather than recomputed
                            # here, so the number that can end this wait and the bound that names it are one
                            # evaluation of one rule. None everywhere the population does not apply — which
                            # is the point: nothing in this path re-derives who owns what.
                            borrower_ms=hold.borrower_left_ms,
                        )
                        # #531: a request the fleet award moved can be asked twice, once of the machine
                        # it queued on and once of the machine that granted. #532's Q1 ruling puts each
                        # wait in the column beside the machine that priced it, so the two asks are no
                        # longer summed into one figure a reader cannot attribute; the caller's total is
                        # still their sum, and `spent_ms` above is computed from both. The descriptive
                        # columns below keep the last answer's rule, which is the one about the machine
                        # that served.
                        if after_award:
                            ctx.residency_reask_wait_ms = (ctx.residency_reask_wait_ms or 0) + held.waited_ms
                        else:
                            ctx.residency_wait_ms = (ctx.residency_wait_ms or 0) + held.waited_ms
                        # #446: which rule bounded this wait, and how many others were standing for the
                        # pair when that was decided. Both come from the last answer that imposed a wait,
                        # so the two describe one evaluation rather than two moments. `bound_by` is what
                        # turns `residency_wait_ms` into a reading: 300 s with `hold-cap` is a pair the
                        # router could not price, 300 s with `grace` is a grace set past the ceiling, and
                        # a short wait whose row also counts waiters is a contested pair, which since #664
                        # the count describes rather than acts on.
                        ctx.residency_wait_bound = held.bound_by
                        ctx.residency_pair_waiters = held.pair_waiters
                        # #569: the holder's relations from the same last wait-bearing answer. Over the
                        # first answer's values, because on a row that actually waited the seconds the
                        # caller paid are the ones that answer #570's question, and those belong to the
                        # evaluation that ended the wait.
                        ctx.residency_holder_same_account = held.holder_same_account
                        ctx.residency_holder_owns_asked = held.holder_owns_asked
                        ctx.residency_caller_owns_asked = held.caller_owns_asked
                        # #473 item 2: the caller's own ceiling ended the hold, so the row says so. It can
                        # never overwrite a first-answer decline, because the planner returns a wait and a
                        # refusal never — every wait-bearing answer passes None for `declined_by` — so on a
                        # row that actually waited this column was empty until now, which is precisely how
                        # #446's question ("did the mechanism have a chance to release, or did the clock
                        # simply run out?") had to be answered by guessing from the wait.
                        if held.ended_by is not None:
                            ctx.residency_declined_by = held.ended_by
                        # Released, or cap-spent — #439 already rules that a caller that paid the ceiling is
                        # admitted. Either way the stand opens, and nothing else would notice: no slot has
                        # been freed, no probe has ended, nobody has arrived, and the waiter is the ladder's
                        # best candidate for a free slot.
                        stand.open = True
                        # #572: when the release was a grant on another machine, the slot existed from the
                        # instant of that grant, so `queue_wait_ms` — measured from `opened_at` below — counts
                        # the wait for the slot from then and not from whenever this loop woke. Otherwise the
                        # two windows double-charge the tail of a hold the award had already ended.
                        stand.opened_at = stand.granted_elsewhere_at or time.monotonic()
                        if held.ended_by == HOLD_DECLINED_AWARD_ELSEWHERE:
                            # The operator's side of the same fact: which box this caller was defending, and
                            # what the released wait cost. The row carries the machine it left for (`server_id`)
                            # and the machine it waited for (`residency_asked_server_id`); this line is what
                            # makes the release greppable while it happens, which is how #572's population was
                            # found in a ledger that could name both boxes but not the release.
                            log.info("residency_hold_released_for_award",
                                     held_server_id=asked.server.id, server=asked.server.name,
                                     model=asked.model, residency_wait_ms=held.waited_ms,
                                     residency_wait_bound=held.bound_by,
                                     residency_pair_waiters=held.pair_waiters)
                        held_by = scheduler_registry.peek(asked.server.id)
                        if held_by is not None:
                            held_by.redispatch()

                    hold_wait = _hold_then_open
                else:
                    # "Asked and owed nothing" goes in the column belonging to **this** ask (#532's Q1
                    # split): a request the award moved is asked twice, and the second ask answering
                    # "nothing owed" must not overwrite the wait the first ask already made it pay — which
                    # is #531's reason, now kept by construction rather than by a test for None. Each
                    # column keeps that test anyway, so a row says NULL ("never asked about this box")
                    # rather than borrowing an answer from the other one (#66).
                    if after_award:
                        if ctx.residency_reask_wait_ms is None:
                            ctx.residency_reask_wait_ms = 0
                    elif ctx.residency_wait_ms is None:
                        ctx.residency_wait_ms = 0
            return stand, hold_wait, expired

        # #439's acting gate, asked of the machine this walk queued against. #531's second question — of
        # the machine that actually granted the slot — happens below, after `acquire_slot`.
        stand, hold_wait, claim_expired = _residency_hold_for(ch, arrival_at=arrival_at)

        try:
            # #531: the acting gate above is asked of the machine this walk queued against, and SPEC-Q1's
            # fleet award (#497) can grant the slot on a machine the walk never asked. The loop below is
            # that correction: a moved request is asked of the machine that granted it, and when the ask
            # owes a hold it gives the slot back and stands in *that* machine's queue instead (#473).
            # `rehome_asks` bounds the correction to **one re-admission per request** — the ruling #532
            # chose — so the path cannot recurse, and what the queue grants the second time is served
            # whatever machine it comes from.
            rehome_asks = 1
            # Waits for a slot are summed rather than replaced: a request the correction put back in the
            # line really did wait twice, and reporting only the last wait would hide up to
            # `queue_wait_timeout_s` of the latency the caller actually paid (#211's windows stay windows
            # on a slot — the residency hold is still booked separately in `residency_wait_ms`).
            slot_wait_ms = 0
            hop = False  # #314: a grant the walk cannot address releases and moves on, as it always did
            while True:
                enqueue_at = time.monotonic()
                slot = await acquire_slot(
                    ch.server, principal.user_id, rank, ch.model,
                    family=_model_family(ch.sm, path, ch.model),  # #154 drain affinity
                    # #169: queued waiters race their client's ASGI disconnect. The check is
                    # transport code, so it is injected here rather than known to the scheduler.
                    disconnect_check=(request.is_disconnected
                                      if get_settings().cancel_queued_on_disconnect else None),
                    # #315: the waiter's allowed-server rule, so the shared-backlog shadow can say what a
                    # single queue would have dispatched to this machine. Read-only: the waiter still queues
                    # here exactly as it did before.
                    allowed=allowed_ids,
                    # #473 item 1 (SPEC-F2): this caller's residency stand and its hold-await, so a held
                    # caller pays the hold with its place in the line already taken. Both None when no hold
                    # was owed, which is every ordinary request and every non-residency server — and, on a
                    # re-admission (#531), the stand the *granting* machine's ask produced.
                    stand=stand, hold_wait=hold_wait,
                    # #342: this credential's own line, and the exception its row names for it, so the queue
                    # can tell one caller's waiting from the fleet's. A keyless caller (#208) arrives with
                    # key_id None and is not bounded — #342 left that case out rather than deciding it.
                    key_id=principal.key_id, waiting_bound=principal.waiting_bound,
                    # #446: this waiter's conversation, on the residency identity (`note_dispatch` keeps the
                    # same one). Nothing in the queue uses it; it is there so `pair_waiters` can tell whose
                    # waiter it is looking at, which is the only fact #446's ruling needs and the queue did
                    # not have.
                    conv_id=conv.conversation_id if conv is not None else None,
                    # #616 option A: this request's own ceiling, handed to the park so the queue half of the
                    # sum is bounded too. The object is absolute, not a duration, so the re-entries this
                    # `while` can make (#497's fleet award, #531's residency re-queue) spend the *same*
                    # deadline rather than each getting a fresh allowance — which is exactly what "one
                    # ceiling over the whole life" rules and what a duration passed per call could not hold.
                    patience=patience,
                    # #624 step 2 (Option A): this arrival's own residency claim on this machine just
                    # expired — its run is over and another conversation is standing for the pair — so it
                    # may not step past that conversation into a free slot. It joins the line, and the ladder
                    # the queue already runs decides, which is what the ruling's "competes like any other"
                    # and "the freed pair goes to the conversation that has waited longest" both mean. False
                    # for every other arrival, so nothing else in this fleet can lose its grab.
                    must_queue=claim_expired,
                    # #876 (SPEC-Q2, ruled 2026-12-19): asked only if the grab below fails — the walk's
                    # answer to "may I join this line", read at the instant of the answer rather than at the
                    # instant the list was ranked. The candidate and its position are bound when the callback
                    # is built, as `_residency_hold_for` binds `asked`, because the question is about the
                    # machine *this* iteration is standing in front of. A re-entry of the `while` above that
                    # owes a residency stand (#531) is not asked at all — `acquire_slot` keeps a caller that
                    # already holds a place in that line — and any other re-entry asks the same machine the
                    # same question again, which is the point of asking at the instant rather than early.
                    # Neither of the other two callers passes this: a realtime session already holds its
                    # slot and a pre-warm is not competing for a turn.
                    startable_elsewhere=lambda _asked=ch, _i=walk_i: _park_is_owed_elsewhere(
                        conv, choices, _i, engine_path, _asked,
                    ),
                )
                # Time waiting for a slot (0 on a non-blocking grab, >0 when queued) (§11). Measured from the
                # instant a residency stand opened when there was one: #211's three windows are windows on a
                # *slot*, and the hold this caller paid is already booked in `residency_wait_ms`. Reading it
                # from the park would double-count the hold, which is the arithmetic #439 kept separate on
                # purpose.
                slot_wait_ms += int(
                    (time.monotonic() - (stand.opened_at if stand is not None else enqueue_at)) * 1000)
                ctx.queue_wait_ms = slot_wait_ms
                # #315: the verdict the dispatcher booked on this waiter while it waited — `same` when one
                # shared backlog would have chosen this request too, otherwise the rule whose removal made
                # the two queues differ. A non-blocking grab carries none: nothing was held up. The last
                # admission's verdict is the one that describes the slot this request holds.
                ctx.backlog_shadow = slot.shadow
                # #513: whose place this wait took, and whose place took it. Read off the slot for the same
                # reason as the verdict above — only the scheduler knows the line, and a request can be both
                # the pusher and the pushed before its wait ends.
                ctx.queue_displacement = slot.displacement
                if slot.server_id == ch.server.id:
                    break
                # SPEC-Q1 (#497): the queue is the fleet's, so the slot that ended this wait may belong to a
                # machine other than the candidate this iteration stepped up to. The slot is the granting
                # machine's capacity, so the request goes there: swap to the `Choice` the walk already
                # ranked — every machine the award can pick is in `allowed_ids`, which is built from
                # `choices` — and rebuild the two things that are per-machine, `resolved` and the forward
                # body. Everything downstream of here (the #103 warm gate, `build_client`, the residency
                # note, the attempt rows and the metrics) then describes the machine that actually serves
                # the request.
                admitted_to = ch.server.id
                moved = next((c for c in choices if c.server.id == slot.server_id), None)
                if moved is None:
                    # Unreachable by construction: the award only selects a waiter whose allowed set holds
                    # this request's candidate ids, and `choices` is that set. Releasing rather than
                    # forwarding is the honest answer to a grant the walk cannot address (#66) — it must not
                    # spend a slot on a machine it cannot name.
                    log.warning("fleet_award_unhomed", granted_server_id=slot.server_id,
                                admitted_to=admitted_to, model=ch.model)
                    slot.release()
                    hop = True
                    break
                ch = moved
                resolved = ch.model if requested is not None else None
                # #434: the lever is re-resolved with the body, for the same reason the model id and the
                # stored defaults are: the machine that holds the slot is the one being asked to stream, and
                # the machine the walk queued on may not be it.
                lever_on = not stream and payload is not None and stream_upstream_for(ch.server, path)
                forward_body, inject_usage = _forward_body_for(ch, resolved, raw_requested, raw_body,
                                                               payload, endpoint, path, stream,
                                                               ignore_prev, lever_on, profile)
                log.info("fleet_award_rehome", admitted_to=admitted_to, granted_server_id=ch.server.id,
                         server=ch.server.name, model=ch.model, queue_wait_ms=ctx.queue_wait_ms)
                # #531: the residency question now has to be asked of *this* machine, because the one the
                # walk asked was `admitted_to` and nothing about its answer describes the pair being
                # entered here. Skipping it was the defect: on the live fleet, every request that reached a
                # residency-enabled box through the award spent that box's warm prefix with
                # `residency_wait_ms` NULL — not `0`, which is "asked and owed nothing", but never asked.
                if rehome_asks <= 0 or conv is None or ch.model is None or not ch.server.residency_enabled:
                    if rehome_asks <= 0 and ch.server.residency_enabled:
                        # The bound is spent, so the second hop serves unasked. Named rather than silent:
                        # this is the residual of the same gap, and a reader counting NULLs needs to be
                        # able to tell "never had a second ask left" from "never had a first one".
                        log.info("fleet_award_residency_unasked", granted_server_id=ch.server.id,
                                 server=ch.server.name, model=ch.model, reason="reask-spent")
                    break
                stand, hold_wait, claim_expired = _residency_hold_for(
                    ch, arrival_at=arrival_at,
                    # #439's ceiling and #632's borrower total are per **request**, not per ask, so they are
                    # charged against everything this caller has already waited — which since #532's split
                    # means both wait columns, not the one the row used to carry alone.
                    spent_ms=(ctx.residency_wait_ms or 0) + (ctx.residency_reask_wait_ms or 0),
                    after_award=True)
                # #624 step 2: `claim_expired` is refreshed here because this answer is about the machine the
                # caller is about to queue on again, and the flag has to describe *that* box. The slot it was
                # just granted is kept even when the answer is `claim-expired`: that grant came out of the
                # queue, so it is the admission the ruling asks for, not the free pass it removes — and the
                # erased claim means the next turn competes, which is where the hand-over is enforced.
                if hold_wait is None:
                    # Asked, and this machine owes nothing: the row now says so instead of staying NULL,
                    # and the slot is kept. Nothing is given back for a hold that was never imposed.
                    break
                rehome_asks -= 1
                log.info("fleet_award_residency_requeue", admitted_to=admitted_to,
                         granted_server_id=ch.server.id, server=ch.server.name, model=ch.model,
                         pair_waiters=ctx.residency_pair_waiters,
                         already_waited_ms=(ctx.residency_wait_ms or 0) + (ctx.residency_reask_wait_ms or 0))
                # The slot goes back before the wait, which is the whole point: the hold is what protects
                # a conversation that is still generating, so holding the capacity through it would spend
                # the engine's turn on a caller that is not dispatching (#439's rule). This is the one path
                # where a wait is paid after a slot has already been granted, so the slot is what is handed
                # back; #473 item 1 moved the wait inside the queue, and `acquire_slot` puts the caller back
                # at its original arrival there, with `_stand_head` keeping that place worth having while
                # the hold is owed. The depth bounds answer this re-entry as they answer any arrival
                # (#531), and a refusal here becomes #314's hop to the next candidate rather than an answer.
                slot.release()
            if hop:
                continue
            # #165 Phase 2b: this request now owns the pair's cache — the next arrival on the
            # pair decides against *it*. Nothing about the grab itself changed.
            if conv is not None and ch.model is not None:
                try:
                    # #569: the account is recorded here, at the moment the pair is taken, because it
                    # is the only moment the fact exists in a keepable form — nothing downstream can
                    # trace a conversation id back to the key that hashed it. Two bounds read it, and
                    # both were ruled to bound a claim rather than to rank a request: #632's cap on how
                    # long another account's warm claim may hold the machine's owner out, and #714's
                    # longer think-gap for the owner's own finished claim. Nothing here reorders a queue
                    # or exempts an owner, which is the half of #570's ruling that still holds.
                    residency_planner.note_dispatch(
                        ch.server.id, ch.model, conv, account_id=principal.user_id,
                    )
                except Exception as exc:  # shadow telemetry is never allowed to break a request
                    # #783: the one fault of this family that changes behaviour rather than a column —
                    # skipping the note means the pair is not recorded as resident, so the conversation's
                    # next turn is asked about a machine that has no resident and is waved through. The
                    # request must still answer; the omission must at least say so.
                    log.warning("residency_planner_failed", stage="note", server_id=ch.server.id,
                                server=ch.server.name, model=ch.model, error=type(exc).__name__)
                    pass
        except StartableElsewhere as spread:
            # #876: this machine could not begin the request, and a candidate still ahead on this walk can.
            # Nothing was spent getting here — no slot, no queue place, no wait — so the walk moves on,
            # which is the whole rule: *"if theres a free machine, a new request should hit it"*.
            #
            # The note reuses #314's `queue_full` rather than adding a code. `admission.py` defines it as
            # "the host was at its cap and its queue", which is exactly what happened here; a second word for
            # the same fact would split one operator question — which box was full when I arrived — across
            # two Analytics groups, and the note exists so a storm of identical admissions collapses into
            # one group. For the same reason the machine lands in #609's `queue_full_skipped_ids` like any
            # other hop: it is the read of *which* machine a served request was stepped past, and #876
            # steps past one. `queue_guard.py`'s SPEC-Q2 pass therefore counts these spreads in its hop rate
            # — correct, and its wording is amended there to say a hop no longer implies a refusal. What
            # stays true is the guard's one hard rule, that a row may not name the machine that served it:
            # a spread leaves the machine it names unserved, because it never took a slot there.
            #
            # `server_id` on the exception is the machine `acquire_slot` was standing in front of, which is
            # the same machine `ch` names on this iteration; both are logged so a reader can tell the two
            # apart from the row, where only the id survives.
            trace.exclude(ch.server.id, QUEUE_FULL)
            log.info("candidate_spread_fall_through", server_id=spread.server_id, server=ch.server.name,
                     model=ch.model, engine_path=engine_path, attempts=attempts,
                     key_id=principal.key_id)
            continue
        except OpenAIAPIError as exc:
            # #642: the two depth bounds answer with one code, and the raise site is the only place that
            # knows which one spoke. Read it once here so both ways this refusal can leave the walk —
            # hopped to the next candidate, or terminal on the last one — carry it to the row.
            depth_bound = exc.bound if isinstance(exc, QueueDepthRefusal) else None
            if exc.code == "queue_full" and len(choices) > 1:
                # #314: a full queue is a hop, not an answer. Nothing was spent — no slot taken,
                # no wait paid — so the walk moves to the next candidate instead of ending the
                # request. Before this, one machine's full queue blocked failover to a peer that
                # could have taken the request, and the caller's only information was that some
                # queue was full.
                #
                # `queue_timeout` deliberately stays terminal, and SPEC-Q3 is the ruling that says why:
                # in #393's one fleet line the waiter has already contested every machine it may run on,
                # so the 504 is a fleet verdict and there is no second line left to join — queueing again
                # elsewhere would double a wait the client may no longer have (docs/routing.md §6).
                # Terminality is the shape of the moved queue, not a leftover from the per-machine heaps
                # it preceded, so nothing here waits on a future reshaping of the queue.
                # `server_offline` and #169's `client_cancelled` are terminal for the same reason
                # they always were — the request has nowhere to go, or nobody is left to answer.
                queue_full_skipped.append(ch.server.name)
                trace.exclude(ch.server.id, QUEUE_FULL)  # #341: every full machine, not one blamed
                if depth_bound is not None:
                    queue_full_bounds.append(depth_bound)
                full_sched = scheduler_registry.peek(ch.server.id)
                # #642: only the fleet bound contributes a hint. A candidate that refused this caller's
                # own share has nothing to drain on its behalf, so a number gathered here would be
                # repeated by the terminal refusal below as though the fleet's line were the wait — the
                # same dishonesty the raise site stopped publishing, one level up.
                #
                # SPEC-R1 (#393 comment 14939): the bound that refused is the fleet's line (or one
                # credential's share of it), never this candidate's own queue — so the depth counted
                # for the hint is `global_queued()`. Reading the candidate's `queued` here answered
                # the floor whenever a caller was refused on a box whose line happened to be empty
                # while 255 waited elsewhere, which is #362's defect wearing the retirement's coat.
                # `queue_full_hint` rather than `queue_full_retry_after`: #548 needs to know whether a
                # candidate's number was measured before it may join the `min` below, so the
                # provenance is collected with the figure instead of being thrown away here.
                if full_sched is not None and depth_bound != QUEUE_BOUND_PER_KEY:
                    queue_full_hints.append(queue_full_hint(
                        full_sched, depth_ahead=scheduler_registry.global_queued()))
                continue
            # queue_timeout (504) / server_offline (503) / client_cancelled
            # (499, #169) is terminal for
            # this request. The refusal *is* the answer, so it gets its own null-server row
            # (#133) — including the queue wait the refusal ended, which no success row
            # would have shown. `server_offline` means the machine this request waited on
            # died or was switched off (#406) mid-wait; the refusal class says so, the null
            # `server_id` keeps it out of
            # that server's failure statistics, which count engine attempts, not admissions.
            # #341: the wait that ended names the machine it waited on and the reason it stopped —
            # backlog timeout, the server dying mid-wait, or the caller hanging up (#169). The row's
            # `server_id` stays NULL (#133): this is the queue's decision, not that server's fault.
            trace.exclude(
                ch.server.id,
                _TERMINAL_REFUSAL_REASONS.get(exc.code or "", exc.code or "server_error"),
            )
            _record_refusal(
                ctx.principal, ctx.requested, ctx.virtual_profile, status=exc.status,
                error_class=exc.code or "server_error",
                model_resolved=ch.model if requested is not None else None,
                request_priority=ctx.request_priority,
                queue_wait_ms=int((time.monotonic() - enqueue_at) * 1000),
                identity=identity, streamed=stream,
                admission_note=_admission_note_of(ctx.trace),
                # #642: which depth bound refused, when this refusal was one of the two. Every other
                # terminal refusal here (`queue_timeout`, `server_offline`, `client_cancelled`) waited,
                # so it was not answered at a depth door and passes None: the column is about the bound
                # that spoke, and no bound spoke on those rows.
                queue_bound=depth_bound,
                # #352: this wait is the thing a flip would have removed, so the verdict about the
                # pinned machine belongs on the row that paid for staying. The two machines can be
                # different — the walk may have waited on a peer while the pin named another — and
                # that is honest rather than confused: `server_id` stays NULL and names nothing,
                # `admission_note` explains the machine this wait ended on, `flip_pinned_server_id`
                # names the machine the client's cache was held on.
                flip_verdict=ctx.flip_verdict, flip_pinned_server_id=ctx.flip_pinned_server_id,
                flip_cost_ms=ctx.flip_cost_ms, flip_outranking=ctx.flip_outranking,
                # #344: this candidate's own eviction verdict — the wait ran out on the machine whose
                # swap question was just asked above, so `ctx` is the right source here rather than the
                # walk's first note: the row says what evicting *this* machine would have saved.
                shadow_evict_verdict=ctx.shadow_evict_verdict,
                shadow_evict_model=ctx.shadow_evict_model,
                shadow_evict_cost_ms=ctx.shadow_evict_cost_ms,
                shadow_evict_saved_ms=ctx.shadow_evict_saved_ms,
                shadow_evict_waiters=ctx.shadow_evict_waiters,
                # #381: this candidate's own lease read, from the same instant as the five above. On a
                # `model_swap_cooldown` refusal it is the substance of the answer: which model the
                # machine is being kept on, how long that hold has left, and how much waiting it buys.
                shadow_lease_verdict=ctx.shadow_lease_verdict,
                shadow_lease_owner=ctx.shadow_lease_owner,
                shadow_lease_hold_ms=ctx.shadow_lease_hold_ms,
                shadow_lease_wait_ms=ctx.shadow_lease_wait_ms,
                shadow_lease_waiters=ctx.shadow_lease_waiters,
                shadow_lease_age_ms=ctx.shadow_lease_age_ms,
                # #315: the verdict rode the error, not the context — this waiter's own place in the
                # queue is a fact the scheduler knows and the walk does not. An ordinary refusal raised
                # before anything was queued (`queue_full`, nothing advertised the model) carries none,
                # which is why the read is on the error rather than on `ctx`.
                backlog_shadow=exc.shadow if isinstance(exc, QueueRefusal) else None,
                # #513: and the same channel again for the same reason. This is the row that ends a wait,
                # so it is the row that says whether the wait included being pushed back to the tail, and
                # by which rank — the livelock the ruling asks to be counted rather than inferred.
                displacement=exc.displacement if isinstance(exc, QueueRefusal) else None,
            )
            raise

        # #1102: capture the flip predicate at dispatch, before any completion can move the server's
        # last used model. Gate-less machines only: with the warm gate on, `warm_gate_ms` is the load
        # window and these columns stay NULL so the two provenances never mix (#211, #66).
        if _router_gate_instrument_applies(ch.server) and resolved is not None:
            prior = last_used_registry.peek(ch.server.id)
            ctx.router_flip = prior is not None and prior != resolved

        start = time.monotonic()
        # #211: this clock is the gate window's start, so a new candidate starts its own window. The
        # gate below either stamps it or never runs, and a candidate dropped before the gate keeps NULL.
        ctx.warm_gate_ms = None

        # Warm-handoff guard (#103): on a single-model server, the first request for a
        # model passes a native load-state read (LM Studio / Ollama publish it) or an
        # internal 1-token probe (opaque engines) — on a JIT engine the probe *is* the
        # load, so only the probe is ever exposed to the swap window, never client
        # traffic. A candidate that fails the gate is skipped like any other failure.
        if (
            ch.server.single_model_mode
            and payload is not None
            and resolved is not None
            and path in _WARM_GATE_PATHS
        ):
            gate_engine_path = "/v1/messages" if path == _COUNT_TOKENS else engine_path
            warm_ok, warm_reason = await warmth.ensure_warm(
                ch.server,
                resolved,
                # §9: a count does no inference and never loads a JIT model — so on a
                # count_tokens request the gate warms via the Messages generation route and
                # the counted request follows once the model is actually resident.
                gate_engine_path,
                _warm_probe_body(gate_engine_path, resolved),
                endpoint.protocol,  # #163: the probe speaks the same wire as the request
            )
            # #211: the gate's own wait, stamped while `start` still reads from the slot grant. Both
            # outcomes carry it — a gate that dropped this candidate held the slot just as long, and its
            # failure row is where the cost of a warming engine becomes visible per attempt. The attempt
            # clock is reset below, so a load never inflates latency, EWMA metrics, or the instant-failure
            # signature (#103 Tier 3).
            ctx.warm_gate_ms = int((time.monotonic() - start) * 1000)
            if not warm_ok:
                if warm_reason == "key_unreadable":
                    # #247: not a warmth verdict — this router cannot read the server's stored
                    # credential, so the probe never touched the engine. Record it as that server's
                    # fault and leave it out of the warming story below, which would tell the
                    # client to retry when the fault is config.
                    _record_failure(ctx, ch, resolved, 500, "decrypt_failed", start)
                    slot.release()
                    attempts += 1  # a slot was taken and this server is faulty: it spends the budget
                    unreadable_servers.append(ch.server.name)
                    continue
                warm_skipped = True
                # #341: held out by the warm gate (#103) — loading, or its probe just failed. The
                # refusal below is `model_warming`, and this is the machine the caller should wait on.
                trace.exclude(ch.server.id, WARMING)
                warm_retry_after = max(
                    warm_retry_after, warmth.retry_after(ch.server.id, resolved, warm_reason)
                )
                if warm_reason in _WARM_GATE_WAITS and await request.is_disconnected():
                    # #404: #361's read sat inside the `probe_failed` branch, so the gate's two other
                    # waits — `loading_timeout` (up to `warm_wait_timeout_s`) and `probe_busy` (up to
                    # `warm_probe_wait_s`) — ended the same way #361's finding did: a caller that hung up
                    # mid-wait left a `503 model_warming` null-server refusal behind, which tells the
                    # operator a model is warming when nothing reached an engine, and names no machine
                    # for the admission capacity that wait cost. The read is now on the **wait**, not on
                    # the verdict: same class, same `server_id`, same real `warm_gate_ms`, same place out
                    # of `_faults`. `cooldown` is excluded by `_WARM_GATE_WAITS` because it spent no time
                    # at all, and there is nothing for a caller to have abandoned.
                    #
                    # What this does *not* change is the memory `loading_timeout` leaves behind:
                    # `warmth.record_load_failure` still runs, inside `ensure_warm`, before the verdict
                    # comes back, so the machine-and-model pair is still passed over for every other
                    # caller for `warm_cooldown_s` even when the caller that waited is gone. Whether that
                    # memory should be a different fact when the wait ended in a hang-up is a policy
                    # question with more than one defensible answer, and it is #602's, not this commit's.
                    _record_abandon(ctx, ch, resolved, start)
                elif warm_reason == "probe_failed":
                    # The probe touched the engine and failed: record the attempt as it
                    # happened. Cooldown/timeout skips left no engine attempt at all — no
                    # attempt row either; the refusal the client gets instead gets the
                    # null-server row at the `model_warming` raise below (#133).
                    #
                    # #361: unless its caller has already gone. This wait is the one long
                    # await #322's attempt watch does not cover — the gate runs after the slot
                    # grant and before the engine call — so a client that hung up during it used
                    # to leave a 502 charged to a machine that was only warming (2080ti row
                    # 585664: `warm_gate_ms` 180 052, the caller gone 60 s earlier). Reading the
                    # disconnect here writes the caller's own class instead, keeping `server_id`
                    # and this attempt's real `warm_gate_ms` — the admission capacity that
                    # departed caller cost — and keeps it out of the fault aggregates. It is a
                    # one-line read, not a cancellation: **the wait still runs to its own bound**,
                    # because #360 holds the question of whether the gate should hand the slot
                    # back, and that answer is not this commit's to pre-empt. Nor is it governed
                    # by `cancel_inflight_on_disconnect`: that switch decides whether #322's
                    # watch *acts*, not which class a row gets, and turning it off must not make
                    # the ledger blame an innocent engine again.
                    if await request.is_disconnected():
                        _record_abandon(ctx, ch, resolved, start)
                    else:
                        _record_failure(ctx, ch, resolved, 502, "warm_probe_failed", start)
                slot.release()
                attempts += 1  # the gate held this candidate out after taking a slot (#103)
                continue
            # The gate can spend seconds carrying the engine through a load. From here on
            # the attempt clock measures the engine request itself — EWMA latency, row
            # latency, and the instant-failure demotion signature (#103 Tier 3) must not
            # be inflated by a wait we did on the engine's behalf (like queue wait, which
            # starts this clock after acquire_slot).
            start = time.monotonic()

        # Reading the credential is part of building a client, so an unreadable one fails here
        # rather than mid-request (#247). Retrying this server cannot help — nothing about the
        # engine or its load is wrong, the router cannot read its own stored key — so move to the
        # next candidate instead of burning an attempt on it. The row is server-attributed on
        # purpose: a server whose credential is unreadable is failing, and per-server failure
        # views should say so. If no candidate answers, `misconfigured_error` below is the reply.
        try:
            handle = await client_for(ch.server, endpoint.protocol)
            client = handle.client
        except EngineKeyUnreadable:
            _record_failure(ctx, ch, resolved, 500, "decrypt_failed", start)
            slot.release()
            attempts += 1  # a slot was taken and this server is faulty: it spends the budget
            unreadable_servers.append(ch.server.name)
            continue

        # #616 option A: the second place the ceiling is asked, and the last one that costs nothing to
        # answer. The warm gate above can spend `warm_probe_timeout_s` carrying an engine through a load,
        # so a caller can arrive here with its patience already spent — and starting an attempt at that
        # instant is what the ruling exists to stop: the caller is hung up on a moment later and the engine
        # pays for both. The row names this machine, unlike the refusal the walk's loop-top check writes:
        # a slot was held here, and inside the gate real engine time went with it. `count_error=False`
        # keeps it out of the fault aggregates for #432's reason — an engine that was asked and had not
        # answered says nothing about whether the machine is unwell.
        if patience.spent():
            await handle.release()
            _record_failure(ctx, ch, resolved, 0, "request_timeout", start, count_error=False)
            slot.release()
            _patience_log(ctx, ch, patience, where="after_warm_gate")
            raise patience.refusal()

        # Per-attempt, because #613's line runs through the attempt: a `httpx.ReadTimeout` raised
        # before this line turns true is the engine's silence (the wait, charged to nobody), and one
        # raised after it is an answer that stopped (the machine's fault, charged as before). The
        # `except httpx.HTTPError` arm below reads this; both sends of the attempt set it.
        head_arrived = False
        try:
            if stream:
                req = client.build_request("POST", engine_path, headers=headers, content=forward_body)
                # #616: the head wait is the ceiling's, not the engine's to draw on indefinitely. Once the
                # head exists the generator is served on its own terms — this clamp never reaches into the
                # stream that follows (`_head_within_patience` for the boundary and the attribution).
                resp = await _head_within_patience(
                    client.send(req, stream=True), patience=patience, ctx=ctx, ch=ch,
                    resolved=resolved, start=start, handle=handle, slot=slot,
                )
                head_arrived = True  # the response exists; later read timeouts are stalls, #613
                if resp.status_code == 503 and "retry-after" in resp.headers:  # cold model (§6.9)
                    body = await _buffered_answer(resp, handle, ctx, ch, resolved, start, slot)
                    await resp.aclose()
                    await handle.release()
                    _route_answered(ctx, ch)  # a cold answer is still an answer about this route
                    _record_failure(ctx, ch, resolved, 503, "cold_model", start, count_error=False)
                    slot.release()
                    return Response(content=body, status_code=503, headers=_response_headers(resp),
                                    media_type=resp.headers.get("content-type", "application/json"))
                if endpoint.retry_on_missing and resp.status_code in _UNSUPPORTED:
                    # Nothing is read here (#266): this branch only records that the engine has no
                    # such route and walks on, so pulling the body in was pure cost — the one place
                    # the walk paid an engine's answer size for no reason. Closing the response also
                    # tells a tunnel agent to abort the request.
                    await resp.aclose()
                    await handle.release()
                    # #233: remembered so later requests skip this server's slot entirely, and it spends
                    # no fault attempt — the walk goes on to a server that can answer. The mark logs
                    # itself (#924) and hands back the reason this row carries (#234 Part 2), which it
                    # reads before it writes.
                    gap_reason = note_gap(ch.server.id, engine_path, error_class=GAP_ENDPOINT,
                                           caller_named=caller_named)
                    _record_failure(ctx, ch, resolved, resp.status_code, GAP_ENDPOINT,
                                    start, count_error=False, gap_reason=gap_reason)
                    slot.release()
                    missing_endpoint = True
                    continue
                if resp.status_code >= 500:  # failure before first byte → failover
                    body = await _buffered_answer(resp, handle, ctx, ch, resolved, start, slot)
                    last_failure = (resp.status_code, _response_headers(resp), body,
                                    resp.headers.get("content-type", "application/json"))
                    await resp.aclose()
                    await handle.release()
                    _record_failure(ctx, ch, resolved, resp.status_code, "upstream_5xx", start)
                    slot.release()
                    attempts += 1
                    await failover_pause()  # #104: give the engine a beat before retrying
                    continue
                if resp.status_code >= 400:  # upstream rejection: read it and forward it verbatim
                    body = await _buffered_answer(resp, handle, ctx, ch, resolved, start, slot)
                    await resp.aclose()
                    await handle.release()
                    _record_rejection(ctx, ch, resolved, start, resp)
                    slot.release()
                    return Response(content=body, status_code=resp.status_code,
                                    headers=_response_headers(resp),
                                    media_type=resp.headers.get("content-type", "application/json"))
                media = resp.headers.get("content-type", "application/json")
                is_sse = "text/event-stream" in media
                on_complete, on_first_chunk, on_usage = _make_completion(ctx, ch, resolved, start, slot)
                # Suppression follows injection: only when we added stream_options ourselves.
                # A gated engine answering a chat stream with a non-SSE body is a live-verified
                # non-case (lmstudio/omlx stream SSE); _raw_stream stays byte-identical anyway.
                gen = (_sse_stream(resp, handle, on_complete, on_first_chunk, on_usage,
                                   suppress_usage=inject_usage,
                                   scan=wire.stream_usage_scanner(path),  # #224: per-door stream reader
                                   error_event=wire.stream_error_event,
                                   server=ch.server.name, model=resolved)
                       if is_sse else _raw_stream(resp, handle, on_complete))
                resp_headers = _response_headers(resp)
                resp_headers["x-accel-buffering"] = "no"  # never buffer SSE (§7)
                return StreamingResponse(gen, status_code=resp.status_code, headers=resp_headers, media_type=media)

            # Sent as a stream so the answer can be refused while it arrives (#266): `client.post`
            # buffered the whole body before returning, which is exactly how an engine got to choose
            # the router's memory. The body is read below, once, under `max_response_body_bytes`.
            req = client.build_request("POST", engine_path, headers=headers, content=forward_body)
            # Waiting for the head is the long part of most attempts, and on #321's run it is where
            # an abandoned caller held a slot for 300 s: the engine only answers when it has
            # generated, so the disconnect watch belongs here as much as on the read below.
            resp = await _head_within_patience(
                _watched_step(
                    client.send(req, stream=True), ctx, ch, resolved, start, handle, slot,
                    inflight_check,
                ),
                patience=patience, ctx=ctx, ch=ch, resolved=resolved, start=start,
                handle=handle, slot=slot,
            )
            head_arrived = True  # the response exists; later read timeouts are stalls, #613
            if endpoint.retry_on_missing and resp.status_code in _UNSUPPORTED:
                # The engine advertises this model but has no such route: fail over rather
                # than serve the failure, and do not treat it as a health signal (§7). Nothing is
                # read (#266) — this branch relays no body, so reading one was cost with no
                # payoff, and it was also the one branch an engine could inflate for nothing.
                # Checked before the read rather than after it for the same reason: an oversized
                # "no such route" answer must still let the walk reach a server that can answer.
                await resp.aclose()
                await handle.release()
                # #233: remembered so later requests skip this server's slot entirely, and it spends no
                # fault attempt — the walk goes on to a server that can answer. The mark logs itself
                # (#924) and hands back the reason this row carries (#234 Part 2), read before the write:
                # never tried, or remembered and then forgotten.
                gap_reason = note_gap(ch.server.id, engine_path, error_class=GAP_ENDPOINT,
                                      caller_named=caller_named)
                _record_failure(ctx, ch, resolved, resp.status_code, GAP_ENDPOINT,
                                start, count_error=False, gap_reason=gap_reason)
                slot.release()
                missing_endpoint = True
                continue
            # #434: the lever's own path. The engine answered a successful ask with a stream, so the answer
            # is put back together and served as the single JSON body the caller asked for. The bookkeeping
            # below is the one a buffered answer gets — route answered, usage read from the body, pin set,
            # one row — and nothing in the response says the engine streamed.
            #
            # Only a 200 belongs here, and that is deliberate: §7 relays an engine's rejection verbatim and
            # fails over its 5xx, and both of those rules are about the engine's own bytes, whatever shape
            # they arrived in. A 400 or a cold 503 sent as `text/event-stream` therefore falls through to the
            # buffered path below rather than being translated into a body the caller never asked the engine
            # to compose.
            if lever_on and resp.status_code == 200 and "text/event-stream" in resp.headers.get("content-type", ""):
                data = await _watched_step(
                    _reassembled_answer(resp, handle, ctx, ch, resolved, start, slot, path),
                    ctx, ch, resolved, start, handle, slot, inflight_check, resp=resp,
                )
                await handle.release()
                await _complete_success(ctx, ch, resolved, start, resp, usage_hook=wire.usage, data=data)
                slot.release()
                # Echo policy is per-wire (§5, #163 Phase 2), applied to the reassembled object rather than
                # to the engine's bytes: OpenAI reports the resolved concrete id.
                echoed = wire.echo_model(requested, resolved)
                if echoed is not None:
                    data["model"] = echoed
                stream_headers = _response_headers(resp)
                # The engine's `text/event-stream` header would be a lie about the body the caller is
                # handed, so the door's own content type replaces it while the allow-listed headers stay.
                stream_headers["content-type"] = "application/json"
                return Response(content=json.dumps(data, ensure_ascii=False).encode("utf-8"),
                                status_code=resp.status_code, headers=stream_headers,
                                media_type="application/json")
            # Every branch from here needs the body, so it is read once, capped, and the response is
            # closed as soon as it is in hand. `resp.content` is then populated exactly as
            # `client.post` left it, so `_passthrough_json`, `resp.json()` and `_complete_success`
            # below are all unchanged.
            await _watched_step(
                _buffered_answer(resp, handle, ctx, ch, resolved, start, slot),
                ctx, ch, resolved, start, handle, slot, inflight_check, resp=resp,
            )
            if resp.status_code == 503 and "retry-after" in resp.headers:  # forward, don't penalize (§7)
                await handle.release()
                _route_answered(ctx, ch)  # a cold answer is still an answer about this route
                _record_failure(ctx, ch, resolved, 503, "cold_model", start, count_error=False)
                slot.release()
                return _passthrough_json(resp, resolved)
            if resp.status_code >= 500:  # failure before first byte → failover
                last_failure = (resp.status_code, _response_headers(resp), resp.content,
                                resp.headers.get("content-type", "application/json"))
                await handle.release()
                _record_failure(ctx, ch, resolved, resp.status_code, "upstream_5xx", start)
                slot.release()
                attempts += 1
                await failover_pause()  # #104: give the engine a beat before retrying
                continue
            if resp.status_code >= 400:  # upstream rejection: verbatim, no pin, no verdict (§7)
                await handle.release()
                _record_rejection(ctx, ch, resolved, start, resp)
                # #913: on a decision door only, what the engine's sentence said is worth leaving on the
                # machine's card — a logprobs complaint is a misconfiguration of the engine, not a route
                # gap, and nothing else records it. Relaying is untouched (§7); this writes a sentence,
                # never a verdict, and the row that carries it is `native-read`, which eligibility is not
                # allowed to act on (#317's tier rule), so the next caller still reaches this host.
                await _note_logprobs_complaint(ch, path, resp.content)
                slot.release()
                return _passthrough_json(resp, resolved)
            if path == _COUNT_TOKENS and _answers_no_route_in_a_success_status(resp):
                # #231: a 200 whose body is an error object is this engine's way of saying it has no
                # count route (LM Studio's shim). On this route only, that means what 404/405/406/501
                # mean everywhere else: walk on to a server that can count, and let §9's estimate stand
                # in if none can. The engine's body is not relayed — the client would get an object
                # with no `input_tokens` to read and no way to tell it from a zero-token count.
                # Relaying it is what the pass-through rule (§7) asks of every *other* route.
                await handle.release()
                # The row keeps the engine's real status: it answered 200 and was technically
                # unsuccessful, which is the fact an operator needs to see on the Requests page.
                # Not a health signal (§7), and it spends no fault attempt (#233's gap rule).
                # #233: remembered, so the next count on this server is skipped instead of paying
                # another lied-200 round trip. The mark logs itself (#924), and the reason this row
                # carries (#234 Part 2) is read before the write inside it.
                gap_reason = note_gap(ch.server.id, engine_path, error_class=GAP_ERROR_BODY,
                                      caller_named=caller_named)
                _record_failure(ctx, ch, resolved, resp.status_code, GAP_ERROR_BODY,
                                start, count_error=False, gap_reason=gap_reason)
                slot.release()
                missing_endpoint = True
                continue
            if (caller_named and endpoint.retry_on_missing and path != _COUNT_TOKENS
                    and _answers_no_route_in_a_success_status(resp)):
                # #340, the maintainer's option 3 on #323: this caller named the machine, so nothing
                # prevented the request (#327's route axis exempts a caller-chosen host), and the
                # engine answered a route it does not mount with a success status. The client still
                # gets that body — §7's pass-through is the caller's own choice of host, and the
                # router inventing a different answer here would be the router deciding what the
                # caller's machine means. What changes is what the router *knows*: the row carries
                # `GAP_ERROR_BODY` beside the engine's real 200, so the ledger and Analytics see this
                # as that server's `unsupported` figure rather than a served request (#234's split),
                # `count_error=False` keeps it out of the health verdict and `max_consecutive_failures`
                # (§7), and the gap is remembered exactly as an engine's own 404 is (#233), so the
                # next request for this route is not sent here again — including for callers who did
                # not name a machine. It spends no fault attempt, for the same reason.
                await handle.release()
                # The mark logs itself (#924), and this is the branch whose log line matters most: the
                # caller named this machine, so one transient lied-200 becomes a route this router stops
                # asking about. `gap_reason` says why it asked at all (#234 Part 2), read before the write.
                gap_reason = note_gap(ch.server.id, engine_path, error_class=GAP_ERROR_BODY,
                                      caller_named=caller_named)
                _record_failure(ctx, ch, resolved, resp.status_code, GAP_ERROR_BODY, start,
                                count_error=False, gap_reason=gap_reason)
                slot.release()
                # The engine's body with the one edit routing always makes: `model` re-rendered to
                # what this door reports (§5). Everything else, including the error text, is the
                # engine's own answer.
                return _passthrough_json(resp, wire.echo_model(requested, resolved))
            await handle.release()
            await _complete_success(ctx, ch, resolved, start, resp, usage_hook=wire.usage)
            slot.release()
            # Echo policy is per-wire (#163 Phase 2): OpenAI reports the resolved concrete
            # id; the Anthropic wire reports back the name the client asked for, so profile
            # aliases round-trip. The *engine-side* body was rewritten to `resolved` above.
            # §9: a count response has no model field to echo into — None relays the engine's
            # {"input_tokens": N} key-for-key instead of fabricating one.
            echoed = None if path == _COUNT_TOKENS else wire.echo_model(requested, resolved)
            return _passthrough_json(resp, echoed)
        except OpenAIAPIError:
            # #266: the response cap refusing an engine's answer — or #434's reassembly refusing a stream it
            # cannot put back together. Both helpers have already closed the upstream, returned the slot and
            # recorded the row, so this attempt is over and clean. It is not the dispatch fault the
            # `BaseException` arm below warns about — that warning means a slot may have leaked — so this
            # arm only lets the refusal travel to the door's error handler, which renders it on the caller's
            # own wire.
            raise
        except httpx.HTTPError as exc:  # connect error / timeout → failover
            await handle.release()
            # Capacity first (#264): the slot is charged back before anything is recorded, so a
            # fault inside the bookkeeping cannot strand it. Releasing is idempotent, and what the
            # row and the health verdict say about this attempt does not depend on the order.
            slot.release()
            # #432 ruled that this arm carries two different facts and only one of them is about the
            # machine: a wait that ran out on an engine still composing an answer says nothing about
            # whether that machine is unwell, and a link failure says the machine is not answering at
            # all. #613 ruled that the first fact is not a tunnel fact — a direct server whose engine
            # was reached and produced no response at all inside `upstream_read_timeout` is the same
            # wait, so the same `head_arrived`-style proof decides it here: a `httpx.ReadTimeout`
            # raised before the response began is the wait, and one raised after it is an answer that
            # stopped, which stays the machine's. The proof is per attempt, to #432's standard: the
            # router states what it observed (no first byte within the window), not what the caller's
            # engine "meant". Both classes fail over the same way and both write a row, but the wait
            # is recorded with its own class and `count_error=False` — the route `cold_model` and the
            # route-gap row already take — so it charges neither the server's error rate and routing
            # score nor the fault columns (`monitor/analytics._faults`), which is where the ruling
            # that a slow answer says nothing about a machine has to be kept as well as in routing.
            # A dead tunnel is not in here: the registry's keepalive reports that one, so what this
            # arm sees is an engine that was asked and had not answered yet. The realtime walk of the
            # same candidates reads it the same way (#615).
            read_before_head = isinstance(exc, httpx.ReadTimeout) and not head_arrived
            waited = isinstance(exc, TunnelHeadTimeout) or read_before_head
            # And the reason, which the caller is deliberately not told (#613) and which would
            # otherwise be kept nowhere: the row below stores a class word, and `main.py`'s
            # `OpenAIAPIError` handler renders the envelope without logging the chain the
            # `raise … from last_error` at the end of this walk builds. So the log line is the
            # diagnosis's only home — and being operator-facing, it may carry the tunnel's server
            # id and the agent's own wording, which is exactly what #206 keeps off the refusal.
            # Resolved here, not at module level: `configure_logging()` caches bound loggers and the
            # lifespan re-runs it on every start (`admin/login_guard.py`), and this line only runs
            # when a candidate actually failed.
            get_logger("proxy").warning(
                "dispatch_transport_failure", server_id=ch.server.id,
                server=ch.server.name, model=ch.model, waited=waited, error=repr(exc))
            _record_failure(
                ctx, ch, resolved, 0, UPSTREAM_TIMEOUT if waited else "transport_error", start,
                count_error=not waited,
            )
            last_error = exc
            last_error_read_before_head = read_before_head
            attempts += 1  # the expensive class: a timeout was paid on this attempt
            await failover_pause()  # #104: a wedged engine gets the same breathing room
            continue
        except BaseException as exc:
            # The slot must not outlive an attempt just because the failure was not an
            # `httpx.HTTPError` (#264). Before this, `Slot.release()` ran only in the arms above,
            # so anything else that escaped — the tunnel's builtin `ConnectionError`, a future
            # transport raising something new — left the server holding a slot for the life of the
            # process: `active` stayed at its ceiling, the row read `routable`, and every later
            # request queued behind capacity that no engine would ever answer. A reconnect does not
            # clear it (`reset_server` zeroes the failure count, not `active`), so the only recovery
            # was editing the server or restarting the router.
            #
            # Deliberately an arm and not a `finally` around the attempt: the streaming path hands
            # the slot to the response generator and must NOT be released as `_handle` returns. A
            # `finally` would need a disarm flag at that handoff, and forgetting it releases a slot a
            # live stream still owns — over-admission, the opposite leak, and a harder one to see.
            # `Slot.release()` is idempotent, so this arm can only ever give back the slot this
            # attempt is aborting.
            await handle.release()  # #529: the client too, and before it — same order as #264 above
            slot.release()
            log.warning(
                "dispatch_attempt_aborted",
                server_id=ch.server.id,
                model=ch.model,
                error=repr(exc),
            )
            raise

    if gap_skipped and not missing_endpoint:
        # #233: the candidates that were skipped here were skipped because this process already knows
        # they have no such route, so no server implements it. The answer is the same honest 404 an
        # engine's own gap answer produces — not the transport answer below, which would blame a
        # transport failure that never happened.
        missing_endpoint = True
    if last_failure is not None:
        status, hdrs, content, ct = last_failure
        return Response(content=content, status_code=status, headers=hdrs, media_type=ct)
    if load_failed_servers and last_error is None and not warm_skipped:
        # Every machine that could serve this model is inside the window where its load attempt
        # failed (#312), and nothing reached an engine. Deliberately *not* the warming refusal:
        # "the model is warming up, retry shortly" promises a load that is happening, and here the
        # engine has just spent real time failing one. The `Retry-After` is the window that is left,
        # which is the number a caller can act on — the ticket's complaint was that a refusal gave no
        # idea whether coming back was worth the wait.
        # Placed above the `missing_endpoint` 404 on purpose: when one machine was ruled out by #233's
        # live memory and another by this one, "no authorized server implements this route" would be
        # wrong about the second — it does mount the route, it cannot load. A caller who waits the hint
        # out is asking a real engine; a caller told 404 never comes back. (A host the *stored* verdict
        # had ruled out is not in this list at all: #327 excludes it at eligibility, so a fleet of only
        # such hosts answers the named 404 there, before any load state is consulted.)
        # Which machines is the operator's fact, not the caller's: #206 withholds a foreign shared
        # server's *load state*, and "this one failed to load it" is exactly that, so the names ride
        # the log line below the way `queue_full_all_candidates` does (#314). Recorded as its own
        # class so a report can count the capacity this loses (#133's null-server refusal row).
        _record_refusal(
            ctx.principal, ctx.requested, ctx.virtual_profile, status=503,
            error_class="model_load_failed",
            model_resolved=resolved if requested is not None else None,
            request_priority=ctx.request_priority, streamed=stream,
            admission_note=_admission_note_of(ctx.trace),
        )
        log.warning(
            "model_load_failed_all_candidates",
            servers=sorted(set(load_failed_servers)),
            model=resolved or ctx.requested,
            key_id=ctx.principal.key_id,
            retry_after_s=load_failed_retry,
        )
        raise OpenAIAPIError(
            503,
            "The model could not be loaded on any server that could take this request; the router "
            "will ask those engines again when its load-failure window ends, so wait for the "
            "Retry-After rather than retrying at once (#312)",
            "server_error", code="model_load_failed",
            headers={"retry-after": str(max(1, load_failed_retry))},
        )
    if swap_cooldown_servers and last_error is None and not warm_skipped:
        # Every machine that could have taken this request is being kept on the model it already
        # holds (#333), and nothing reached an engine. Deliberately a different code from
        # `model_warming`: that one promises a load that is happening, and here the router has
        # decided not to start one — the whole point is that a swap nobody needs is worse than the
        # wait. `Retry-After` is the rest of the hold, which is a number the caller can act on;
        # which machines, and whether it was the ping-pong hold or the rate cap, is the operator's
        # fact and rides this log line (#206 withholds a foreign shared server's load state, and this
        # is that state). One null-server refusal row (#133): nothing waited and nothing was tried.
        _record_refusal(
            ctx.principal, ctx.requested, ctx.virtual_profile, status=503,
            error_class="model_swap_cooldown",
            model_resolved=resolved if requested is not None else None,
            request_priority=ctx.request_priority, streamed=stream,
            admission_note=_admission_note_of(ctx.trace),
            # #344: the refusal this shadow was built for. The router has just declined a swap on
            # every machine that could have taken the request, and the verdict says whether the model
            # they were kept on was genuinely unused and what the swap would have cost against the
            # waiting it would have removed. `evict_note` is the first candidate's answer — the
            # walk order is the router's preference order, so it names the swap worth most making.
            shadow_evict_verdict=evict_note.verdict if evict_note else None,
            shadow_evict_model=evict_note.rival if evict_note else None,
            shadow_evict_cost_ms=evict_note.cost_ms if evict_note else None,
            shadow_evict_saved_ms=evict_note.saved_ms if evict_note else None,
            shadow_evict_waiters=evict_note.waiters if evict_note else None,
            # #381: the same first candidate's lease read, and on this row it is the substance of the
            # refusal rather than a footnote to it. #344 says whether the declined swap was worth it;
            # these six say which model the machine is being kept on, how much of the hold is left for
            # this caller, and how much waiting that hold is buying — which is exactly what a reader
            # asking "why was I refused when a machine is idle" needs. `lease_note` is the first
            # candidate's answer for the same reason as above: the walk order is the router's preference
            # order. NULL when the switch was off or no candidate had anything resident to hand over.
            shadow_lease_verdict=lease_note.verdict if lease_note else None,
            shadow_lease_owner=lease_note.owner if lease_note else None,
            shadow_lease_hold_ms=lease_note.hold_ms if lease_note else None,
            shadow_lease_wait_ms=lease_note.wait_ms if lease_note else None,
            shadow_lease_waiters=lease_note.waiters if lease_note else None,
            shadow_lease_age_ms=lease_note.age_ms if lease_note else None,
        )
        log.warning(
            "model_swap_cooldown_all_candidates",
            servers=sorted(set(swap_cooldown_servers)),
            reasons=sorted(swap_cooldown_reasons),
            model=resolved or ctx.requested,
            key_id=ctx.principal.key_id,
            retry_after_s=swap_cooldown_retry,
        )
        raise OpenAIAPIError(
            503,
            "The servers that could take this request are being kept on the models they already "
            "hold, because serving it would mean swapping and the router's model-swap cooldown is "
            "still running; wait for the Retry-After rather than retrying at once (#333)",
            "server_error", code="model_swap_cooldown",
            headers={"retry-after": str(max(1, swap_cooldown_retry))},
        )
    if tripped_servers and last_error is None and not warm_skipped:
        # #1111: every candidate that could take this request is inside its engine trip. A sole
        # tripped candidate is refused immediately rather than paying another transport failure;
        # Retry-After is the soonest trip expiry (the breaker's own backoff), and the first request
        # after it is the re-test.
        retry_after = max(1, int(tripped_retry_after or 1))
        _record_refusal(
            ctx.principal, ctx.requested, ctx.virtual_profile, status=503,
            error_class="model_unavailable",
            model_resolved=tripped_model if requested is not None else None,
            request_priority=ctx.request_priority, streamed=stream,
            admission_note=_admission_note_of(ctx.trace),
        )
        log.warning(
            "engine_trip_all_candidates",
            servers=sorted(set(tripped_servers)),
            model=tripped_model or ctx.requested,
            key_id=ctx.principal.key_id,
            retry_after_s=retry_after,
        )
        raise _trip_refusal(retry_after)
    if warm_skipped and last_error is None:
        # Every reachable candidate was held out by the warm gate (#103) and nothing ever
        # reached an engine: the model is loading (or its probe just failed). Say so, with
        # a Retry-After, instead of claiming no server implements the route — one does,
        # shortly. A gate skip is an admission refusal, not an attempt: it leaves no
        # engine-attempt row, but the refusal itself gets one null-server row (#133), with
        # the warming model as `model_resolved` even when the client named a profile.
        _record_refusal(
            ctx.principal, ctx.requested, ctx.virtual_profile, status=503,
            error_class="model_warming",
            model_resolved=resolved if requested is not None else None,
            request_priority=ctx.request_priority, streamed=stream,
            admission_note=_admission_note_of(ctx.trace),
        )
        raise OpenAIAPIError(
            503, "The model is warming up on its only server; retry shortly",
            "server_error", code="model_warming",
            headers={"retry-after": str(max(1, warm_retry_after))},
        )
    if queue_full_skipped and last_error is None:
        # Every machine that could have taken the request answered "queue full" (#314), and no
        # candidate ever reached an engine. The answer is still the refusal a caller expects — 503,
        # `queue_full`, a `Retry-After` — but it says that *every* candidate was full rather than
        # blaming one machine the caller cannot see (#206 withholds a shared server's load, so a
        # refusal must not leak it by naming it). It outranks `endpoint_not_supported` below: a
        # full machine does implement the route, so claiming none does would be a lie. One
        # null-server row (#133): a refusal is not an engine attempt, and nothing waited, so
        # `queue_wait_ms` stays 0 — that is the difference between this and `queue_timeout`.
        _record_refusal(
            ctx.principal, ctx.requested, ctx.virtual_profile, status=503,
            error_class=QUEUE_FULL_CLASS,
            model_resolved=resolved if requested is not None else None,
            request_priority=ctx.request_priority, streamed=stream,
            admission_note=_admission_note_of(ctx.trace),
            # #642: the bound this folded answer refused on. A walk that met only the per-key bound says
            # `per_key`, which is the digest's whole point — every candidate declining this caller's own
            # share is one credential, not a fleet at its depth. A walk that met the fleet bound anywhere
            # says `fleet`, including the mixed case: the per-key check runs first at every candidate, so
            # the fleet bound can only have spoken on a later hop whose line had already freed, and that
            # is the bound the caller's wait actually depends on. Nothing is claimed when no candidate
            # raised a depth refusal at all (#66).
            queue_bound=(QUEUE_BOUND_FLEET if QUEUE_BOUND_FLEET in queue_full_bounds
                         else QUEUE_BOUND_PER_KEY if queue_full_bounds else None),
        )
        # Which machines were full is for the operator's log, not the caller: #206 withholds a
        # shared server's load, and this list is exactly that.
        log.warning(
            "queue_full_all_candidates",
            servers=queue_full_skipped,
            model=resolved or ctx.requested,
            key_id=ctx.principal.key_id,
        )
        raise OpenAIAPIError(
            503, "Every server that could take this request has a full queue; try again shortly",
            "rate_limit_error", code=QUEUE_FULL_CLASS,
            # #362: the soonest any of the full candidates may open, from the drains the router
            # measured on them — `min` because "a slot may be free" is the earliest of them. #548 rules
            # which candidates that `min` is taken over: a machine with no served sample is left out
            # rather than voting with the 1-second floor, and the floor is published only when no
            # candidate was measured at all (#66 — nothing to measure is not a guess about).
            #
            # #642: no hint when the walk collected none, which is the case a per-key refusal leaves.
            # The floor used to be `1` here even on an empty list, so a caller refused by its own share
            # was told to come back in a second by a refusal whose remedy is not a wait at all — and
            # #338's discipline is that clients obey hints. Absence is the answer the ruling chose: this
            # refusal is about the caller's share of the line, and nothing about it was measured.
            headers=(
                {"retry-after": str(hint)}
                if (hint := fleet_drain_retry_after(queue_full_hints)) is not None else None
            ),
        )
    if missing_endpoint:
        if path == _COUNT_TOKENS and payload is not None:
            # §9: every candidate that could serve the model answered "no such route"
            # (Ollama 0.14 is the known case). The router estimates instead of failing: the
            # context-budget UI gets a number marked as estimated, the row keeps analytics
            # clean, and the engines' own 404s stay recorded as endpoint-missing attempts.
            _record_estimate(ctx, resolved, int((time.monotonic() - start) * 1000))
            return JSONResponse({"input_tokens": _estimate_input_tokens(payload),
                                 "estimated": True}, status_code=200)
        named = path if requested is None else f"{path} for model '{requested}'"
        # Only #233's live memory reaches this line any more: a candidate ruled out by the *stored*
        # verdict was already excluded at eligibility (#327) and answered there with the message that
        # names those servers and points at Refresh models. Here the engines themselves said "no such
        # route", so the wording is byte-for-byte the one #233 answers with.
        raise OpenAIAPIError(
            404, f"No authorized server implements {named}",
            "invalid_request_error", code="endpoint_not_supported",
        )
    if unreadable_servers and last_error is None:
        # Nothing reached an engine and the only fault was #247's: say which server's stored key
        # cannot be read and what to do, instead of a transport failure that never happened.
        raise misconfigured_error(unreadable_servers)
    # The code is the one docs/api.md §7 lists for this condition (#554): the transport word rides in
    # `type` *and* in `code`, so a client switching on the documented column has something to switch on.
    if isinstance(last_error, TunnelHeadTimeout):
        # #432's caller-facing half, and the reason the attempt row got its own class. The remedy for a
        # wait that ran out — a longer window, or a streamed request — is not the remedy for a machine
        # nobody can reach, and the answer below deliberately says less than this one: it names the kind
        # of failure and nothing else, so a caller reading it cannot tell a busy engine from an absent
        # one, which is exactly why the two refusals had to be split.
        raise _patience_refusal(stream, last_error.head_timeout_s)
    if last_error_read_before_head:
        # The same fact over a direct dial (#613): the engine was reached and had not begun. The
        # wording names this mode's own knob and no number, because the read window rides on no
        # exception the way the tunnel's head timeout rides on its own — and quoting the live
        # setting could name a window the request was never held to (#432's rule).
        raise _patience_refusal(stream, None, direct=True)
    raise _transport_failure_error(last_error) from last_error


# --------------------------------------------------------------------------- endpoints
@router.post("/chat/completions")
async def chat_completions(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/chat/completions")


@router.post("/completions")
async def completions(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/completions")


@router.post("/messages")
async def messages(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Anthropic Messages API pass-through (#163). Same lifecycle, same machinery — the
    wire adapter (``proxy.wire.wire_for(anthropic)``) decides the engine-side path and the
    usage scan, and candidate resolution sees only anthropic-eligible servers. Validation is
    thin (§2): the presence of ``messages`` and ``max_tokens``, everything else rides through
    unparsed. The only field the router itself changes is ``model`` — it becomes the concrete
    engine id on the hop to the server, and the response reports back the name the client asked
    for, so a profile alias round-trips. Stored generation defaults are not applied on this door:
    #150's defaults are OpenAI-shaped and there is no mapping onto Anthropic's names (#163 §13).
    The client authenticates with a Bearer router key or, Anthropic-style, carries the same key in
    ``x-api-key`` (#163 Phase 7), and neither is forwarded to the engine. An engine's own error
    answer is relayed verbatim; a condition the router raises is rendered in the Anthropic
    envelope (§7), where the status is mapped to Anthropic's vocabulary — a router 503 arrives as
    529 ``overloaded_error`` with ``Retry-After``, and unmapped 5xx become 500 ``api_error``.
    Design record: ``docs/anthropic.md``."""
    return await _handle(request, principal, db, "/v1/messages")


@router.post("/messages/count_tokens")
async def messages_count_tokens(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Anthropic ``POST /v1/messages/count_tokens`` (#163 Phase 5, docs/anthropic.md §9): routed
    like a Messages request through eligibility, warm gate, queue and failover, requiring ``model``
    and ``messages`` — ``max_tokens`` is not required, matching Anthropic's own count route. The
    warm gate probes the Messages generation path rather than this one, because residency is what
    makes a count exact. When every candidate that could serve the model answers that it has no
    such route (404/405/406/501), the router answers its documented heuristic estimate
    (``estimated: true``, token columns NULL) instead of a 404; a candidate that failed with a 5xx
    keeps its own answer, and candidates only held out by the warm gate answer 503
    ``model_warming``. On this route only, a 200 whose JSON body is an error object counts as the
    same "no such route" answer (#231) — LM Studio's shim replies that way — so the walk fails over
    to a server that can count, and the estimate stands in when none can. The attempt row records
    the engine's real 200 under ``unsupported_error_body``; every other route keeps pass-through,
    error bodies included."""
    return await _handle(request, principal, db, _COUNT_TOKENS)


@router.post("/embeddings")
async def embeddings(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/embeddings")


@router.post("/responses")
async def responses(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/responses")


@router.post("/responses/compact")
async def responses_compact(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Responses-API compaction. Routed like a create: a `previous_response_id` in the body pins
    the turn to the server that owns the chain (§6.8) — as long as the request agrees with that
    chain. A request naming a different model, or a server prefix that is not the chain's own
    server, is answered on the model the client asked for and the chain is dropped: the router
    strips `previous_response_id` from the forwarded body rather than send an id the target engine
    never produced. An unknown id, or one recorded by a different key, is 400
    ``previous_response_id_not_found``; a chain whose server is offline or disabled is 503
    ``sticky_target_unavailable``; a chain whose model has since been blocked on that server (#99)
    is 404."""
    return await _handle(request, principal, db, "/v1/responses/compact")


@router.post("/images/generations")
async def images_generations(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/images/generations")


@router.post("/images/variations")
async def images_variations(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/images/variations")


@router.post("/images/edits")
async def images_edits(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/images/edits")


@router.post("/audio/speech")
async def audio_speech(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """JSON in, audio out: the response body is forwarded byte-for-byte (§7)."""
    return await _handle(request, principal, db, "/v1/audio/speech")


@router.post("/audio/transcriptions")
async def audio_transcriptions(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/audio/transcriptions")


@router.post("/audio/translations")
async def audio_translations(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/audio/translations")


@router.post("/moderations")
async def moderations(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Endpoint-search route (§7): the catalog lists no moderation model, so a request whose
    ``model`` resolves to nothing routes on the endpoint itself — every authorized live server that
    speaks the OpenAI wire, scored as a model request would be, with a server answering that it has
    no such route (404/405/406/501) routed around rather than reported. That search walks as far as
    its candidate list, because an engine's "no such route" answer spends no fault attempt (#233),
    and the body's own ``model`` is left exactly as sent. If none of them implements the route the
    answer is 404 ``endpoint_not_supported``, and if no server is authorized to this key at all it is
    404 ``model_not_found``. A ``model`` that does resolve in the catalog takes the ordinary path
    instead: it routes as a model request and its body is rewritten to the resolved concrete id, as
    on every other endpoint."""
    return await _handle(request, principal, db, "/v1/moderations")


@router.post("/systemone")
async def systemone(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Structured decisions on the TypeSafe shape (#913): a ``state`` plus a keyed ``questions`` map of
    ``choice`` / ``noul`` / ``score`` reads, answered in parallel over one prefilled state with a
    probability per option, a confidence and ``diagnostics``.

    Routed, queued, failed over and logged like any other door; the body is forwarded as sent, because
    vLLM validates these requests itself (an unknown top-level field is its own 400, and the router
    inventing a shape here would only disagree with the engine about what the caller wrote). Every
    candidate that answers this door with 404/405/501 is walked around and then remembered (#233), and
    a fleet that mounts it nowhere answers 404 ``endpoint_not_supported``. Nothing here chooses a model
    for anybody: the caller names the model and gets its decision back."""
    return await _handle(request, principal, db, "/v1/systemone")


@router.post("/decisions")
async def decisions(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Structured decisions on the OpenAI Decisions shape (#913): a *list* of questions, each with a
    ``name`` and either a ``predicate`` or ``choices`` / ``levels``, against one ``state``. vLLM serves
    it as a text-only MVP of the same capability ``/v1/systemone`` carries, which is why one door is not
    enough — a caller written against the OpenAI SDK's ``client.decisions.create`` and a caller written
    against the TypeSafe shape cannot reach the same engine through the other.

    Same routing, queue, failover and ledger as every other door, and the same byte-for-byte forwarding."""
    return await _handle(request, principal, db, "/v1/decisions")


@router.get("/models")
async def list_models(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Namespaced model ids this key may use: `server/model` concrete + `username/profile` virtual.

    Two shapes, one route (#163, docs/anthropic.md §11): the Anthropic listing
    (``type``/``display_name``/``created_at``, plus ``has_more``/``first_id``/``last_id``)
    is served when the client identifies as an Anthropic wire via the ``anthropic-version``
    header — every Anthropic SDK sends it, no OpenAI client ever does, so existing clients
    see the byte-identical OpenAI shape. Both shapes honor protocol eligibility: a server
    that does not speak the request's wire contributes no models. The Anthropic shape lists
    concrete engine models only — virtual models are router constructs with namespacing
    semantics, not models an engine hosts (alias recipe: docs/anthropic.md §10).

    Every entry in either shape carries ``capabilities``, ``context_length`` and ``architecture``
    (#64 step 4, #800), and an OpenAI-shaped entry carries ``reasoning_levels`` as well (#1031). The first two are the row's own effective view **for the door being served**
    (declared > that door's observation > the engine's floor), so an Anthropic client sees what the
    Messages wire can do rather than what the OpenAI body claims. On a server a fingerprint cycle has
    probed, the Messages door answers ``embedding: false`` because that wire has no embeddings
    endpoint — unless the operator declares the opposite in ``declared``, which outranks the door's
    observation, and a door the probe never detected inherits the engine's floor instead of answering
    false. ``architecture`` is the engine's own modality object, passed through so the listing answers
    the question retrieve already answered, and for an id several machines answer for it keeps only
    the modalities every one of them published (``advertised.advertised_architecture``). A virtual
    profile's entry describes its pool — see ``advertised.advertised_view``. All three keys are
    present even when nothing is known: ``{}`` and ``null`` mean "not advertised", never "cannot".
    ``reasoning_levels`` is the model's thinking menu (#1031): the levels stored by #501/#502, offered
    on the wire so a client stops guessing an effort vocabulary the router has already read off the engine
    and then meets a 400 for a level the template rejects. It is on the **OpenAI** shape only, because
    ``reasoning_effort`` is an OpenAI-body field; the Messages door carries ``thinking`` with a budget and
    has no effort vocabulary to name, so advertising one there would promise a knob that door does not
    have. The value is ``advertised.advertised_reasoning_levels``, the same intersection the snippet
    picker offers (#503), so the wire and the picker cannot disagree about one id.

    Neither shape lists a row the router would not route: a tombstoned model (#88) and one blocked by
    its server's availability mode (#99) are absent from both.

    The read itself lives in ``proxy/advertised.py``, shared with the admin Model Browser (#238): the
    page's "Requestable now" list is this listing, so an id copied off that page routes here.
    """
    protocol = ANTHROPIC if request.headers.get("anthropic-version") else OPENAI
    servers = servers_at_door(await authorized_servers(db, principal), protocol)
    entries = await advertised_entries(db, servers, principal.user_id, protocol)

    items: list[dict] = []
    data: list[dict] = []
    for entry in entries:
        caps, ctx = advertised_view(entry.rows, protocol)
        # The engine's own modality object (#800): what retrieve already said, now on the listing entry
        # too, and for an id several machines answer for, only what every one of them published. `None`
        # is the honest "nobody has said", and the key is still present with it, exactly as
        # `context_length` does, so a client never has to tell "this model takes no image" apart from
        # "this engine publishes no modality list".
        arch = advertised_architecture(entry.rows)
        if protocol == ANTHROPIC:
            if entry.is_profile or entry.updated_at is None:
                continue  # the Messages door lists engine models only (#163)
            items.append({
                "type": "model", "id": entry.public_id, "display_name": entry.model_id,
                "created_at": entry.updated_at.isoformat(),
                "capabilities": caps, "context_length": ctx, "architecture": arch,
            })
        else:
            data.append({
                "id": entry.public_id, "object": "model", "owned_by": entry.owner,
                # A pool has no engine-side revision of its own, so it reports epoch 0, as before.
                "created": int(entry.updated_at.timestamp()) if entry.updated_at else 0,
                "capabilities": caps, "context_length": ctx, "architecture": arch,
                # The effort menu this id takes, from the same read the snippet picker uses (#1031).
                # OpenAI-door only: `reasoning_effort` is this wire's field (§10 has no such knob).
                "reasoning_levels": advertised_reasoning_levels(entry.rows),
            })
    if protocol == ANTHROPIC:
        # Sorted by id so first_id/last_id are stable across calls (no pagination in v1).
        items.sort(key=lambda e: e["id"])
        return {
            "data": items,
            "has_more": False,
            "first_id": items[0]["id"] if items else None,
            "last_id": items[-1]["id"] if items else None,
        }
    return {"object": "list", "data": data}


@router.get("/models/{model_id:path}")
async def retrieve_model(
    model_id: str,
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Model retrieve, answered from the router's own catalog (§6.6) on the caller's door (#163).

    Served locally rather than proxied: the catalog is what discovery read from the engine's
    `/v1/models`, so retrieving any advertised model works even when the engine implements no
    retrieve route at all — and it costs no queue slot or upstream round-trip. Engine-reported
    fields are carried through; the router's namespaced public id is what `id` reports. The one
    engine field the router overwrites is `architecture`, because that is the key it advertises and
    it must mean the same thing on this read as on the listing (#800).

    The ``anthropic-version`` header decides both the shape and the candidacy (#192 comment 5017):
    a model only an OpenAI-only engine hosts is not retrievable on the Messages door, exactly as it
    is not listed there, and a virtual model — which the Anthropic listing deliberately omits — is
    not retrievable there either. ``capabilities``/``context_length``/``architecture`` come from the
    same helpers the listing uses, so neither read can say something the other does not: a qualified
    id reports its own server's values, and an id several machines answer for reports what every one
    of them offers.
    An OpenAI-shaped body also carries ``reasoning_levels`` (#1031), written by the same read as the
    listing so neither says something the other does not.

    ``owned_by`` names the first candidate under eligibility's ordering — a server that answers the
    request's capabilities, then a warm model, then the lowest server id — which is not the server a
    request would be dispatched to: dispatch scores live throughput, latency, error rate and
    headroom, and a conversation pin jumps to the front.
    """
    protocol = ANTHROPIC if request.headers.get("anthropic-version") else OPENAI
    cands, profile = await resolve_candidates_full(db, principal, model_id, protocol)
    if profile is not None:
        if protocol == ANTHROPIC:
            raise OpenAIAPIError(
                404, f"The model '{model_id}' is not available to this key",
                "invalid_request_error", code="model_not_found", param="model",
            )
        owner = await db.get(User, profile.owner_id)
        caps, ctx = advertised_view([sm for _, sm in cands], protocol)
        return {
            "id": public_id(owner.username, profile.name) if owner else model_id,
            "object": "model", "created": 0,
            "owned_by": owner.username if owner else "virtual",
            "capabilities": caps, "context_length": ctx,
            # The pool's shared modalities (#800): the third read this ticket found with no way to
            # ask the question at all, since a pool has no single engine entry to pass through.
            "architecture": advertised_architecture([sm for _, sm in cands]),
            # The pool's shared menu, the same intersection the listing offers (#1031).
            "reasoning_levels": advertised_reasoning_levels([sm for _, sm in cands]),
        }
    server, sm = cands[0]
    caps, ctx = advertised_view([sm for _, sm in cands], protocol)
    arch = advertised_architecture([sm for _, sm in cands])
    public = public_id(server.name, sm.model_id)
    if protocol == ANTHROPIC:
        return {
            "type": "model", "id": public, "display_name": sm.model_id,
            "created_at": sm.updated_at.isoformat(),
            "capabilities": caps, "context_length": ctx, "architecture": arch,
        }
    try:
        meta = json.loads(sm.meta_json or "{}")
    except json.JSONDecodeError:
        meta = {}
    body = {
        **(meta if isinstance(meta, dict) else {}),
        "id": public,
        "object": "model",
        "created": int(sm.updated_at.timestamp()),
        "owned_by": server.name,
        "capabilities": caps,
        # Written, not spread: this is the router's advertised key, and for a bare id the spread would
        # be one arbitrary host's answer where the listing says what every host offers (#800).
        "architecture": arch,
        # Written after the spread, like `architecture` above it: an engine entry that carries its own
        # `reasoning_levels` is that engine's answer about one model, and this key is the router's
        # answer about the id the caller asked for (#1031).
        "reasoning_levels": advertised_reasoning_levels([sm for _, sm in cands]),
    }
    if ctx is None and len(cands) == 1 and isinstance(meta.get("context_length"), int):
        ctx = meta["context_length"]  # an engine entry value the discovery sniff left unset
    body["context_length"] = ctx
    return body


# --------------------------------------------------------------------------- sticky targets
async def _response_target(db: AsyncSession, principal: KeyPrincipal, response_id: str, *,
                           label: str, start: float) -> tuple[ResponseState, Server]:
    """Resolve a response id to the server that produced it (§6.8).

    A response owned by another key is answered as though it did not exist: the id is a
    capability, and confirming that it exists under someone else's key would leak it. A keyless
    caller gets the same answer for every id (#208) — it records no chains, so it has none of
    its own to read, and an id with no owner must not become readable by whoever guesses it.

    Both refusals say something an operator would want to know, but only the 503 writes a row: the
    404 is a caller-side answer about an id, and this ledger's family rule (#133, restated in
    `tests/test_refusal_log.py`) is that a 404 routing miss logs nothing (#670). The 503 is the
    router failing at a chain it does hold, and until it had a row a chain whose machine went
    offline, and #292's parked-owner case, were both indistinguishable in analytics from "the chain
    never existed". `label` and `start` come from the caller because the row is the *route's* row —
    the same template `_relay` writes on its served rows, and the same clock the relay's latency is
    measured from.
    """
    state = await sticky.lookup(db, response_id)
    if (
        state is None
        or principal.is_anonymous
        or (state.key_id is not None and state.key_id != principal.key_id)
    ):
        # No row for this one, on purpose (#670's boundary): 404 is the caller's answer about an id,
        # not the router failing at a chain it holds, and `tests/test_refusal_log.py`'s family rule is
        # that a 404 routing miss logs nothing (`model_not_found` does not log either). It is also the
        # one refusal at this door a caller can produce without limit, by asking for ids it does not
        # have — #338's arithmetic on what refusal rows cost. The distinction this door was short of,
        # "the chain expired" against "the chain's machine is gone", is written by the 503 below.
        raise OpenAIAPIError(
            404, f"No response with id '{response_id}'", "invalid_request_error",
            code="response_not_found", param="id",
        )
    server = await db.get(Server, state.server_id)
    if server is None or not is_live(
        server, owner_active=server.owner_id not in await inactive_owner_ids(db)
    ):
        # #292: the machine behind this chain belongs to an account that may not route — the same
        # exclusion a fresh request gets, whether this turn continues the chain or only reads a
        # response from it. 503 stays honest: reactivating the owner brings the server back.
        _record_sticky_refusal(principal, label, status=503,
                               error_class="sticky_target_unavailable", start=start,
                               resolved_model=state.model, state=state, server=server)
        raise OpenAIAPIError(
            503, "The server that produced this response is currently unavailable",
            "server_error", code="sticky_target_unavailable",
        )
    return state, server


async def _relay(request: Request, principal: KeyPrincipal, server: Server, method: str,
                 path: str, resolved_model: str | None, label: str, *, start: float,
                 state: ResponseState | None = None) -> Response:
    """Forward one request to one known server: no candidate search, no queue slot, no
    failover (§6.8).

    These are Responses-API reads and deletes against the server that owns the chain. A 404
    from the engine is its real answer — there is no such response — so it is forwarded
    verbatim instead of being treated as a capability gap and retried elsewhere.

    `label` is the route template rather than the concrete path: the request log records the
    endpoint, so per-id calls do not each become a separate entry in the analytics by-model
    table.

    `start` and `state` exist for the refusals (#670). `start` is the route's own clock, so the
    latency on a row this function writes covers the same span the caller waited; `state` is the
    resolved chain, whose conversation identity the refusal rows carry. The `enqueue_log` below is
    the served shape and stays exactly what it was: it runs on every path where an engine answered,
    which is everything this function was ever able to record.
    """
    # #258: `/v1` is bounded end to end. This read used to be a bare `request.body()`, so §7's ceiling
    # — which every dispatch path enforces through `_read_body` — stopped short of the relay routes,
    # and a reader of `docs/api.md` had no way to know. `POST /v1/responses/{id}/cancel` can carry a
    # body, the router buffers it and forwards it verbatim, and on a tunnel server it also travels the
    # frame path (§5). Same ceiling as any other request from this caller, keyless cap included.
    body = await _read_body(request, principal)
    try:
        handle = await client_for(server)
    except EngineKeyUnreadable as exc:
        # #247: the sticky target's stored credential is unreadable, so the engine is unreachable
        # regardless of the request. Named, not a bare 500 from a Fernet InvalidToken.
        answer = exc.as_openai_error()
        # A row for this too (#670): the router could not build the client for the machine that owns
        # this chain, which is the door failing, not the caller. `server_misconfigured` is already
        # §10's admission-answer class and the dispatch door writes it the same way.
        _record_sticky_refusal(principal, label, status=answer.status,
                               error_class=answer.code or "server_error", start=start,
                               resolved_model=resolved_model, state=state, server=server)
        raise answer from exc
    try:
        resp = await handle.client.request(method, path, headers=_forward_headers(request), content=body or None)
    except httpx.HTTPError as exc:
        await handle.release()
        # Same answer as the dispatch path's last rung: the kind of failure, not the transport's own text
        # (#613). A relay targets one named server, so this is the one place a caller already knows which
        # machine it asked — and the sentence still names none of it, because the engine's address is not
        # the caller's knowledge and the tunnel case names a server id.
        #
        # The reason, then, has to be written here (#650). This door has no candidate walk, so there is no
        # per-attempt `_record_failure` and no `last_error` chain: the `from exc` below goes to a handler
        # that renders a response without logging (`main.py`), and `enqueue_log` in the `finally` further
        # down only runs once an engine has answered. Without this line a chain whose machine went away
        # mid-conversation fails a read with a 502 naming nothing — and this is the *only* door that can
        # answer for an existing chain, so nothing else would ever see the failure either.
        # `route` is the template rather than the concrete path, for the reason `label` exists: the
        # response id is the caller's capability, and the operator's line does not need it to say which.
        get_logger("proxy").warning(
            "relay_transport_failure", server_id=server.id, server=server.name,
            model=resolved_model, method=method, route=label, error=repr(exc))
        # …and now a row too (#670), so the failure reaches the ledger as well as the log. The row
        # names no machine in `server_id`, deliberately: #133 keeps refusals out of per-server
        # statistics, which is what the fault-rate question on #670 is about. What it does name is the
        # machine in `relay_server_id` (#752) — the same fact this line carries, in the place an
        # operator reads rather than the place they shell out for, and the two agree because they are
        # written from one reading of one failure. The class is this refusal's own code, the
        # rule #432 states in general and the dispatch door's refusal sites follow.
        answer = _transport_failure_error(exc)
        _record_sticky_refusal(principal, label, status=answer.status,
                               error_class=answer.code or "server_error", start=start,
                               resolved_model=resolved_model, state=state, server=server)
        raise answer from exc
    except BaseException:
        # A cut, not a transport failure: `httpx.HTTPError` matched above, and the row and the operator
        # line in that arm belong to attempts that reached an engine. This one only gives the client
        # back — the reason #264 gives for the dispatch walk's own catch-all applies unchanged to a
        # door that holds a reused client instead of one it built itself (#529).
        await handle.release()
        raise
    try:
        status = resp.status_code
        return _passthrough_json(resp, resolved_model)
    finally:
        await handle.release()
        enqueue_log({
            "ts": utcnow(),  # #155: stamped at completion, not at the later bulk flush
            "key_id": principal.key_id, "user_id": principal.user_id, "server_id": server.id,
            "auth_source": _logged_auth_source(principal),  # #208: keyless traffic is named, not blank
            "model_requested": label, "model_resolved": resolved_model, "virtual_profile": None,
            "status": status, "error_class": None if status < 400 else "upstream_4xx",
            "latency_ms": int((time.monotonic() - start) * 1000), "ttft_ms": None,
            "key_priority": principal.priority, "request_priority": None, "streamed": False,
            "client_ip": principal.client_ip, "queue_wait_ms": None, "pin_state": "sticky",
            "model_status": None,
        })


async def _relay_chain(request: Request, principal: KeyPrincipal, db: AsyncSession,
                       response_id: str, method: str, suffix: str, label: str) -> Response:
    """Resolve one chain's machine and relay one request to it (§6.8) — the three state routes
    minus their differences.

    They share more than their method and path suffix: they share every way the door fails at a
    chain it holds, and since #670 each of those writes a row with the *route's* label and the
    *route's* clock. Keeping that pair in one place is what makes it true of a fourth route that
    does not exist yet, rather than a rule each handler has to remember.
    """
    start = time.monotonic()
    state, server = await _response_target(db, principal, response_id, label=label, start=start)
    return await _relay(request, principal, server, method,
                        f"/v1/responses/{response_id}{suffix}", state.model, label,
                        start=start, state=state)


@router.get("/responses/{response_id}")
async def retrieve_response(
    request: Request,
    response_id: str,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _relay_chain(request, principal, db, response_id, "GET", "",
                              "/v1/responses/{response_id}")


@router.delete("/responses/{response_id}")
async def delete_response(
    request: Request,
    response_id: str,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    resp = await _relay_chain(request, principal, db, response_id, "DELETE", "",
                              "/v1/responses/{response_id}")
    if resp.status_code < 400:
        await sticky.forget(response_id)  # the chain is gone upstream; drop it here too
    return resp


@router.post("/responses/{response_id}/cancel")
async def cancel_response(
    request: Request,
    response_id: str,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _relay_chain(request, principal, db, response_id, "POST", "/cancel",
                              "/v1/responses/{response_id}/cancel")


# --------------------------------------------------------------------------- catch-all
@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def unsupported_endpoint(path: str) -> Response:
    """Everything else under /v1 is outside this router's API surface (§5, docs/api.md).

    Answered in OpenAI's error format rather than FastAPI's `{"detail": "Not Found"}`, so an
    OpenAI SDK reports a real 404 for an endpoint the deployment does not offer instead of
    tripping over an unrecognised error shape. Registered last: every real route wins first.
    """
    raise OpenAIAPIError(
        404, f"This router does not support /v1/{path}", "invalid_request_error",
        code="endpoint_not_supported",
    )
