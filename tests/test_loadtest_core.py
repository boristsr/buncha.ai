"""#92 core: the loadtest client's OpenAI-surface probe machinery.

The contract under test is the functional-probe core itself:

- enumerate: `GET /v1/models` is parsed, sorted, and each model flagged chat-vs-embedding;
- route choice: an embedding-flagged model goes to `/v1/embeddings` (with an `input` body),
  a chat model to `/v1/chat/completions` with a tiny prompt and `max_tokens=1`;
- the probe-side recovery: a misclassified model is retried on the opposite route before failing;
- the commands: `list` / `probe` / `random` print the semi-structured report and set the exit code
  (probe exits 2 on a real failure); `--filter` narrows the surface by id or owning server.

Everything runs against a `httpx.MockTransport` — the real RouterClient HTTP paths, no network.
"""
from __future__ import annotations

import json
import pathlib
import sys

import httpx

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest.client import ModelSpec, RouterClient  # noqa: E402
from scripts.loadtest.commands import _probe_one, _select, cmd_list, cmd_probe, cmd_random  # noqa: E402

CHAT = ModelSpec(id="box-anon/gemma-3-4b", owned_by="box-anon")
# The embedding flag is set by list_models() parsing; direct fixtures spell it out.
EMBED = ModelSpec(id="box-anon/bge-m3", owned_by="box-anon", embedding=True)


def _mock_client(handler) -> RouterClient:
    """A real RouterClient whose transport is a MockTransport (the full HTTP paths run)."""
    client = RouterClient("http://testserver", "sk-testkey", timeout=5)
    client._http = httpx.AsyncClient(  # swap in the fake transport
        base_url="http://testserver",
        headers={"Authorization": "Bearer sk-testkey"},
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5),
    )
    return client


def _chat_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "yes"}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 1},
        },
    )


def _embed_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}], "usage": {"prompt_tokens": 4}})


def _out(capsys) -> str:
    return capsys.readouterr().out


# --------------------------------------------------------------------------- enumerate
async def test_list_models_parses_sorts_and_flags_embedding_families():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers["authorization"] == "Bearer sk-testkey"  # client-key auth
        return httpx.Response(
            200,
            json={"object": "list", "data": [
                {"id": EMBED.id, "owned_by": EMBED.owned_by},
                {"id": CHAT.id, "owned_by": CHAT.owned_by},
                {"id": "apoc/qwen3-embedding-0.6b", "owned_by": "apoc"},
            ]},
        )

    specs = await _mock_client(handler).list_models()
    assert [s.id for s in specs] == sorted([CHAT.id, EMBED.id, "apoc/qwen3-embedding-0.6b"])
    flagged = {s.id: s.embedding for s in specs}
    assert flagged[CHAT.id] is False
    assert flagged[EMBED.id] is True  # bge family
    assert flagged["apoc/qwen3-embedding-0.6b"] is True  # "embed" in the id


def test_filter_selects_by_model_id_or_owning_server_case_insensitive():
    models = [CHAT, EMBED, ModelSpec(id="apoc/qwen3-0.8b", owned_by="apoc")]
    assert _select(models, "bge") == [EMBED]
    assert _select(models, "0.8B") == [m for m in models if m.id.endswith("0.8b")]
    assert _select(models, "apoc") == [m for m in models if m.owned_by == "apoc"]
    assert _select(models, None) == models


# --------------------------------------------------------------------------- route choice
async def test_send_routes_embedding_model_to_embeddings_with_input_body():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return _embed_ok(request)

    outcome = await _mock_client(handler).send(EMBED, prompt="hello")
    assert outcome.ok and outcome.status_code == 200
    assert outcome.endpoint == "/v1/embeddings"
    assert seen == [("/v1/embeddings", {"model": EMBED.id, "input": "hello"})]


async def test_send_chat_uses_chat_route_with_max_tokens_one_and_records_usage():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        return _chat_ok(request)

    outcome = await _mock_client(handler).send(CHAT, prompt="one word")
    assert outcome.ok and outcome.endpoint == "/v1/chat/completions"
    assert seen == [{"model": CHAT.id, "messages": [{"role": "user", "content": "one word"}], "max_tokens": 1}]
    assert (outcome.prompt_tokens, outcome.completion_tokens) == (9, 1)
    assert outcome.status_class == "2xx"


# --------------------------------------------------------------------------- error classification
async def test_upstream_error_code_becomes_the_reported_error_class():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"error": {"code": "upstream_error", "message": "engine died"}})

    outcome = await _mock_client(handler).send(CHAT, prompt="x")
    assert not outcome.ok and outcome.status_code == 502 and outcome.status_class == "5xx"
    assert outcome.error == "upstream_error"


async def test_connection_failure_is_a_transport_error_with_status_zero():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    outcome = await _mock_client(handler).send(CHAT, prompt="x")
    assert not outcome.ok and outcome.status_code == 0 and outcome.status_class == "transport"
    assert outcome.error == "transport_error:ConnectError"


# --------------------------------------------------------------------------- probe route flip
async def test_probe_flips_route_when_the_first_route_rejects():
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(400, json={"error": {"code": "engine_error"}})
        return _embed_ok(request)

    # A chat-shaped model id that the engine only serves on the embeddings route.
    outcome = await _probe_one(_mock_client(handler), ModelSpec(id="weird/model-x", owned_by="s"), "x", False)
    assert outcome.ok and outcome.endpoint == "/v1/embeddings"
    assert attempts == ["/v1/chat/completions", "/v1/embeddings"]  # exactly one flip


async def test_probe_stays_failed_when_both_routes_fail():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"error": {"code": "upstream_error"}})

    outcome = await _probe_one(_mock_client(handler), CHAT, "x", False)
    assert not outcome.ok and outcome.status_code == 502


# --------------------------------------------------------------------------- commands (SSR of reports)
async def test_cmd_list_reports_the_surface_and_each_chosen_route(capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": CHAT.id, "owned_by": CHAT.owned_by},
                                                   {"id": EMBED.id, "owned_by": EMBED.owned_by}]})

    rc = await cmd_list(_mock_client(handler))
    out = _out(capsys)
    assert rc == 0
    assert "2 advertised model(s): 1 chat, 1 embedding" in out
    assert "route=chat" in out and "route=embeddings" in out


async def test_cmd_probe_exercises_every_model_once_and_exits_zero(capsys):
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return _embed_ok(request) if request.url.path == "/v1/embeddings" else _chat_ok(request)

    def models_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": CHAT.id, "owned_by": CHAT.owned_by},
                                                       {"id": EMBED.id, "owned_by": EMBED.owned_by}]})
        return handler(request)

    rc = await cmd_probe(_mock_client(models_handler), prompt="x", stream=False, model_filter=None)
    out = _out(capsys)
    assert rc == 0
    assert "Sequential probe — exercising 2 model(s)" in out
    # exactly one request per model, models probed in sorted-id order (bge-m3 first)
    assert attempts == ["/v1/embeddings", "/v1/chat/completions"]
    assert "requests=2  success=2  failed=0" in out
    assert "errors: none" in out


async def test_cmd_probe_failure_exits_two_and_attributes_5xx(capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": CHAT.id, "owned_by": CHAT.owned_by}]})
        return httpx.Response(502, json={"error": {"code": "upstream_error"}})

    rc = await cmd_probe(_mock_client(handler), prompt="x", stream=False, model_filter=None)
    out = _out(capsys)
    assert rc == 2
    # one recorded outcome per model — the flip's failure is what the probe reports
    assert "attribution: 4xx_probe_or_request=0  5xx_upstream=1  transport=0" in out


async def test_cmd_probe_filter_reaches_the_report(capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": CHAT.id, "owned_by": CHAT.owned_by},
                                                       {"id": EMBED.id, "owned_by": EMBED.owned_by}]})
        return handler_chat(request)

    def handler_chat(request: httpx.Request) -> httpx.Response:
        return _embed_ok(request) if request.url.path == "/v1/embeddings" else _chat_ok(request)

    rc = await cmd_probe(_mock_client(handler), prompt="x", stream=False, model_filter="gemma")
    out = _out(capsys)
    assert rc == 0
    assert "exercising 1 model(s)" in out
    assert "requests=1  success=1" in out


async def test_cmd_random_runs_exact_iterations_with_checkpoints(capsys):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": CHAT.id, "owned_by": CHAT.owned_by},
                                                       {"id": EMBED.id, "owned_by": EMBED.owned_by}]})
        calls += 1
        return _embed_ok(request) if request.url.path == "/v1/embeddings" else _chat_ok(request)

    rc = await cmd_random(_mock_client(handler), iterations=7, prompt="x", stream=False,
                          report_every=3, model_filter=None)
    out = _out(capsys)
    assert rc == 0
    assert calls == 7
    assert "[3/7] success_rate=100.0%" in out and "[6/7] success_rate=100.0%" in out
    assert "requests=7  success=7  failed=0" in out
