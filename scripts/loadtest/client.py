"""Load-test client for the router's OpenAI-compatible ``/v1`` surface (#92, #93).

A thin ``httpx`` client — no extra dependencies — that lists the models the router advertises and
then sends well-formed requests to them over the chat and embedding routes. It is shared by the
functional probe (sequential + random) and the stress / soak load generators, and owns one connection
pool so keep-alive / connection reuse is real rather than a new socket per request.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8000"

# Models whose id strongly implies an embeddings-only endpoint. A chat request against those would
# only manufacture a spurious failure, so they are routed to /v1/embeddings instead. This is a
# heuristic floor: the /v1/models *list* carries no capability flags (only the per-model retrieve
# does), so the id is the reliable signal available at enumerate time.
_EMBED_ID_RE = re.compile(
    r"(embed|bge|e5|gte|nomic|jina-embed|snowflake-arctic-embed|bce|mxbai|arctic-embed)", re.IGNORECASE,
)


@dataclass(frozen=True)
class ModelSpec:
    """One model to send to, carrying the **wire id** (`id`) and the chat-vs-embedding hint.

    `id` is what the request body says, so it is either the advertised namespaced public id
    (`2080ti/qwen3.5-2b`) or its bare, unqualified form (`qwen3.5-2b`) — the router resolves both,
    and the bare form is a different code path (`proxy.eligibility.resolve_candidates_full` matches
    it on every authorized server, then a uniquely-named profile). `bare` says which form `id` is;
    it is set by the caller that chose the form (#200) and stamped onto every outcome so a mixed run
    can split its report per form — a string test on the id cannot do that, because a bare HF-style
    id (`google/gemma-4-e2b`) contains a slash without being namespaced.
    """

    id: str
    owned_by: str = ""
    embedding: bool = False
    bare: bool = False
    # True for a virtual profile (`<username>/<profile>`). The list carries no capability flag for
    # it, so this is the advertised `created: 0` sentinel the router uses for profiles
    # (`proxy.router.list_models`) — a heuristic like `_EMBED_ID_RE`, and a concrete model's epoch
    # timestamp cannot collide with it. #200 uses it to build per-server lanes: `owned_by` is a
    # server name for a concrete model and an account username for a profile, and only the first
    # identifies a lane.
    profile: bool = False


def bare_id(public_id: str) -> str:
    """Drop the first path segment of a public id → the unqualified form the router resolves (#200).

    `2080ti/qwen3.5-2b` → `qwen3.5-2b`, `admin/fast` → `fast` (a virtual profile's bare name is
    resolved own-owner-first, then only when uniquely named), and
    `2080ti/google/gemma-4-e2b` → `google/gemma-4-e2b` (the router falls back to reading the whole
    remainder as an engine id). An id with no slash is already bare, so this is idempotent.
    """
    _, _, rest = public_id.partition("/")
    return rest or public_id


def bare_spec(spec: ModelSpec) -> ModelSpec:
    """The same model addressed by its bare, unqualified id (#200).

    Idempotent: a spec already stamped `bare` is returned unchanged, because the stamp — not a slash
    test — is what says which form the id is. Stripping twice would cut a second segment off an
    HF-style id (`google/gemma-4-e2b` → `gemma-4-e2b`), which is a different model.
    """
    if spec.bare:
        return spec
    return ModelSpec(id=bare_id(spec.id), owned_by=spec.owned_by, embedding=spec.embedding,
                     bare=True, profile=spec.profile)


def qualified_spec(spec: ModelSpec) -> ModelSpec:
    """The same model addressed by its advertised namespaced id — the form used before #200.

    Idempotent in the other direction: a spec already stamped namespaced is returned as written.
    """
    if not spec.bare:
        return spec
    return ModelSpec(id=public_id_of(spec), owned_by=spec.owned_by, embedding=spec.embedding,
                     bare=False, profile=spec.profile)


def public_id_of(spec: ModelSpec) -> str:
    """The advertised public id a spec came from.

    A bare spec keeps the prefix it was built with in `owned_by` (the server name for a concrete
    model, the profile owner's username for a virtual profile), so re-qualifying it is a join — the
    split of a namespaced id is loss-free, so this round-trips.
    """
    if not spec.bare:
        return spec.id
    return f"{spec.owned_by}/{spec.id}" if spec.owned_by else spec.id


@dataclass
class Outcome:
    """The result of exercising one model: which route was used, the outcome, and timing."""

    model_id: str
    endpoint: str
    ok: bool
    status_code: int = 0
    latency_ms: int = 0
    ttfb_ms: int | None = None
    error: str | None = None
    detail: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # #96: feature-mode extras — which single feature this request tested, and whether a
    # tool_calls response actually came back (the tool-calling mode's pass criterion).
    feature: str = ""
    tool_calls: bool = False
    # #97: reasoning-mode extras — answer length in chars, reasoning-text length in chars, and
    # reasoning tokens where the engine reports them (usage completion_tokens_details).
    content_chars: int = 0
    reasoning_chars: int = 0
    reasoning_tokens: int | None = None
    # #113: embeddings extras — vectors returned and their shared dimension, filled only after the
    # payload is validated (_post_json rejects structurally bad embeddings envelopes outright).
    embeddings: int = 0
    embed_dim: int = 0
    # #126: which transport this outcome came from — True when the request rode the SSE path.
    # Set only by _stream_chat (and the embeddings stream guard), so the load commands can split
    # latency/TTFB and error attribution per transport in a mixed `--stream-pct` run.
    streamed: bool = False
    # #200: which id form this request sent — True when the model was addressed bare (unqualified).
    # Stamped by the client from `ModelSpec.bare` on every outcome, synthetic ones included, so a
    # mixed `--bare-pct` run can split its report per form. It cannot be re-derived from the id: a
    # bare HF-style id like `google/gemma-4-e2b` contains a slash yet is not namespaced.
    bare: bool = False
    # #182: the router's `Retry-After` hint in seconds when the answer carried one (captured on
    # every non-200). batchsoak uses it to defer a refusal once before booking it as a phase
    # failure — measuring a protocol-compliant client instead of a worst-case one.
    retry_after_s: float | None = None

    @property
    def status_class(self) -> str:
        if not self.status_code:
            return "transport"
        return f"{self.status_code // 100}xx"


# #134 (run B2 evidence): the router's out-of-queue refusal classes — answers that are the router's
# own capacity decisions, not engine faults. The requestlog mirror of these is the #133 null-server
# refusal rows, so a run's availability bucket is countable on both sides of the ledger.


def _retry_after_s(resp: httpx.Response) -> float | None:
    """Parse a `Retry-After` seconds hint from an answer (#182). The router always emits the
    numeric-seconds form; an HTTP-date or malformed value is treated as no hint."""
    raw = resp.headers.get("retry-after")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


AVAILABILITY_CLASSES = {
    "model_unavailable", "model_warming", "model_load_failed", "model_swap_cooldown",
    "server_offline", "queue_full", "queue_timeout", "sticky_target_unavailable",
}
# Faults the router reports *about an engine*: it attempted dispatch and the engine/upstream failed.
_ENGINE_CLASSES = {"engine_error", "upstream_error"}


# #214: which failures are worth re-issuing on the *other* route. The flip exists because the
# advertised model list carries no capability flags — a model that answers on the other route is a
# probe mismatch, and that is a route-shape 4xx (this route rejected this payload). An admission
# refusal is not: the router has already said it has no capacity, so re-booking the request doubles
# the offered load on the server that just refused, can turn a queue refusal into a fabricated
# request-shape 4xx on the flipped route, and books only the flip's transport — run D measured 2.01
# refusal rows per client refusal for exactly this reason, on a fleet whose only real fault was
# `queue_full`.
_FLIP_NEVER = frozenset(AVAILABILITY_CLASSES | {"client_cancelled", "capability_not_supported"})
_ROUTE_SHAPE_ERRORS = ("invalid_request_error", "invalid_value", "unsupported_", "endpoint_not_supported",
                       "stream_not_supported_for_embeddings")
_TRANSPORT_ERRORS = ("transport_error", "stream_error", "stream_stall", "stall_guard", "worker_error")


def is_route_shape_failure(outcome: Outcome) -> bool:
    """True when a failed answer says this *route* was wrong, so retrying the other one is a test.

    Availability refusals (the #133 null-server family) and `client_cancelled` are terminal — they are
    the router's capacity answer, not a route signal. So is the #64 capability denial: every candidate
    already said `false`, so the other route has the same answer. A transport failure is terminal too —
    the request never reached a route to misclassify. Anything else that arrives as a 400 (with or
    without a router error code) is this route rejecting the payload, which is the case #113's
    bad-vector-shape retry needs.
    """
    if outcome.ok:
        return False
    base = (outcome.error or "").split("|", 1)[0]
    if base in _FLIP_NEVER or base.startswith(_TRANSPORT_ERRORS):
        return False
    if base.startswith(_ROUTE_SHAPE_ERRORS) or base == "http_400":
        return True
    return outcome.status_code == 400


def fault_bucket(outcome: Outcome) -> str:
    """Classify one failed outcome: "availability" | "engine" | "transport" | "request" | "other".

    Run B2 showed fleet *capacity loss* (503 queue_full / model_warming / server_offline, 504
    queue_timeout) being tallied together with engine failures (500/502) and client-side aborts —
    a healthy-but-full router then looked like a broken one. Class first (the router's own error
    code, stripping any `|first_route=…` decomposition suffix from #133-style reporting), then the
    status code: 503/504 the router itself emits are only ever admission refusals, 500/502 are only
    ever engine faults, and a 0 status means the client never saw a complete HTTP answer.
    """
    if outcome.ok:
        return "ok"
    base = (outcome.error or "").split("|", 1)[0]
    if base in AVAILABILITY_CLASSES:
        return "availability"
    if base in _ENGINE_CLASSES:
        return "engine"
    if base.startswith(("transport_error", "stream_error", "stall_guard", "worker_error")):
        return "transport"
    if outcome.status_code == 0:
        return "transport"
    if outcome.status_code in (503, 504) or base in ("http_503", "http_504"):
        return "availability"
    if 500 <= outcome.status_code < 600 or base.startswith("http_5"):
        return "engine"
    if 400 <= outcome.status_code < 500:
        return "request"
    return "other"


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile over samples; 0.0 when empty."""
    if not values:
        return 0.0
    ordered = sorted(values)
    k = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return float(ordered[k])


def _error_message(payload: dict | None) -> str:
    if not payload:
        return "no_json_body"
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or err.get("message") or "engine_error")
    return "engine_error"


def _payload_has_tool_calls(payload: dict | None) -> bool:
    """True when a chat completion response carries at least one tool call (#96 tool mode)."""
    if not isinstance(payload, dict):
        return False
    for choice in payload.get("choices") or []:
        if isinstance(choice, dict):
            message = choice.get("message")
            if isinstance(message, dict) and message.get("tool_calls"):
                return True
    return False


def _extract_embeddings(payload: Any, expected: int | None) -> tuple[int, int, str]:
    """Validate an OpenAI embeddings envelope (#113) — a 200 alone is not a passing embeddings test.

    The data list must carry at least one non-empty numeric vector, every vector the same length,
    and — when the request's `input` made the count knowable — exactly one vector per input.
    Returns (count, dim, error); error is "" when the payload is well-formed.
    """
    if not isinstance(payload, dict):
        return 0, 0, "bad_embeddings_payload:not_object"
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return 0, 0, "bad_embeddings_payload:no_embedding_data"
    dim: int | None = None
    for entry in data:
        if not isinstance(entry, dict):
            return 0, 0, "bad_embeddings_payload:bad_entry"
        vec = entry.get("embedding")
        if not isinstance(vec, list) or not vec:
            return 0, 0, "bad_embeddings_payload:missing_vector"
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in vec):
            return 0, 0, "bad_embeddings_payload:non_numeric_vector"
        if dim is None:
            dim = len(vec)
        elif len(vec) != dim:
            return 0, 0, "bad_embeddings_payload:ragged_dimensions"
    count = len(data)
    if expected is not None and count != expected:
        return count, dim or 0, f"bad_embeddings_payload:count_mismatch({count}!={expected})"
    return count, dim or 0, ""


def _extract_chat_answer(payload: Any) -> tuple[int, int, int | None]:
    """Pull (answer_chars, reasoning_chars, reasoning_tokens) out of a chat-completion payload.

    Reasoning text appears as message.reasoning (llama.cpp) or message.reasoning_content
    (DeepSeek-style); reasoning tokens as usage.completion_tokens_details.reasoning_tokens
    (OpenAI-style). Missing anywhere → zeros/None, which the reasoning mode reads as
    "engine does not expose reasoning depth", not as a fault.
    """
    if not isinstance(payload, dict):
        return 0, 0, None
    answer_chars = reasoning_chars = 0
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        for key, target in (("content", "answer"), ("reasoning", "reasoning"),
                           ("reasoning_content", "reasoning")):
            value = message.get(key)
            if isinstance(value, str):
                if target == "answer":
                    answer_chars += len(value)
                else:
                    reasoning_chars += len(value)
    usage = payload.get("usage")
    if isinstance(usage, dict):
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict) and isinstance(details.get("reasoning_tokens"), int):
            return answer_chars, reasoning_chars, details["reasoning_tokens"]
        if isinstance(usage.get("reasoning_tokens"), int):
            return answer_chars, reasoning_chars, usage["reasoning_tokens"]
    return answer_chars, reasoning_chars, None


def _accumulate_sse(
    raw: str, answer_chars: int, reasoning_chars: int,
    completion_tokens: int | None, reasoning_tokens: int | None,
) -> tuple[int, int, int | None, int | None]:
    """Fold one SSE data-chunk into the capture counters (#97 streaming reasoning mode)."""
    if not raw or raw == "[DONE]":
        return answer_chars, reasoning_chars, completion_tokens, reasoning_tokens
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return answer_chars, reasoning_chars, completion_tokens, reasoning_tokens
    if not isinstance(obj, dict):
        return answer_chars, reasoning_chars, completion_tokens, reasoning_tokens
    for choice in obj.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        for key, target in (("content", "answer"), ("reasoning", "reasoning"),
                           ("reasoning_content", "reasoning")):
            value = delta.get(key)
            if isinstance(value, str):
                if target == "answer":
                    answer_chars += len(value)
                else:
                    reasoning_chars += len(value)
    usage = obj.get("usage")
    if isinstance(usage, dict):
        if isinstance(usage.get("completion_tokens"), int):
            completion_tokens = usage["completion_tokens"]
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict) and isinstance(details.get("reasoning_tokens"), int):
            reasoning_tokens = details["reasoning_tokens"]
        elif isinstance(usage.get("reasoning_tokens"), int):
            reasoning_tokens = usage["reasoning_tokens"]
    return answer_chars, reasoning_chars, completion_tokens, reasoning_tokens


def _truncate(text: Any, limit: int = 180) -> str | None:
    if text is None:
        return None
    s = text if isinstance(text, str) else json.dumps(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _outcome(spec: ModelSpec, *args: Any, **kwargs: Any) -> Outcome:
    """Build one outcome for ``spec``, stamping its id form (#200).

    Every request path goes through here, so a mixed `--bare-pct` run cannot lose the stamp on a
    branch — the same class of gap #126 hit when the SSE success path dropped `streamed`.
    """
    kwargs.setdefault("bare", spec.bare)
    return Outcome(spec.id, *args, **kwargs)


class RouterClient:
    """Authenticated client for the router's OpenAI-compatible API."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        *,
        timeout: float = 60.0,
        max_connections: int = 20,
        verify: bool = True,
        stream_stall_s: float = 0.0,
    ) -> None:
        # #134: post-first-token SSE stall guard. It only bounds the gap *between* stream lines —
        # a queue-parked stream legitimately waits up to the full request timeout for its FIRST
        # chunk, so the guard arms after time-to-first-byte. 0 disables it.
        self._stream_stall_s = max(0.0, stream_stall_s)
        limits = httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections)
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            timeout=httpx.Timeout(timeout),
            limits=limits,
            verify=verify,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> RouterClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def list_models(self) -> list[ModelSpec]:
        """Enumerate every model this key may route to (concrete + virtual profiles)."""
        resp = await self._http.get("/v1/models")
        resp.raise_for_status()
        data = resp.json().get("data", [])
        specs = [
            ModelSpec(
                id=str(entry["id"]),
                owned_by=str(entry.get("owned_by", "")),
                embedding=bool(_EMBED_ID_RE.search(str(entry.get("id", "")))),
                profile=entry.get("created") == 0,
            )
            for entry in data
            if isinstance(entry, dict) and entry.get("id")
        ]
        specs.sort(key=lambda s: s.id)
        return specs

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        """Send one well-formed request to ``spec`` on the appropriate route."""
        if spec.embedding:
            return await self._post_json(spec, "/v1/embeddings", {"model": spec.id, "input": prompt})
        body = {
            "model": spec.id,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1,
        }
        if stream:
            return await self._stream_chat(spec, body)
        return await self._post_json(spec, "/v1/chat/completions", body)

    async def send_feature(
        self, spec: ModelSpec, *, feature: str, body: dict[str, Any], stream: bool, capture: bool = False,
    ) -> Outcome:
        """Send one pre-shaped **feature body** (#96/#97) on the model's own route, flagged with its feature.

        The caller (features.py / reasoning.py / batchsoak.py) owns the body — and with #113 the body
        must match the route the spec selects: an embedding-flagged spec posts to `/v1/embeddings`
        (an `input` body, validated like `send` does), everything else to `/v1/chat/completions`.
        Embeddings have no streaming form, so `stream=True` on an embedding spec is a clean
        request-shape rejection rather than a bogus HTTP attempt. The client just executes the body
        on the chosen transport and annotates the outcome (tool_calls detection works for both JSON
        and SSE responses). ``capture`` additionally parses the SSE deltas for the reasoning mode's
        char/token columns (#97).
        """
        if spec.embedding and stream:
            return _outcome(spec, "/v1/embeddings", False,
                           error="stream_not_supported_for_embeddings", feature=feature, streamed=True)
        if spec.embedding:
            return await self._post_json(spec, "/v1/embeddings", body, feature=feature)
        if stream:
            return await self._stream_chat(spec, {**body, "stream": True}, feature=feature, capture=capture)
        return await self._post_json(spec, "/v1/chat/completions", body, feature=feature)

    async def _post_json(
        self, spec: ModelSpec, endpoint: str, body: dict[str, Any], *, feature: str = "",
    ) -> Outcome:
        start = time.perf_counter()
        try:
            resp = await self._http.post(endpoint, json=body)
        except httpx.HTTPError as exc:
            return _outcome(spec, endpoint, False, error=f"transport_error:{exc.__class__.__name__}",
                           feature=feature)
        latency_ms = int((time.perf_counter() - start) * 1000)
        try:
            payload = resp.json()
        except (json.JSONDecodeError, ValueError):
            payload = None
        if resp.status_code == 200:
            usage = (payload or {}).get("usage") if isinstance(payload, dict) else None
            usage = usage if isinstance(usage, dict) else {}
            embeddings = embed_dim = 0
            if endpoint == "/v1/embeddings":
                # #113: validate the vector envelope, not just the status — the request's `input`
                # fixes how many vectors the response must carry.
                raw_input = body.get("input")
                expected = 1 if isinstance(raw_input, str) else (len(raw_input) if isinstance(raw_input, list) else None)
                embeddings, embed_dim, payload_error = _extract_embeddings(payload, expected)
                if payload_error:
                    return _outcome(spec, endpoint, False, resp.status_code, latency_ms,
                                   error=payload_error, feature=feature)
            answer_chars, reasoning_chars, reasoning_tokens = _extract_chat_answer(payload)
            return _outcome(
                spec, endpoint, True, resp.status_code, latency_ms,
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
                feature=feature, tool_calls=_payload_has_tool_calls(payload),
                content_chars=answer_chars, reasoning_chars=reasoning_chars,
                reasoning_tokens=reasoning_tokens,
                embeddings=embeddings, embed_dim=embed_dim,
            )
        return _outcome(
            spec, endpoint, False, resp.status_code, latency_ms,
            error=_error_message(payload), detail=_truncate((payload or {}).get("error") if payload else resp.text),
            feature=feature, retry_after_s=_retry_after_s(resp),
        )

    async def _stream_chat(
        self, spec: ModelSpec, body: dict[str, Any], *, feature: str = "", capture: bool = False,
    ) -> Outcome:
        """Exercise the SSE streaming path and measure time-to-first-byte (keep-alive under stream).

        ``capture`` (#97) parses each data-chunk so the reasoning mode gets answer/reasoning char
        counts and usage when the engine emits it; it stays off for stress/soak so the high-rate
        paths keep their raw-line cost.
        """
        endpoint = "/v1/chat/completions"
        body = {**body, "stream": True}
        start = time.perf_counter()
        ttfb_ms: int | None = None
        chunks = 0
        tool_calls = False
        answer_chars = reasoning_chars = 0
        completion_tokens: int | None = None
        reasoning_tokens: int | None = None
        try:
            async with self._http.stream("POST", endpoint, json=body) as resp:
                if resp.status_code != 200:
                    payload_text = (await resp.aread()).decode("utf-8", "replace")
                    return _outcome(spec, endpoint, False, resp.status_code,
                                   int((time.perf_counter() - start) * 1000), error=f"http_{resp.status_code}",
                                   feature=feature, detail=_truncate(payload_text), streamed=True,
                                   retry_after_s=_retry_after_s(resp))
                line_iter = resp.aiter_lines().__aiter__()
                while True:
                    try:
                        # #134: once the first delta arrived, an idle gap is a wedged engine, not a
                        # slow queue — bound it far tighter than the request timeout so a stalled
                        # stream frees its worker slot instead of burning the full `--timeout`.
                        if self._stream_stall_s > 0 and ttfb_ms is not None:
                            line = await asyncio.wait_for(line_iter.__anext__(), timeout=self._stream_stall_s)
                        else:
                            line = await line_iter.__anext__()
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        return _outcome(spec, endpoint, False, 0,
                                       int((time.perf_counter() - start) * 1000), ttfb_ms=ttfb_ms,
                                       error=f"stream_stall_timeout({self._stream_stall_s:.1f}s)",
                                       feature=feature, detail=f"chunks={chunks}", streamed=True)
                    if not line:
                        continue
                    if ttfb_ms is None:
                        ttfb_ms = int((time.perf_counter() - start) * 1000)
                    chunks += 1
                    if '"tool_calls"' in line:  # SSE delta carrying a tool call (#96 tool mode)
                        tool_calls = True
                    if capture and line.startswith("data:"):
                        answer_chars, reasoning_chars, completion_tokens, reasoning_tokens = _accumulate_sse(
                            line[5:].strip(), answer_chars, reasoning_chars, completion_tokens, reasoning_tokens,
                        )
                    if line.startswith("data:") and "[DONE]" in line:
                        break
        except httpx.HTTPError as exc:
            return _outcome(spec, endpoint, False, error=f"stream_error:{exc.__class__.__name__}",
                           feature=feature, streamed=True)
        latency_ms = int((time.perf_counter() - start) * 1000)
        return _outcome(spec, f"{endpoint} (stream)", True, 200, latency_ms, ttfb_ms=ttfb_ms,
                       detail=f"chunks={chunks}", feature=feature, tool_calls=tool_calls,
                       completion_tokens=completion_tokens, content_chars=answer_chars,
                       reasoning_chars=reasoning_chars, reasoning_tokens=reasoning_tokens, streamed=True)
