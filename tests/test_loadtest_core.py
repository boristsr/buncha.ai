"""#92 core: the loadtest client's OpenAI-surface probe machinery.

The contract under test is the functional-probe core itself:

- enumerate: `GET /v1/models` is parsed, sorted, and each model flagged chat-vs-embedding;
- route choice: an embedding-flagged model goes to `/v1/embeddings` (with an `input` body),
  a chat model to `/v1/chat/completions` with a tiny prompt and `max_tokens=1`;
- the probe-side recovery: a misclassified model is retried on the opposite route before failing;
- the commands: `list` / `probe` / `random` print the semi-structured report and set the exit code
  (probe exits 2 on a real failure); `--filter` narrows the surface by id or owning server.

#113 extends the contract to embeddings being *tested*, not just attempted:

- the embeddings response envelope is validated structurally (non-empty data, numeric uniform
  vectors, one vector per input) — a 200 with a broken payload is a named failure;
- `send_feature` runs embedding-flagged specs on `/v1/embeddings` with the caller's batch body,
  and streaming an embedding spec is a clean request-shape rejection without an HTTP attempt;
- the probe reports validated vectors (`vec=countxdim`) and keeps a home-route structural failure
  attributable even when the flipped route also fails.

#182 adds the refusal-hint capture: every non-200 answer's numeric-seconds `Retry-After` header
  lands on `Outcome.retry_after_s` (JSON and SSE paths), the value batchsoak's deferral path keys
  on; an HTTP-date or negative value reads as no hint.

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
from scripts.loadtest.commands import (  # noqa: E402
    Stats,
    _probe_one,
    _select,
    cmd_list,
    cmd_probe,
    cmd_random,
)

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


async def test_queue_full_refusal_is_terminal_and_sends_exactly_once():
    """#214: an admission refusal is not a route misclassification, so it must not be re-issued.

    Run D retried every 503 `queue_full` on the opposite route, so the router saw 178 attempts where
    the client made 100 (2.01 refusal rows per client refusal), and the flipped chat request answered
    400 on `/v1/embeddings` — a request-shape fault invented by the retry on a fleet whose only real
    problem was queue capacity. One attempt per client request is what #133's row-for-row rule needs.
    """
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return httpx.Response(503, json={"error": {"code": "queue_full", "message": "queue is full"}})

    outcome = await _probe_one(_mock_client(handler), CHAT, "x", False)
    assert not outcome.ok and outcome.error == "queue_full"
    assert attempts == ["/v1/chat/completions"], attempts  # exactly one send — no flip, no doubled load

    # The refusal books as availability only: the `request` bucket stays empty (#134's doctrine that
    # fleet pressure is not a fault).
    stats = Stats()
    stats.record(outcome)
    assert dict(stats.fault_hist) == {"availability": 1}
    assert stats.status_hist[503] == 1 and stats.total == 1


async def test_streamed_refusal_counts_as_the_stream_transport_and_is_not_flipped():
    """#214 + #126: a stream refused before its first delta still rode the SSE path.

    The answer arrives as a plain 503 before any delta, so the client names it by status
    (`http_503` — #134's classifier maps that to availability), but the request *was* a stream.
    Booking these behind the JSON flip is what made run D claim 11% SSE while ~60 of its requests
    rode SSE. The flip is also off here, so nothing re-rides the JSON route behind it."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(503, json={"error": {"code": "queue_full", "message": "queue is full"}})

    outcome = await _probe_one(_mock_client(handler), CHAT, "x", True)
    assert not outcome.ok and outcome.streamed is True
    assert seen == [{"model": CHAT.id, "messages": [{"role": "user", "content": "x"}],
                     "max_tokens": 1, "stream": True}], seen
    stats = Stats()
    stats.record(outcome)
    assert stats.buckets["stream"].total == 1 and stats.buckets["json"].total == 0
    assert stats.buckets["stream"].error_hist["http_503"] == 1
    assert dict(stats.buckets["stream"].fault_hist) == {"availability": 1}  # named by status, still capacity


async def test_capability_denial_is_terminal_while_a_route_shape_400_still_flips():
    """The flip keeps its purpose (#113: a payload this route cannot serve) while the router's own
    refusals stay terminal (#64's capability denial — every candidate already answered `false`, so the
    other route has the same answer and a retry only adds load)."""
    attempts: list[str] = []

    def deny(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return httpx.Response(400, json={"error": {"code": "capability_not_supported", "message": "no"}})

    outcome = await _probe_one(_mock_client(deny), CHAT, "x", False)
    assert outcome.error == "capability_not_supported"
    assert attempts == ["/v1/chat/completions"], attempts

    flipped: list[str] = []

    def wrong_route(request: httpx.Request) -> httpx.Response:
        flipped.append(request.url.path)
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(400, json={"error": {"code": "invalid_request_error",
                                                       "message": "unknown field"}})
        return _embed_ok(request)

    outcome = await _probe_one(_mock_client(wrong_route), CHAT, "x", False)
    assert outcome.ok and outcome.endpoint == "/v1/embeddings"
    assert flipped == ["/v1/chat/completions", "/v1/embeddings"], flipped  # the guard still works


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


# --------------------------------------------------------------------------- #113: embeddings payload validation

async def test_embeddings_success_reports_vector_count_and_dimension():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
            "usage": {"prompt_tokens": 4, "total_tokens": 4},
        })

    outcome = await _mock_client(handler).send(EMBED, prompt="hello")
    assert outcome.ok and outcome.endpoint == "/v1/embeddings"
    assert (outcome.embeddings, outcome.embed_dim) == (1, 3)
    assert outcome.prompt_tokens == 4


async def test_malformed_embeddings_payloads_fail_despite_status_200():
    """A 200 is not a passing embeddings test: every structural defect lands as a named failure."""
    cases = [
        ({"data": []}, "no_embedding_data"),
        ({"data": [{"embedding": []}]}, "missing_vector"),
        ({"data": [{"embedding": [0.1]}, {"embedding": [0.1, 0.2]}]}, "ragged_dimensions"),
        ({"data": [{"embedding": ["zero", "point-one"]}]}, "non_numeric_vector"),
        ({"data": [{"index": 0}]}, "missing_vector"),
        ({"usage": {"prompt_tokens": 1}}, "no_embedding_data"),
        # one input string, two vectors: the count must match the request (#113)
        ({"data": [{"embedding": [0.1, 0.2]}, {"embedding": [0.3, 0.4]}]}, "count_mismatch(2!=1)"),
    ]
    for payload, expected_error in cases:
        def handler(request: httpx.Request, _payload: dict = payload) -> httpx.Response:
            return httpx.Response(200, json=_payload)

        outcome = await _mock_client(handler).send(EMBED, prompt="hello")
        assert not outcome.ok, payload
        assert outcome.status_code == 200  # the status passed; the payload did not
        assert expected_error in (outcome.error or ""), payload


async def test_send_feature_routes_embedding_spec_to_embeddings_with_validated_batch_body():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"data": [
            {"object": "embedding", "index": 0, "embedding": [0.1, 0.2]},
            {"object": "embedding", "index": 1, "embedding": [0.3, 0.4]},
        ]})

    body = {"model": EMBED.id, "input": ["alpha", "beta"]}
    outcome = await _mock_client(handler).send_feature(EMBED, feature="steady", body=body, stream=False)
    assert outcome.ok
    assert seen == [("/v1/embeddings", body)]  # batch list input reaches the embeddings route verbatim
    assert (outcome.embeddings, outcome.embed_dim) == (2, 2)  # one vector per input, uniform dimension


async def test_send_feature_rejects_stream_for_embedding_specs_without_http():
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return _embed_ok(request)

    outcome = await _mock_client(handler).send_feature(
        EMBED, feature="steady", body={"model": EMBED.id, "input": "x"}, stream=True,
    )
    assert not outcome.ok
    assert outcome.error == "stream_not_supported_for_embeddings"
    assert attempts == []  # rejected as a request-shape decision, no bogus HTTP streaming attempt


async def test_cmd_probe_reports_validated_vectors_and_fails_bad_payloads(capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [
                {"id": EMBED.id, "owned_by": EMBED.owned_by},
                {"id": CHAT.id, "owned_by": CHAT.owned_by},
            ]})
        if request.url.path == "/v1/embeddings":
            return httpx.Response(200, json={"data": [{"embedding": [0.5, 0.25, 0.75]}]})
        return _chat_ok(request)

    rc = await cmd_probe(_mock_client(handler), prompt="x", stream=False, model_filter=None)
    out = _out(capsys)
    assert rc == 0
    assert "requests=2  success=2  failed=0" in out
    assert "vec=1x3" in out  # the validated embeddings shape is reported, not just the status
    assert "tok=9/1" in out  # chat keeps its token column


async def test_cmd_probe_surfaces_structural_embeddings_failure_through_the_flip(capsys):
    """Home-route payload defects stay attributable even when the fallback route also fails."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": EMBED.id, "owned_by": EMBED.owned_by}]})
        if request.url.path == "/v1/embeddings":
            return httpx.Response(200, json={"data": [{"embedding": [0.1]}, {"embedding": [0.1, 0.2]}]})
        return httpx.Response(404, json={"error": {"code": "model_not_found"}})

    rc = await cmd_probe(_mock_client(handler), prompt="x", stream=False, model_filter=None)
    out = _out(capsys)
    assert rc == 2
    assert "requests=1  success=0  failed=1" in out
    assert "bad_embeddings_payload:ragged_dimensions" in out  # first route named in the error


# --------------------------------------------------------------------------- #182 Retry-After capture
async def test_json_refusal_captures_the_retry_after_hint():
    """A warm-gate refusal (503 model_warming + numeric `retry-after`) reaches the outcome field
    batchsoak's deferral path keys on — parsed from the real header, not assumed."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503, headers={"retry-after": "7"},
            json={"error": {"code": "model_warming", "type": "server_error",
                            "message": "model is warming on the pinned engine"}},
        )

    outcome = await _mock_client(handler).send(CHAT, prompt="hi")
    assert not outcome.ok and outcome.status_code == 503
    assert outcome.error == "model_warming"
    assert outcome.retry_after_s == 7.0


async def test_sse_refusal_captures_the_retry_after_hint():
    """The SSE path's non-200 branch captures the hint too — batchsoak mixes transports under
    --stream-pct, so a refusal on either path must be deferrable."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(503, headers={"retry-after": "12.5"},
                              json={"error": {"code": "model_warming"}})

    outcome = await _mock_client(handler).send(CHAT, prompt="hi", stream=True)
    assert outcome.streamed and not outcome.ok and outcome.status_code == 503
    assert outcome.retry_after_s == 12.5  # fractional seconds survive the parse


async def test_retry_after_http_date_or_negative_reads_as_no_hint():
    """Only the numeric-seconds form parses. The router always emits it; anything else (an
    HTTP-date, a negative) must NOT hand batchsoak an unusable sleep target — the refusal books
    immediately, exactly like a headerless one."""
    client = _mock_client(lambda request: httpx.Response(
        503, headers={"retry-after": "Fri, 23 Oct 2026 09:00:00 GMT"},
        json={"error": {"code": "model_warming"}}))
    assert (await client.send(CHAT, prompt="hi")).retry_after_s is None
    client = _mock_client(lambda request: httpx.Response(
        503, headers={"retry-after": "-3"}, json={"error": {"code": "queue_full"}}))
    assert (await client.send(CHAT, prompt="hi")).retry_after_s is None
