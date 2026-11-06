"""Fake OpenAI-compatible engine for router throughput and priority tests (#166).

A tiny echo engine so the load-test suite can stress the router's throughput and priority
behavior without real LLM backends (CI-friendly, no GPU, reproducible benchmarks). It is a
*server fixture*, not part of the load client: unlike the pure-``httpx`` commands it uses the
workspace's FastAPI/uvicorn — the same serving stack real engines run on.

What it implements:

- ``POST /v1/chat/completions`` and ``POST /v1/completions`` — the completion content is the
  request's prompt text (prefixed with the requested model name), so responses are checkable
  without an LLM.
- ``GET /v1/models`` — advertises the configured model ids; this is also the router's health
  probe shape (§11), and the OpenAI shape discovery/fingerprinting expects.
- Configurable wall-clock latency per request (``--latency-ms`` plus optional uniform
  ``--jitter-ms``) via ``asyncio.sleep`` — independent of token counts, so throughput tests
  control queue pressure directly.
- OpenAI-format ``usage`` with exact, deterministic counts: prompt tokens = word count of the
  prompt text; completion tokens = word count of the completion. When the request asks for
  ``max_tokens``/``max_completion_tokens``, the completion is truncated/padded with filler
  words to land on *exactly* ``min(requested, --max-echo-tokens)`` words — so benchmarks get
  predictable output sizes (a ``max_tokens: 1`` warmth probe (#103) also answers in 1 token).
- Streaming (SSE) and non-streaming. Streaming emits delta chunks, a ``finish_reason: stop``
  chunk, an OpenAI-shaped usage chunk when ``stream_options.include_usage`` is set, then
  ``data: [DONE]``; ``--stream-chunk-ms`` paces chunks so streams occupy slots for a realistic
  duration. ``--no-stream`` makes the engine refuse ``stream: true`` (400) to exercise router
  error handling.

Run one instance per port (4–6 instances make a small fake fleet)::

    python -m scripts.loadtest.fake_engine --port 8101 --models fake-fast --latency-ms 50
    python -m scripts.loadtest.fake_engine --port 8102 --models fake-slow --latency-ms 500

Then register each with the router in direct mode (the create runs health + discovery)::

    curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
      -d '{"name":"fake1","connect_mode":"direct","engine_url":"http://127.0.0.1:8101",
           "max_concurrent":8}' \
      http://127.0.0.1:8000/admin/api/v1/servers

See ``README.md`` ("Fake engine fleet") for a worked fleet + stress recipe. Stopping an
instance mid-test exercises failover exactly like a dead GPU node.

Token counts are word counts (whitespace-split), not tokenizer-exact — that is deliberate: the
fixture tests the router's accounting and routing, not tokenizer fidelity.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

# Filler used to pad a completion to the requested token target.
_FILLER = ["lorem", "ipsum", "dolor", "sit", "amet", "consectetur", "adipiscing", "elit", "sed", "do", "eiusmod", "tempor", "incididunt", "ut", "labore", "et", "dolore", "magna", "aliqua", "enim", "ad", "minim", "veniam", "quis", "nostrud"]

# Process-wide configuration for the app instance (set via configure() / CLI).
CONFIG: dict[str, Any] = {
    "models": ["fake-echo"],
    "latency_ms": 0.0,
    "jitter_ms": 0.0,
    "max_echo_tokens": 2048,
    "stream_chunk_ms": 0.0,
    "streaming": True,
}

app = FastAPI(title="fake-engine", docs_url=None, redoc_url=None)


def configure(**kw: Any) -> None:
    """Set the fake engine's behavior (used by the CLI and by tests)."""
    for k, v in kw.items():
        if k not in CONFIG:
            raise KeyError(f"unknown fake-engine setting {k!r}")
        CONFIG[k] = v


def _tokens(text: str) -> int:
    """Token heuristic: words (whitespace-split). Deterministic, dependency-free."""
    return len(text.split())


async def _parse(request: Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise OpenAIError(400, "body is not valid JSON", "invalid_request_error") from None
    if not isinstance(body, dict):
        raise OpenAIError(400, "body must be a JSON object", "invalid_request_error")
    return body


class OpenAIError(Exception):
    """An OpenAI-shaped error envelope. Shared with `sim_engine` (#370)'s fork of this fixture.

    `code` and `headers` default to None so the echo fixture's own refusals stay byte-for-byte what
    #166's tests assert; the fork needs both because a capacity refusal is only useful to a retry
    loop if it carries the router's own `code` and `Retry-After` (#312's backoff, #362's drain hint).
    """

    def __init__(
        self, status: int, message: str, type_: str,
        code: str | None = None, headers: dict[str, str] | None = None,
    ) -> None:
        self.status, self.message, self.type_ = status, message, type_
        self.code, self.headers = code, headers


@app.exception_handler(OpenAIError)
async def _openai_error_handler(_: Request, exc: OpenAIError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"message": exc.message, "type": exc.type_, "param": None, "code": exc.code}},
        headers=exc.headers,
    )


def _prompt_text(body: dict, *, completion_style: bool) -> str:
    """Flatten the request's prompt to plain text (chat messages or completion prompt(s))."""
    if completion_style:
        prompt = body.get("prompt", "")
        if isinstance(prompt, list):
            prompt = "\n".join(str(p) for p in prompt)
        return str(prompt)
    parts: list[str] = []
    for msg in body.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):  # multimodal-style: take the text parts only
            parts.extend(
                str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text"
            )
    return "\n".join(p for p in parts if p)


def _completion_text(model: str, prompt: str, requested_max: int | None,
                     max_echo_tokens: int | None = None) -> str:
    """Echo content with the model name prefix.

    No requested max → the exact full echo (ticket semantics: output tokens = echo length).
    A requested max → cut/pad with filler words to land on exactly ``min(requested,
    --max-echo-tokens)`` words, so benchmark output sizes are predictable.

    `max_echo_tokens` defaults to this module's configured cap; `sim_engine` (#370) passes its own
    per-profile value instead of sharing the echo fixture's process-wide CONFIG.
    """
    base = f"[{model}] {prompt}" if prompt else f"[{model}]"
    base_words = base.split()
    if requested_max is None:
        return " ".join(base_words)
    cap = max(1, min(requested_max, CONFIG["max_echo_tokens"] if max_echo_tokens is None
                     else max_echo_tokens))
    words = base_words[:cap]
    i = 0
    while len(words) < cap:
        words.append(_FILLER[i % len(_FILLER)])
        i += 1
    return " ".join(words)


async def _prepare(request: Request, *, completion_style: bool) -> tuple[str, str, int, int]:
    """Validate, sleep the simulated latency, and return (model, content, ptok, ctok)."""
    body = await _parse(request)
    model = str(body.get("model") or "")
    if model not in CONFIG["models"]:
        raise OpenAIError(404, f"model {model!r} is not served by this fake engine", "model_not_found")
    if body.get("stream") and not CONFIG["streaming"]:
        raise OpenAIError(400, "streaming is disabled on this fake engine (--no-stream)", "invalid_request_error")
    delay = (CONFIG["latency_ms"] + (random.uniform(0, CONFIG["jitter_ms"]) if CONFIG["jitter_ms"] else 0)) / 1000.0
    if delay > 0:
        await asyncio.sleep(delay)
    prompt = _prompt_text(body, completion_style=completion_style)
    requested_max = body.get("max_completion_tokens", body.get("max_tokens"))
    requested_max = int(requested_max) if isinstance(requested_max, (int, float)) else None
    content = _completion_text(model, prompt, requested_max)
    return model, content, _tokens(prompt), _tokens(content)


def _usage(ptok: int, ctok: int) -> dict:
    return {"prompt_tokens": ptok, "completion_tokens": ctok, "total_tokens": ptok + ctok}


def _choices(body: dict, make: Any) -> list:
    """Repeat a choice builder ``n`` times (OpenAI ``n`` parameter, capped at 8)."""
    n = body.get("n")
    n = min(int(n), 8) if isinstance(n, (int, float)) and n >= 1 else 1
    return [make(i) for i in range(n)]


@app.get("/v1/models")
async def models() -> dict:
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": now, "owned_by": "loadtest-fake"}
            for m in CONFIG["models"]
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await _parse(request)  # parsed again in _prepare — cheap, keeps validation order identical
    if body.get("stream"):
        model, content, ptok, ctok = await _prepare(request, completion_style=False)
        return _stream(model, content, ptok, ctok, completion_style=False, body=body)
    model, content, ptok, ctok = await _prepare(request, completion_style=False)
    rid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    now = int(time.time())
    choices = _choices(body, lambda i: {
        "index": i, "logprobs": None, "finish_reason": "stop",
        "message": {"role": "assistant", "content": content},
    })
    return {"id": rid, "object": "chat.completion", "created": now, "model": model,
            "choices": choices, "usage": _usage(ptok, ctok)}


@app.post("/v1/completions")
async def completions(request: Request):
    body = await _parse(request)
    if body.get("stream"):
        model, content, ptok, ctok = await _prepare(request, completion_style=True)
        return _stream(model, content, ptok, ctok, completion_style=True, body=body)
    model, content, ptok, ctok = await _prepare(request, completion_style=True)
    rid = f"cmpl-{uuid.uuid4().hex[:12]}"
    now = int(time.time())
    choices = _choices(body, lambda i: {"index": i, "logprobs": None, "finish_reason": "stop", "text": content})
    return {"id": rid, "object": "text_completion", "created": now, "model": model,
            "choices": choices, "usage": _usage(ptok, ctok)}


def _stream(model: str, content: str, ptok: int, ctok: int, *, completion_style: bool, body: dict,
            chunk_ms: float | None = None) -> StreamingResponse:
    """SSE delta chunks → finish chunk → optional usage chunk → [DONE].

    `chunk_ms` defaults to this module's configured pace; `sim_engine` (#370) passes its own
    per-profile value so a fleet spec can pace each engine differently in one process.
    """
    rid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    now = int(time.time())
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    chunk_s = (CONFIG["stream_chunk_ms"] if chunk_ms is None else chunk_ms) / 1000.0

    # Split into word groups; joining them with single spaces reconstructs `content` exactly.
    words = content.split()
    groups = [" ".join(words[i:i + 4]) for i in range(0, len(words), 4)] or [""]

    def envelope(delta: dict, finish: str | None) -> dict:
        return {"id": rid, "object": "text_completion" if completion_style else "chat.completion.chunk",
                "created": now, "model": model,
                "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}]}

    async def gen():
        yield f"data: {json.dumps(envelope({'role': 'assistant', 'content': ''}, None))}\n\n"
        for i, piece in enumerate(groups):
            delta = {"content": piece if i == 0 else f" {piece}"} if not completion_style else {"text": piece if i == 0 else f" {piece}"}
            yield f"data: {json.dumps(envelope(delta, None))}\n\n"
            if chunk_s > 0:
                await asyncio.sleep(chunk_s)
        yield f"data: {json.dumps(envelope({}, 'stop'))}\n\n"
        if include_usage:
            usage_chunk = {"id": rid, "object": "text_completion" if completion_style else "chat.completion.chunk",
                           "created": now, "model": model, "choices": [], "usage": _usage(ptok, ctok)}
            yield f"data: {json.dumps(usage_chunk)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


def main() -> None:
    ap = argparse.ArgumentParser(description="Fake OpenAI-compatible echo engine (#166).")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--models", default="fake-echo", help="comma-separated model ids to advertise")
    ap.add_argument("--latency-ms", type=float, default=0.0, help="simulated per-request latency")
    ap.add_argument("--jitter-ms", type=float, default=0.0, help="extra uniform latency 0..N ms")
    ap.add_argument("--max-echo-tokens", type=int, default=2048,
                    help="cap on generated output words (applied to requested max_tokens too)")
    ap.add_argument("--stream-chunk-ms", type=float, default=0.0,
                    help="delay between SSE delta chunks (0 = as fast as possible)")
    ap.add_argument("--no-stream", action="store_true", help="refuse stream:true with a 400")
    args = ap.parse_args()
    configure(
        models=[m.strip() for m in args.models.split(",") if m.strip()],
        latency_ms=args.latency_ms,
        jitter_ms=args.jitter_ms,
        max_echo_tokens=args.max_echo_tokens,
        stream_chunk_ms=args.stream_chunk_ms,
        streaming=not args.no_stream,
    )
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
