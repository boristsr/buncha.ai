"""Wire adapters — the per-protocol seam of the proxy hot path (docs/extensibility.md §6
Seam B, #192).

The request lifecycle in ``proxy.router`` is protocol-pluggable at exactly the points this
module answers: which engine-side path to POST to (``upstream_path``), how to pull
(prompt, completion, cached) tokens out of a relayed SSE stream (``scan_stream_usage``), how
the stored engine key is presented to the engine (``engine_auth_headers``), which model name a
2xx JSON response reports back (``echo_model``), what a dying stream injects as a terminal
frame (``stream_error_event``), and — through ``proxy.protocols`` + eligibility — which
servers speak the client's protocol at all (the last three hooks landed with #163 Phases 2–3).

v1 implements **same-protocol pass-through** only:

- ``openai`` is today's verbatim passthrough — the shipped helpers moved here unchanged,
  OpenAI request bodies are forwarded byte-for-byte, and non-stream usage was always parsed
  by ``_usage_pair`` / ``_extract_cached_tokens``. The Responses door inside this protocol
  relays on it too, but it reports stream usage nested inside its ``response.completed``
  event, so that path gets a family-scoped stream reader instead of the chat scanner (#224).
- ``anthropic`` forwards ``/v1/messages`` bodies and responses unchanged; its scanner reads
  Anthropic's own usage events (``message_start`` / ``message_delta``), which the engine
  emits natively — the router injects nothing and strips nothing on a Messages stream
  (the #159 injection machinery is gated to the OpenAI chat/completions paths).
  Non-stream usage lands on the §8 mapping of docs/anthropic.md (#163 Phase 5): both wires
  extract through ``WireAdapter.usage``, the OpenAI adapter keeps the shipped
  ``_usage_pair`` / ``_extract_cached_tokens`` reading, and the Anthropic adapter folds
  ``cache_creation_input_tokens`` into prompt_tokens beside the ``cache_read`` → cached
  reading both wires already share.

Cross-protocol pairs (OpenAI client → Anthropic-speaking engine or vice versa) never reach
an adapter: candidate eligibility resolves them as *no route* (404 like a genuinely unknown
model). Selection is therefore keyed by the endpoint's protocol, and every endpoint protocol
must have an adapter here — a ``WireAdapter`` is added alongside the engine adapters
(``proxy/engines/``, Seam A) whenever ``proxy/protocols.py`` gains a protocol.

Body *translation* (mapping another protocol's request/response fields onto OpenAI's) is
deliberately absent: translation was deferred as a separate decision in the #163 review, so
the first translating adapter will grow the request/response hooks when — and if — it exists.
"""
from __future__ import annotations

import json
from collections.abc import Callable

from .errors import stream_failure_message
from .protocols import ANTHROPIC, OPENAI


def _extract_cached_tokens(usage: dict) -> int | None:
    """Cached input tokens from an engine usage object, or None when not reported.

    Handles the shapes engines actually emit: OpenAI / vLLM nest them under
    ``prompt_tokens_details.cached_tokens`` and the Responses API under
    ``input_tokens_details.cached_tokens`` (#159); some engines put ``cached_tokens`` at the
    top level; Anthropic-style usage reports them as ``cache_read_input_tokens``. A reported 0
    is kept (it means "nothing was cached"), so it stays distinct from None ("unknown").
    """
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
            if isinstance(cached, int):
                return cached
    top = usage.get("cached_tokens")
    if isinstance(top, int):
        return top
    read = usage.get("cache_read_input_tokens")
    if isinstance(read, int):
        return read
    return None


def _usage_pair(usage: dict) -> tuple[int | None, int | None]:
    """(prompt, completion) from an engine usage object, covering both OpenAI spellings.

    Chat-completion usage reports ``prompt_tokens`` / ``completion_tokens``; the Responses API
    reports ``input_tokens`` / ``output_tokens`` (#159), and some engines report both spellings
    in one object (omlx does) — the chat spellings win so recorded rows stay consistent across
    engines. Absent, null, or non-int values stay None: "the engine did not report" must never
    become a fabricated 0, the same contract #66 set for cached input.
    """
    out: list[int | None] = []
    for chat_key, responses_key in (("prompt_tokens", "input_tokens"),
                                    ("completion_tokens", "output_tokens")):
        v = usage.get(chat_key)
        if not isinstance(v, int):
            v = usage.get(responses_key)
        out.append(v if isinstance(v, int) else None)
    return out[0], out[1]


def _scan_sse_usage(chunk: bytes) -> tuple[int | None, int | None, int | None]:
    """Best-effort (prompt, completion, cached) token capture from an SSE chunk.

    Only OpenAI streams that emit a usage object (``stream_options.include_usage``, or
    whatever verified engines emit after the router injects it — #159) carry it; everything
    else is skipped defensively so passthrough stays byte-for-byte.
    """
    prompt = completion = cached = None
    for line in chunk.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[len(b"data:"):].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except (ValueError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        usage = obj.get("usage")
        if isinstance(usage, dict):
            p, c = _usage_pair(usage)
            if p is not None:
                prompt = p
            if c is not None:
                completion = c
            cached_tokens = _extract_cached_tokens(usage)
            if cached_tokens is not None:
                cached = cached_tokens
    return prompt, completion, cached


# The Responses family's generation paths. Which family a client path belongs to is wire
# knowledge, so it lives here: this is the seam that decides how that door's stream is read (#224).
RESPONSES_FAMILY = frozenset({"/v1/responses", "/v1/responses/compact"})

# The one Responses event that carries token counts: the terminal event's `response` object holds
# the whole completed response, `usage` included.
_RESPONSES_COMPLETED = "response.completed"

# Upper bound on one `data:` line the Responses reader will reassemble from split TCP chunks. That
# frame carries the entire response object, so on a long output it is far bigger than a chunk; past
# this bound the reader abandons the line rather than buffering a stream without limit.
_MAX_RESPONSES_LINE = 4 * 1024 * 1024


def _responses_usage_line(line: bytes) -> dict | None:
    """The usage object inside a `response.completed` data line, or None when the line has none.

    Only that event answers. `response.failed` and `response.incomplete` carry a response whose
    usage is not final, and deriving counts from a half-finished response is exactly what #66
    forbids: an unreported field must stay NULL, not become a number nobody measured.
    """
    line = line.strip()
    if not line.startswith(b"data:"):
        return None
    payload = line[len(b"data:"):].strip()
    if not payload or payload == b"[DONE]":
        return None
    try:
        obj = json.loads(payload)
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict) or obj.get("type") != _RESPONSES_COMPLETED:
        return None
    response = obj.get("response")
    if not isinstance(response, dict):
        return None
    usage = response.get("usage")
    return usage if isinstance(usage, dict) else None


class ResponsesStreamScanner:
    """One in-flight stream's usage read for the Responses API (#224).

    The Responses door relays on the OpenAI wire (#163), but it reports token counts differently:
    there is no top-level ``usage`` event, the counts arrive once at the end inside
    ``event["response"]["usage"]``, spelled ``input_tokens`` / ``output_tokens`` with
    ``input_tokens_details.cached_tokens`` for the cached part. Reading them through
    ``_usage_pair`` / ``_extract_cached_tokens`` keeps both spellings in one place — that shared
    read is what makes the JSON body of the same request and its stream land on the same numbers.

    A stateful reader because the frame that carries the counts is big: `response.completed` holds
    the entire response object, so its single ``data:`` line routinely spans several TCP chunks. A
    chunk-split line is held as a tail and finished on the next chunk, which is how the same stream
    stays readable on a real engine instead of only in a test that hands the event over in one piece.

    Last reported value wins per field, like the ledger's usage hook, and a field the engine never
    sent stays None (#66). The relay is untouched: this reads the bytes, it does not edit them, so
    the client receives the engine's stream byte-for-byte with the completed event intact.
    """

    def __init__(self) -> None:
        self._tail = b""
        self._usage: tuple[int | None, int | None, int | None] = (None, None, None)

    def __call__(self, chunk: bytes) -> tuple[int | None, int | None, int | None]:
        data = self._tail + chunk
        lines = data.split(b"\n")
        # The last piece is a whole line only when the chunk ended on a newline; otherwise it is
        # the start of a line the next chunk finishes.
        self._tail = b"" if data.endswith(b"\n") else lines.pop()
        if len(self._tail) > _MAX_RESPONSES_LINE:
            self._tail = b""
        for line in lines:
            usage = _responses_usage_line(line)
            if usage is None:
                continue
            prompt, completion = _usage_pair(usage)
            cached = _extract_cached_tokens(usage)
            seen_prompt, seen_completion, seen_cached = self._usage
            self._usage = (
                prompt if prompt is not None else seen_prompt,
                completion if completion is not None else seen_completion,
                cached if cached is not None else seen_cached,
            )
        return self._usage


def _anthropic_usage(usage: dict) -> tuple[int | None, int | None, int | None]:
    """§8 mapping (docs/anthropic.md) for one Anthropic usage object.

    ``input_tokens`` → prompt, ``cache_read_input_tokens`` → cached, ``output_tokens`` →
    completion — with ``cache_creation_input_tokens`` folded into the prompt: Anthropic bills
    cache *writes* at a 1.25x premium the router's two-price model (base in / cached in)
    cannot express, so they bill as ordinary input (the documented approximation). A field
    the engine does not report stays None — never a fabricated 0 (#66).
    """
    prompt, completion = _usage_pair(usage)
    cache_write = usage.get("cache_creation_input_tokens")
    if prompt is not None and isinstance(cache_write, int) and not isinstance(cache_write, bool):
        prompt += cache_write
    return prompt, completion, _extract_cached_tokens(usage)


# The Messages API's own usage counters. The stream merge tracks these raw names rather than
# the derived triple, so a later partial event cannot erase a counter only an earlier one sent.
_USAGE_COUNTERS = ("input_tokens", "cache_creation_input_tokens",
                   "cache_read_input_tokens", "output_tokens")


def _merge_anthropic_usage(counters: dict[str, int | None], usage: dict) -> None:
    """Fold one Messages usage object into a stream's running counters (#198).

    Last reported value wins per counter, like the ledger's usage hook — but on the engine's
    raw counters instead of the §8-mapped triple, because one Messages stream reports the same
    counters twice in different shapes. ``message_start`` carries the input side (on a
    spec-following engine it is the *only* copy of ``cache_read_input_tokens`` and
    ``cache_creation_input_tokens``), while ``message_delta`` carries the final
    ``output_tokens`` and often repeats ``input_tokens`` *without* the cache fields — oMLX does
    exactly that. Merging derived triples lets that partial repeat overwrite a prompt that had
    already folded the cache write in, and is precisely how streamed rows lost cache usage.
    Counters cannot double-count: two views of the same counter are the same number, not two
    numbers to add, so the merge takes the value rather than summing.
    """
    for key in _USAGE_COUNTERS:
        v = usage.get(key)
        if isinstance(v, int) and not isinstance(v, bool):
            counters[key] = v


def _anthropic_from_counters(counters: dict[str, int | None]) -> tuple[int | None, int | None, int | None]:
    """§8 mapping over merged counters — the same rule as ``_anthropic_usage``, one field each.

    An unreported counter stays None, so a stream whose engine never mentions cache usage ends
    up NULL rather than 0 (#66), exactly as the non-stream path does.
    """
    prompt = counters.get("input_tokens")
    cache_write = counters.get("cache_creation_input_tokens")
    if prompt is not None and isinstance(cache_write, int) and not isinstance(cache_write, bool):
        prompt += cache_write
    return prompt, counters.get("output_tokens"), counters.get("cache_read_input_tokens")


def _scan_anthropic_sse_usage(chunk: bytes,
                              counters: dict[str, int | None] | None = None,
                              ) -> tuple[int | None, int | None, int | None]:
    """Best-effort (prompt, completion, cached) token capture from an Anthropic SSE chunk.

    The Messages API reports usage in its own protocol events, which a passthrough relay
    must not touch: ``message_start`` nests the input counts inside ``message.usage``
    (``input_tokens``, ``cache_read_input_tokens``, and an initial ``output_tokens``), and
    ``message_delta`` carries a top-level ``usage`` with the final ``output_tokens`` total.
    Whatever the engine sent wins — the router never injects or strips on this wire.

    ``counters`` is the running per-stream view (#198): usage arrives split across events *and*
    across TCP chunks, so the hot path passes the adapter's per-request dictionary in and gets
    the merged reading back. Without it the scan is single-chunk, which is all a one-frame
    stream (and the unit tests) need.
    """
    merged = counters if counters is not None else {}
    for line in chunk.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[len(b"data:"):].strip()
        if not payload:
            continue
        try:
            obj = json.loads(payload)
        except (ValueError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        usage: dict | None = None
        if obj.get("type") == "message_start":
            message = obj.get("message")
            if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                usage = message["usage"]
        elif isinstance(obj.get("usage"), dict):
            usage = obj["usage"]  # message_delta (and any future top-level usage event)
        if usage is None:
            continue
        _merge_anthropic_usage(merged, usage)
    return _anthropic_from_counters(merged)


def _sse_error_event(exc: BaseException) -> bytes:
    """Terminal OpenAI-shaped error frame for a relayed stream that died mid-flight.

    Moved out of ``proxy.router`` verbatim (#163 Phase 3) so the decision of *whether* a
    dying stream gets such a frame is per-wire, like everything else here. Its message names the
    kind of failure and quotes no transport (#613), via :func:`proxy.errors.stream_failure_message`
    — the same sentence a realtime turn closes with, which had the identical leak until #650.
    """
    payload = {"error": {
        "message": f"upstream stream failed: {stream_failure_message(exc)}",
        "type": "upstream_error", "code": "stream_error", "param": None,
    }}
    return ("data: " + json.dumps(payload) + "\n\n").encode("utf-8")


class WireAdapter:
    """What the hot path asks the wire: engine-side path, usage reads (stream and
    non-stream), engine credentials, response echo name, dying-stream frame.

    One stateless instance per protocol. Body transforms are absent by design in the
    pass-through era (see module docstring).
    """

    protocol: str

    def upstream_path(self, path: str) -> str:
        """Engine-side path to POST to for the client's request path.

        Same-protocol pass-through pairs forward on the client's own path; only a
        translating pair would remap it (e.g. OpenAI chat onto an engine's messages route).
        """
        return path

    def scan_stream_usage(self, chunk: bytes) -> tuple[int | None, int | None, int | None]:
        """(prompt, completion, cached) from one relayed SSE chunk; all None when absent.

        Deliberately stateless: a chunk that carries no usage says nothing about the rest of
        the stream. The hot path uses ``stream_usage_scanner``, which carries the wire's own
        running view across chunks.
        """
        return _scan_sse_usage(chunk)

    def stream_usage_scanner(self, path: str = "") -> Callable[[bytes], tuple[int | None, int | None, int | None]]:
        """A scanner bound to ONE in-flight stream (#198), so concurrent requests never share usage.

        ``path`` is the client's request path: a door inside a protocol can report usage in its own
        shape, and the Responses family within the OpenAI protocol is exactly that case (#224).
        The OpenAI wire needs no running view for chat and completions: its usage object arrives
        complete in a single chunk (#159's ``stream_options.include_usage``), and the ledger hook
        already keeps the last reported value per field. A wire or door that splits usage across
        events overrides this.
        """
        return self.scan_stream_usage

    def usage(self, payload: dict) -> tuple[int | None, int | None, int | None]:
        """(prompt, completion, cached) from a non-streaming JSON response body
        (§8, #163 Phase 5).

        The OpenAI reading is shipped behavior: ``prompt_tokens`` / ``completion_tokens``
        (with the Responses-API spellings aliased) plus the nested-or-top-level
        ``cached_tokens`` (#159). An unreported field stays None (#66).
        """
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return None, None, None
        prompt, completion = _usage_pair(usage)
        return prompt, completion, _extract_cached_tokens(usage)

    def engine_auth_headers(self, key: str) -> dict[str, str]:
        """Engine-side credential headers for this wire (#163 Phase 2).

        ``Server.engine_api_key_enc`` is protocol-neutral storage; the wire decides how the
        engine expects the key. OpenAI convention is Bearer — shipped behavior.
        """
        return {"Authorization": f"Bearer {key}"}

    def echo_model(self, requested: str | None, resolved: str | None) -> str | None:
        """Which model name a 2xx JSON response reports back to the client (#163 Phase 2).

        OpenAI ships the resolved concrete id (useful when a profile picked the copy).
        The Anthropic wire echoes the name the client *asked for*, so a profile-alias
        request (docs/anthropic.md §10) round-trips under the client's own name while
        RequestLog still records the concrete resolution for analytics.
        """
        return resolved

    def stream_error_event(self, exc: BaseException) -> bytes | None:
        """Frame injected when an engine's relayed stream dies mid-flight (#163 Phase 3).

        The OpenAI wire ships a terminal error event so clients record the failure as an
        SSE event rather than a truncated connection — shipped behavior, unchanged.
        """
        return _sse_error_event(exc)


class OpenAIWireAdapter(WireAdapter):
    """Today's OpenAI passthrough, unchanged: every hook is the shipped behavior.

    One door inside this protocol reports usage in its own shape: the Responses family has no
    top-level usage event, so its stream gets the family-scoped reader (#224) while chat and
    completions keep the shipped scanner, which is what #159's injected usage chunk is read by.
    """

    protocol = OPENAI

    def stream_usage_scanner(self, path: str = "") -> Callable[[bytes], tuple[int | None, int | None, int | None]]:
        if path in RESPONSES_FAMILY:
            return ResponsesStreamScanner()
        return self.scan_stream_usage


class AnthropicWireAdapter(WireAdapter):
    """Anthropic Messages passthrough: same path both directions, usage read from the
    engine's own ``message_start`` / ``message_delta`` events on streams and the §8
    mapping on JSON bodies, no injection, no stripping, and no synthesized frame when a
    stream dies (§6)."""

    protocol = ANTHROPIC

    def scan_stream_usage(self, chunk: bytes) -> tuple[int | None, int | None, int | None]:
        return _scan_anthropic_sse_usage(chunk)

    def stream_usage_scanner(self, path: str = "") -> Callable[[bytes], tuple[int | None, int | None, int | None]]:
        # Usage lands in two events *and* two chunks: message_start carries the input side (and
        # the only cache counters on a spec-following engine), message_delta the final output —
        # sometimes repeating input without the cache fields (#198: that partial view used to
        # clobber the cached count and the cache-write fold). One dictionary per stream merges
        # them by counter, so neither copy is added twice and neither clobbers the other.
        counters: dict[str, int | None] = {}
        return lambda chunk: _scan_anthropic_sse_usage(chunk, counters)

    def usage(self, payload: dict) -> tuple[int | None, int | None, int | None]:
        # §8: input → prompt (with cache *writes* folded in — the 1.25x write premium is
        # unexpressible in the router's two-price model, documented approximation),
        # cache_read → cached, output → completion.
        usage = payload.get("usage")
        return _anthropic_usage(usage) if isinstance(usage, dict) else (None, None, None)

    def engine_auth_headers(self, key: str) -> dict[str, str]:
        # Anthropic-compat engines authenticate differently per project: LM Studio reads
        # x-api-key, llama.cpp --api-key checks Authorization. Injecting both lets one
        # stored engine key serve either convention.
        return {"x-api-key": key, "Authorization": f"Bearer {key}"}

    def echo_model(self, requested: str | None, resolved: str | None) -> str | None:
        # Claude-style clients ask for alias names (docs/anthropic.md §10); the response
        # must come back under the name the client sent, not the concrete copy the pool
        # picked. Engine-side bodies still carry the resolved id (§2 asymmetry).
        return requested if requested is not None else resolved

    def stream_error_event(self, exc: BaseException) -> bytes | None:
        # §6 (docs/anthropic.md): the Anthropic wire synthesizes no error events in v1.
        # A dying engine ends the stream where it stopped; an Anthropic SDK reads the
        # truncation as a connection failure — which is exactly what happened. Injecting
        # an OpenAI-shaped frame into a Messages stream would only corrupt it.
        return None


WIRES: dict[str, WireAdapter] = {
    adapter.protocol: adapter for adapter in (OpenAIWireAdapter(), AnthropicWireAdapter())
}


def wire_for(protocol: str) -> WireAdapter:
    """The adapter for an endpoint protocol.

    Keyed strictly: an endpoint whose protocol has no adapter here is a wiring bug, and the
    KeyError is the honest failure. Every protocol in ``protocols.KNOWN_PROTOCOLS`` must gain
    an adapter in the same change that adds it.
    """
    return WIRES[protocol]
