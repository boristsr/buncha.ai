"""--bare-pct mixed model-id runs (#200): per-request id form + split reports.

Every mode used to send only what `GET /v1/models` advertises (`<server>/<engine-id>` and
`<user>/<profile>`), so the router's bare-id resolution — a match on every authorized server
hosting the id, then a uniquely-named profile, then an engine id containing a slash — was never
exercised by a load run. Command-level tests use the stub-client technique of
test_loadtest_stream_mix.py: no router, no sockets, and the stub records the wire id **and** the
`bare` stamp of every call, so each test proves which form a request actually sent and that the
per-form report split appears exactly when a run mixed forms (a namespaced-only run reports as it
did before). One client-level test boots a mock engine to pin the REAL RouterClient's `bare` stamp:
stubs stamp their own outcomes and cannot catch a stamp lost inside a request path — the same gap
class #126 hit when the SSE success path dropped `streamed`.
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
from fastapi.responses import JSONResponse, StreamingResponse

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest.batchsoak import cmd_batchsoak  # noqa: E402
from scripts.loadtest.client import ModelSpec, Outcome, RouterClient, bare_id, bare_spec, qualified_spec  # noqa: E402
from scripts.loadtest.commands import IdFormMix, cmd_soak, cmd_stress  # noqa: E402
from scripts.loadtest.run import _build_parser  # noqa: E402

A = ModelSpec(id="srvA/tiny-0.8b", owned_by="srvA")
# An HF-style engine id: the namespaced form has TWO slashes, so its bare form still contains one.
HF = ModelSpec(id="srvA/google/gemma-4-e2b", owned_by="srvA")
EMB = ModelSpec(id="srvB/bge-m3-embed", owned_by="srvB", embedding=True)
POOL = [A, HF, EMB]


class _FormStub:
    """Records (wire id, bare stamp, endpoint kind) per call — id-form attribution is the point.

    Like the real client, an embedding spec always rides the embeddings route; the outcome carries
    the spec's `bare` stamp, which is what the real client does centrally in `_outcome()`.
    """

    def __init__(self, models: list[ModelSpec], *, fail: bool = False) -> None:
        self._models = models
        self.fail = fail
        self.chat_calls: list[tuple[str, bool]] = []
        self.embed_calls: list[tuple[str, bool]] = []
        self.warm_calls: list[tuple[str, bool]] = []  # send() — batchsoak's warm-up path
        self.feature_calls: list[tuple[str, bool]] = []  # send_feature() — steady/burst phases

    async def list_models(self) -> list[ModelSpec]:
        return list(self._models)

    def _outcome(self, spec: ModelSpec, endpoint: str, *, stream: bool = False) -> Outcome:
        ok = not self.fail
        return Outcome(spec.id, endpoint, ok, 200 if ok else 503, 6,
                       error=None if ok else "queue_full", streamed=stream, bare=spec.bare)

    def _record(self, spec: ModelSpec, *, stream: bool = False, warm: bool = False) -> Outcome:
        # send() is batchsoak's warm-up path and stress/soak's request path, so it lands in the
        # route buckets either way; warm_calls additionally records it for the warm-up assertion.
        (self.embed_calls if spec.embedding else self.chat_calls).append((spec.id, spec.bare))
        if warm:
            self.warm_calls.append((spec.id, spec.bare))
        else:
            self.feature_calls.append((spec.id, spec.bare))
        return self._outcome(spec, "/v1/embeddings" if spec.embedding else "/v1/chat/completions",
                             stream=stream)

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        return self._record(spec, stream=stream, warm=True)

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        return self._record(spec, stream=stream)


def _kwargs(**over) -> dict:
    base = {
        "duration": 1.0, "concurrency": 2, "prompt": "p", "stream": False, "report_interval": 10.0,
        "delay": 0.01, "jitter": 0.0, "sticky_min": 2, "sticky_max": 3, "max_tokens": 24,
        "warm_up": False, "burst_every": 0.0, "burst_k": 2, "quiet": 0.1, "drain_grace": 1.0,
        "weighted": False, "model_filter": None, "cool_off": 0.0, "cool_off_after": 3,
    }
    base.update(over)
    return base


def _split(calls: list[tuple[str, bool]]) -> tuple[int, int]:
    """(bare-form, namespaced-form) counts of a recorded call list."""
    return sum(1 for _, bare in calls if bare), len(calls) - sum(1 for _, bare in calls if bare)


# --------------------------------------------------------------------------- the form helpers
def test_bare_id_drops_only_the_first_segment_and_round_trips():
    assert bare_id("srvA/tiny-0.8b") == "tiny-0.8b"
    assert bare_id("admin/fast") == "fast"  # a virtual profile's bare name
    # HF-style id: the remainder keeps its own slash — the router reads it as one engine id.
    assert bare_id("srvA/google/gemma-4-e2b") == "google/gemma-4-e2b"
    assert bare_id("already-bare") == "already-bare"

    bare = bare_spec(HF)
    assert bare.id == "google/gemma-4-e2b" and bare.bare and bare.embedding == HF.embedding
    assert qualified_spec(bare) == HF  # re-qualifying through owned_by is loss-free
    assert bare_spec(bare) == bare  # idempotent
    # Why the stamp exists: this bare id CONTAINS a slash, so "has a slash" cannot classify a form.
    assert "/" in bare.id


def test_id_form_mix_percentage_embedding_eligibility_and_bounds():
    mix = IdFormMix(30.0, random.Random(7))
    hits = sum(1 for _ in range(1000) if mix.apply(A).bare)
    assert 200 <= hits <= 400, hits  # ~30%, far from a coin-flip artifact
    # Unlike transports, embeddings ARE eligible: a bare embedding id resolves like any other, and
    # the shared-embedding id with two candidate servers is exactly the multi-candidate case.
    assert any(mix.apply(EMB).bare for _ in range(200))

    assert all(IdFormMix(100.0, random.Random(1)).apply(A).bare for _ in range(50))
    assert not any(IdFormMix(0.0, random.Random(1)).apply(A).bare for _ in range(50))  # default run
    assert IdFormMix(0.0, random.Random(1)).apply(A).id == A.id  # untouched, so old scripts behave
    assert IdFormMix(140.0, random.Random(1)).apply(A).bare and not IdFormMix(140.0, random.Random(1)).mixed
    assert IdFormMix(-5.0, random.Random(1)).apply(A).id == A.id
    assert IdFormMix(-5.0, random.Random(1)).pct == 0.0
    assert IdFormMix(50.0, random.Random(1)).mixed
    assert "bare" in IdFormMix(50.0, random.Random(1)).note()


# --------------------------------------------------------------------------- stress + soak
async def test_stress_honors_bare_pct_with_split_report(capsys):
    client = _FormStub(POOL)
    rc = await cmd_stress(client, requests=40, concurrency=4, prompt="p", stream=False, bare_pct=50.0)
    assert rc == 0
    out = capsys.readouterr().out
    assert "id-form mix:" in out and "[bare]" in out and "[namespaced]" in out
    b, q = _split(client.chat_calls + client.embed_calls)
    assert b >= 5 and q >= 5, f"stress id-form split: bare={b} namespaced={q}"


async def test_stress_default_sends_only_the_advertised_ids(capsys):
    """No --bare-pct means no rewritten id and no split lines — every existing run script unchanged."""
    client = _FormStub(POOL)
    rc = await cmd_stress(client, requests=20, concurrency=4, prompt="p", stream=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "id-form mix:" not in out and "[bare]" not in out
    assert all(not bare for _, bare in client.chat_calls + client.embed_calls)
    assert {spec for spec, _ in client.chat_calls} == {A.id, HF.id}


async def test_soak_honors_bare_pct_with_split_summary(capsys):
    client = _FormStub(POOL)
    rc = await cmd_soak(client, duration=0.6, concurrency=2, prompt="p", stream=False,
                        report_interval=0.2, delay=0.01, cool_off=0.0, bare_pct=50.0)
    assert rc == 0
    out = capsys.readouterr().out
    assert "id-form mix:" in out and "[bare]" in out and "[namespaced]" in out
    assert "bare=" in out and "namespaced=" in out  # the checkpoint line counts both forms live
    b, q = _split(client.chat_calls + client.embed_calls)
    assert b > 0 and q > 0, f"soak id-form split: bare={b} namespaced={q}"


async def test_soak_cool_off_retires_the_advertised_model_not_the_wire_form(capsys):
    """Both forms are the same engine, so an outage must retire them together (#200).

    Every request here sends a bare id and fails; the cool-off line must name the advertised model,
    because the pick pool keys advertised ids — cooling the bare wire id instead would leave the
    dead model in the pool while the report claims it was retired.
    """
    client = _FormStub(POOL, fail=True)
    rc = await cmd_soak(client, duration=0.6, concurrency=1, prompt="p", stream=False,
                        report_interval=10.0, delay=0.01, cool_off=0.3, cool_off_after=2,
                        bare_pct=100.0)
    assert rc == 0
    out = capsys.readouterr().out
    assert "[cool-off] srvA/tiny-0.8b" in out, out
    assert "[cool-off] tiny-0.8b" not in out


# --------------------------------------------------------------------------- batchsoak
async def test_batchsoak_honors_bare_pct_with_split_and_json_forms(capsys):
    client = _FormStub(POOL)
    json_io = io.StringIO()
    rc = await cmd_batchsoak(client, **_kwargs(duration=1.0, concurrency=2, bare_pct=50.0,
                                               report_interval=0.25, sticky_min=3, sticky_max=4,
                                               json_file=json_io))
    assert rc == 0
    out = capsys.readouterr().out
    assert "id-form mix:" in out and "[bare]" in out and "[namespaced]" in out
    assert "[id-form]" in out  # per-checkpoint counts ride every line, as #126 does for transports
    b, q = _split(client.chat_calls + client.embed_calls)
    assert b >= 5 and q >= 5, f"batchsoak id-form split: bare={b} namespaced={q}"
    lines = [json.loads(line) for line in json_io.getvalue().splitlines() if line.strip()]
    assert lines and "forms" in lines[-1]
    forms = lines[-1]["forms"]
    assert forms["bare"]["sent"] >= 5 and forms["qualified"]["sent"] >= 5
    assert "by_error" in forms["bare"] and "lat_ms_p50" in forms["qualified"]
    # by_model books the WIRE id, which is what the router records as model_requested (#93).
    assert any("/" not in model for model in lines[-1]["by_model"]), lines[-1]["by_model"]


async def test_batchsoak_warm_up_stays_namespaced_under_bare_pct(capsys):
    """Warm-up loads a model on the server that serves it; a bare id may resolve elsewhere (#200)."""
    client = _FormStub(POOL)
    rc = await cmd_batchsoak(client, **_kwargs(duration=0.6, concurrency=2, bare_pct=100.0,
                                               warm_up=True, sticky_min=2, sticky_max=3))
    assert rc == 0
    assert client.warm_calls, "warm-up sweep should have run"
    assert all(not bare for _, bare in client.warm_calls), client.warm_calls
    assert client.feature_calls and all(bare for _, bare in client.feature_calls)


async def test_batchsoak_default_keeps_namespaced_ids_and_single_report(capsys):
    client = _FormStub(POOL)
    rc = await cmd_batchsoak(client, **_kwargs(duration=0.5, concurrency=2))
    assert rc == 0
    out = capsys.readouterr().out
    assert "id-form mix:" not in out and "[id-form]" not in out and "[bare]" not in out
    assert all(not bare for _, bare in client.chat_calls + client.embed_calls)


async def test_batchsoak_cool_off_retires_the_advertised_model(capsys):
    client = _FormStub(POOL, fail=True)
    rc = await cmd_batchsoak(client, **_kwargs(duration=0.8, concurrency=1, bare_pct=100.0,
                                               cool_off=0.3, cool_off_after=2, sticky_min=1,
                                               sticky_max=2))
    assert rc == 0
    out = capsys.readouterr().out
    assert "[cool-off] srvA/tiny-0.8b" in out, out
    assert "[cool-off] tiny-0.8b" not in out


# --------------------------------------------------------------------------- CLI wiring
def test_bare_pct_flag_parses_and_validates_on_the_load_modes():
    parser = _build_parser()
    for mode in ("stress", "soak", "batchsoak"):
        args = parser.parse_args([mode, "--api-key", "k", "--bare-pct", "40"])
        assert args.bare_pct == 40.0
        assert args.stream_pct is None and not args.stream  # both mix knobs default off
    assert parser.parse_args(["soak", "--api-key", "k", "--bare-pct", "0"]).bare_pct == 0.0
    with pytest.raises(SystemExit):  # out of range
        parser.parse_args(["soak", "--api-key", "k", "--bare-pct", "101"])
    with pytest.raises(SystemExit):  # not a mix knob on probe/random: those stay advertised-only
        parser.parse_args(["probe", "--api-key", "k", "--bare-pct", "40"])


def test_bare_pct_combines_with_both_transport_knobs():
    """The id form and the transport are orthogonal dimensions of one request, so one run may mix
    both at once (#200) — unlike --stream-pct, --bare-pct is not mutually exclusive with --stream."""
    parser = _build_parser()
    args = parser.parse_args(["batchsoak", "--api-key", "k", "--stream", "--bare-pct", "50"])
    assert args.stream and args.bare_pct == 50.0
    args = parser.parse_args(["batchsoak", "--api-key", "k", "--stream-pct", "30", "--bare-pct", "70"])
    assert args.stream_pct == 30.0 and args.bare_pct == 70.0


# --------------------------------------------------------------------------- the real client stamp
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _engine() -> FastAPI:
    """Mock engine that answers any model id — bare ids are simply unknown-but-served.

    The router's own resolution is not under test here; what matters is that the tool stamps the
    form it SENT on every outcome, including the ones built inside the request paths (SSE success,
    upstream error, transport error, feature bodies, the embeddings stream guard).
    """
    app = FastAPI(openapi_version=None)

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if body.get("stream"):
            async def _gen():
                yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
                yield b"data: [DONE]\n\n"
            return StreamingResponse(_gen(), media_type="text/event-stream")
        if body.get("model") == "broken":
            return JSONResponse(status_code=404,
                                content={"error": {"message": "no such model",
                                                   "type": "invalid_request_error"}})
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


async def test_router_client_stamps_bare_on_every_outcome():
    """The real client's `bare` stamp, pinned against a mock engine (#200).

    The stub tests above stamp their own outcomes, so they cannot catch a stamp lost on a branch
    inside the client — the same failure class #126 hit when the SSE success path dropped
    `streamed`, which collapsed a whole split report into one bucket.
    """
    port = _free_port()
    config = uvicorn.Config(_engine(), host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    try:
        client = RouterClient(f"http://127.0.0.1:{port}", "k", timeout=15.0)
        try:
            json_out = await client.send(bare_spec(A), prompt="p", stream=False)
            assert json_out.ok and json_out.bare and json_out.model_id == "tiny-0.8b", json_out.error
            assert not (await client.send(A, prompt="p", stream=False)).bare  # advertised stays clean

            sse = await client.send(bare_spec(HF), prompt="p", stream=True)
            assert sse.ok and sse.bare and "(stream)" in sse.endpoint, sse.error

            feature = await client.send_feature(bare_spec(A), feature="short",
                                                 body={"model": "tiny-0.8b",
                                                       "messages": [{"role": "user", "content": "p"}]},
                                                 stream=False)
            assert feature.ok and feature.bare, feature.error

            embed = await client.send(bare_spec(EMB), prompt="p", stream=False)
            assert embed.ok and embed.bare and embed.embeddings == 1, embed.error

            refused = await client.send(bare_spec(ModelSpec(id="broken", owned_by="x")), prompt="p")
            assert not refused.ok and refused.bare, refused.error

            guard = await client.send_feature(bare_spec(ModelSpec(id="tiny-0.8b", owned_by="x",
                                                                  embedding=True)), feature="short",
                                             body={"model": "tiny-0.8b", "input": "p"}, stream=True)
            assert not guard.ok and guard.bare and guard.error == "stream_not_supported_for_embeddings"
        finally:
            await client.aclose()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)

    dead = RouterClient(f"http://127.0.0.1:{port}", "k", timeout=3.0)  # engine gone: transport error
    try:
        out = await dead.send(bare_spec(A), prompt="p", stream=False)
        assert not out.ok and out.bare and out.error.startswith("transport_error"), out.error
    finally:
        await dead.aclose()
