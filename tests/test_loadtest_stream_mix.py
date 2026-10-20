"""--stream-pct mixed-transport load runs (#126): per-request transport choice + split reports.

Command-level tests use the stub-client technique of test_loadtest_batchsoak — no live router, no
sockets; the stub records the `stream` flag of every call, so each test proves which transport each
request actually rode and that the per-transport report split (latency, TTFB, error attribution)
appears exactly when a run mixed transports. One client-level test boots a mock SSE engine to pin
the REAL RouterClient's `streamed` stamp: stubs stamp their own outcomes and cannot catch a stamp
lost inside `_stream_chat` — a live-run gap on 2026-10-20 showed the SSE success path doing exactly
that, collapsing the whole split report into the JSON bucket.
"""
from __future__ import annotations

import asyncio
import io
import json
import pathlib
import random
import socket
import sys

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest.batchsoak import cmd_batchsoak  # noqa: E402
from scripts.loadtest.client import ModelSpec, Outcome, RouterClient  # noqa: E402
from scripts.loadtest.commands import TransportMix, cmd_soak, cmd_stress  # noqa: E402
from scripts.loadtest.run import _build_parser, main  # noqa: E402

A = ModelSpec(id="srvA/tiny-0.8b")
B = ModelSpec(id="srvA/mid-9b")
EMB = ModelSpec(id="srvB/bge-m3-embed", embedding=True)
POOL = [A, B, EMB]


class _MixStub:
    """Records (model_id, stream flag) per call — transport attribution is the point of the file.

    `send` mirrors the real client's contract: an embedding spec rides the JSON route regardless of
    the flag; `send_feature` records the flag as handed in, so a stream request against an embedding
    (which the TransportMix must never produce) lands in embed_calls as stream=True and fails.
    """

    def __init__(self, models: list[ModelSpec]) -> None:
        self._models = models
        self.chat_calls: list[tuple[str, bool]] = []
        self.embed_calls: list[tuple[str, bool]] = []

    async def list_models(self) -> list[ModelSpec]:
        return list(self._models)

    def _record(self, spec: ModelSpec, stream: bool) -> Outcome:
        if spec.embedding:
            self.embed_calls.append((spec.id, stream))
            return Outcome(spec.id, "/v1/embeddings", True, 200, 6, streamed=stream)
        self.chat_calls.append((spec.id, stream))
        return Outcome(
            spec.id, "/v1/chat/completions (stream)" if stream else "/v1/chat/completions",
            True, 200, 7, streamed=stream, ttfb_ms=3 if stream else None,
        )

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        return self._record(spec, stream and not spec.embedding)

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        return self._record(spec, stream)


def _kwargs(**over) -> dict:
    base = {
        "duration": 1.0, "concurrency": 2, "prompt": "p", "stream": False, "report_interval": 10.0,
        "delay": 0.01, "jitter": 0.0, "sticky_min": 2, "sticky_max": 3, "max_tokens": 24,
        "warm_up": False, "burst_every": 0.0, "burst_k": 2, "quiet": 0.1, "drain_grace": 1.0,
        "weighted": False, "model_filter": None, "cool_off": 0.0, "cool_off_after": 3,
    }
    base.update(over)
    return base


def _stream_share(calls: list[tuple[str, bool]]) -> tuple[int, int]:
    """(stream-riding, json-riding) counts of a recorded call list."""
    return sum(1 for _, s in calls if s), len(calls) - sum(1 for _, s in calls if s)


# --------------------------------------------------------------------------- the client transport stamp
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _sse_engine() -> FastAPI:
    """Mock engine with an SSE chat route and a JSON embeddings route — the surfaces the real
    RouterClient's transport stamping is tested against."""
    app = FastAPI(openapi_version=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": "mix-chat", "object": "model", "owned_by": "mock"},
                                           {"id": "mix-embed", "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if body.get("stream"):
            async def _gen():
                yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
                yield b"data: [DONE]\n\n"
            return StreamingResponse(_gen(), media_type="text/event-stream")
        return {"id": "c1", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    @app.post("/v1/embeddings")
    async def _embed(request: Request):
        body = await request.json()
        return {"object": "list", "model": body.get("model"),
                "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}]}

    return app


async def test_router_client_stamps_streamed_on_every_sse_outcome():
    """The real client's `streamed` stamp, pinned against a mock engine (#126).

    The stub tests below stamp their own outcomes, so they cannot catch a stamp lost inside
    `_stream_chat` — a live-run gap (2026-10-20) showed the success path losing it silently, which
    collapses a mixed run's whole per-transport report into the JSON bucket. Every stamped SSE
    path — success, upstream error, transport error — plus the embeddings stream guard must carry
    the flag; the JSON route must never claim it.
    """
    port = _free_port()
    config = uvicorn.Config(_sse_engine(), host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    try:
        client = RouterClient(f"http://127.0.0.1:{port}", "k", timeout=15.0)
        try:
            chat = ModelSpec(id="mix-chat")
            out = await client.send(chat, prompt="p", stream=True)
            assert out.ok and out.streamed and out.ttfb_ms is not None, out.error
            assert "(stream)" in out.endpoint
            out = await client.send(chat, prompt="p", stream=False)
            assert out.ok and not out.streamed, out.error
            out = await client.send(ModelSpec(id="mix-embed", embedding=True), prompt="p", stream=True)
            assert out.ok and not out.streamed and out.embeddings == 1, out.error  # JSON route always (#113)
            out = await client.send_feature(chat, feature="short",
                                            body={"model": chat.id, "messages": [{"role": "user", "content": "p"}],
                                                  "stream": True},
                                            stream=True)
            assert out.ok and out.streamed, out.error  # feature bodies ride the SSE route too
            out = await client.send_feature(ModelSpec(id="mix-embed", embedding=True), feature="short",
                                            body={"model": "mix-embed", "input": "p"}, stream=True)
            assert not out.ok and out.streamed and out.error == "stream_not_supported_for_embeddings"
        finally:
            await client.aclose()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
    dead = RouterClient(f"http://127.0.0.1:{port}", "k", timeout=3.0)  # same port, engine now gone
    try:
        out = await dead.send(ModelSpec(id="mix-chat"), prompt="p", stream=True)
        assert not out.ok and out.streamed and out.error.startswith("stream_error"), out.error
    finally:
        await dead.aclose()


# --------------------------------------------------------------------------- the mix itself
def test_transport_mix_percentage_embedding_guard_and_bounds():
    mix = TransportMix(30.0, random.Random(7))
    hits = sum(1 for _ in range(1000) if mix.pick(A))
    assert 200 <= hits <= 400, hits  # ~30%, far from a coin-flip artifact
    assert not any(mix.pick(EMB) for _ in range(200))  # embeddings are never eligible (#113: no SSE form)

    full = TransportMix(100.0, random.Random(1))
    assert all(full.pick(A) for _ in range(50)) and not full.pick(EMB)  # --stream equivalent
    assert not any(TransportMix(0.0, random.Random(1)).pick(A) for _ in range(50))  # default run
    assert TransportMix(140.0, random.Random(1)).pick(A) and not TransportMix(140.0, random.Random(1)).mixed
    assert TransportMix(-5.0, random.Random(1)).pick(A) is False and TransportMix(-5.0, random.Random(1)).pct == 0.0
    assert TransportMix(50.0, random.Random(1)).mixed
    assert "SSE" in TransportMix(50.0, random.Random(1)).note()


# --------------------------------------------------------------------------- batchsoak mixing
async def test_batchsoak_stream_pct_mixes_transports_and_never_streams_embeddings(capsys):
    client = _MixStub(POOL)
    json_io = io.StringIO()
    rc = await cmd_batchsoak(client, **_kwargs(duration=1.0, concurrency=2, stream_pct=50.0,
                                               sticky_min=3, sticky_max=4, json_file=json_io))
    assert rc == 0
    out = capsys.readouterr().out
    # Split report: mix line + per-transport status/error histograms + latency, stream TTFB included.
    assert "transport mix:" in out and "[json]" in out and "[stream]" in out and "ttfb_ms" in out
    s, j = _stream_share(client.chat_calls)
    assert s >= 5 and j >= 5, f"chat transport split: stream={s} json={j}"  # ~50/50 over ~150 picks
    assert client.embed_calls and all(not stream for _, stream in client.embed_calls)
    lines = [json.loads(line) for line in json_io.getvalue().splitlines() if line.strip()]
    assert lines and "transport" in lines[-1]
    split = lines[-1]["transport"]
    assert split["stream"]["sent"] >= 5 and split["json"]["sent"] >= len(client.embed_calls)
    assert "ttfb_ms_p50" in split["stream"] and "by_error" in split["json"]


async def test_batchsoak_stream_pct_pure_ends_keep_single_transport_reports(capsys):
    client = _MixStub(POOL)
    rc = await cmd_batchsoak(client, **_kwargs(duration=0.5, concurrency=2, stream_pct=0.0))
    assert rc == 0
    out = capsys.readouterr().out
    assert "transport mix:" not in out and "[stream]" not in out  # pure JSON run reports as before
    assert client.chat_calls and all(not stream for _, stream in client.chat_calls)

    client2 = _MixStub(POOL)
    rc = await cmd_batchsoak(client2, **_kwargs(duration=0.5, concurrency=2, stream_pct=100.0))
    assert rc == 0
    out = capsys.readouterr().out
    assert client2.chat_calls and all(stream for _, stream in client2.chat_calls)
    assert all(not stream for _, stream in client2.embed_calls)
    # Even a 100% SSE run rides embeddings on JSON — the split lines legitimately attribute that.
    assert "transport mix:" in out and "[stream]" in out


async def test_batchsoak_stream_flag_still_covers_the_pool_when_mix_is_off(capsys):
    """Legacy `stream=True` (no --stream-pct) keeps the all-or-nothing behaviour: chat streams,
    embeddings stay JSON (the picker), so even a legacy --stream batchsoak run no longer manufactures
    stream_not_supported_for_embeddings failures (#126 improvement)."""
    client = _MixStub(POOL)
    rc = await cmd_batchsoak(client, **_kwargs(duration=0.5, concurrency=2, stream=True))
    assert rc == 0
    out = capsys.readouterr().out
    assert client.chat_calls and all(stream for _, stream in client.chat_calls)
    assert client.embed_calls and all(not stream for _, stream in client.embed_calls)
    assert "stream_not_supported_for_embeddings" not in out
    assert "transport mix:" in out  # json(embeddings) + stream(chat) is a genuine split


# --------------------------------------------------------------------------- stress + soak
async def test_stress_honors_stream_pct_with_split_report(capsys):
    client = _MixStub(POOL)
    rc = await cmd_stress(client, requests=24, concurrency=4, prompt="p", stream=False, stream_pct=50.0)
    assert rc == 0
    out = capsys.readouterr().out
    assert "transport mix:" in out and "[json]" in out and "[stream]" in out
    s, j = _stream_share(client.chat_calls)
    assert s > 0 and j > 0, f"stress transport split: stream={s} json={j}"


async def test_soak_honors_stream_pct_with_split_summary(capsys):
    client = _MixStub(POOL)
    rc = await cmd_soak(client, duration=0.5, concurrency=2, prompt="p", stream=False,
                        report_interval=10.0, delay=0.01, cool_off=0.0, stream_pct=50.0)
    assert rc == 0
    out = capsys.readouterr().out
    assert "transport mix:" in out and "[json]" in out and "[stream]" in out
    s, j = _stream_share(client.chat_calls)
    assert s > 0 and j > 0, f"soak transport split: stream={s} json={j}"


# --------------------------------------------------------------------------- CLI wiring
def test_stream_pct_flag_parses_validates_and_conflicts():
    parser = _build_parser()
    for mode in ("stress", "soak", "batchsoak"):
        args = parser.parse_args([mode, "--api-key", "k", "--stream-pct", "40"])
        assert args.stream_pct == 40.0 and not args.stream
    assert parser.parse_args(["soak", "--api-key", "k", "--stream-pct", "0"]).stream_pct == 0.0
    with pytest.raises(SystemExit):  # out of range
        parser.parse_args(["soak", "--api-key", "k", "--stream-pct", "101"])
    with pytest.raises(SystemExit):  # not a mix knob on probe/random: those stay all-or-nothing
        parser.parse_args(["probe", "--api-key", "k", "--stream-pct", "40"])
    with pytest.raises(SystemExit):  # --stream and --stream-pct are mutually exclusive
        main(["soak", "--api-key", "k", "--stream", "--stream-pct", "50"])
