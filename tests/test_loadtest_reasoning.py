"""#97: reasoning-effort comparison mode — fixed question, knob-only variation, verdicts, exits.

The mode compares the SAME question at each effort: non-reasoning models are skipped (4xx knob
rejection), engines that accept-but-ignore the knob get an IGNORED verdict, and only 5xx/transport
errors count as faults. A baseline request without the knob carries the attribution between
"engine rejects the knob" and "model unusable".
"""
from __future__ import annotations

import itertools
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest.client import (  # noqa: E402
    ModelSpec,
    Outcome,
    _accumulate_sse,
    _extract_chat_answer,
)
from scripts.loadtest.reasoning import (  # noqa: E402
    REASONING_PROMPT,
    cmd_reasoning,
    reasoning_body,
)
from scripts.loadtest.run import _build_parser  # noqa: E402

CHAT = ModelSpec(id="stub.chat-model")
EMBED = ModelSpec(id="stub.embed-model", embedding=True)


class _StubReasoningClient:
    """Duck-typed RouterClient: answers reasoning requests per a canned responder."""

    def __init__(self, models, responder) -> None:
        self._models = models
        self._responder = responder
        self.sent: list[tuple[bool, dict]] = []

    async def list_models(self) -> list[ModelSpec]:
        return list(self._models)

    async def send_feature(self, spec, *, feature, body, stream, capture=False) -> Outcome:
        assert feature == "reasoning"
        self.sent.append((stream, dict(body)))
        return self._responder(spec, stream, body)


def _ok(spec, *, tok=None, rtok=None, rchars=0, achars=0, stream=False) -> Outcome:
    return Outcome(
        spec.id, "/v1/chat/completions (stream)" if stream else "/v1/chat/completions",
        True, 200, 100, completion_tokens=tok, content_chars=achars,
        reasoning_chars=rchars, reasoning_tokens=rtok, feature="reasoning",
    )


def _http(spec, status, error) -> Outcome:
    return Outcome(spec.id, "/v1/chat/completions", False, status, 5, error=error, feature="reasoning")


# --------------------------------------------------------------------------- request shapes
def test_every_request_uses_the_same_question_and_only_varies_the_knob():
    baseline = reasoning_body(CHAT, REASONING_PROMPT, knob=None, effort=None, max_tokens=1024)
    assert "reasoning_effort" not in baseline
    low = reasoning_body(CHAT, REASONING_PROMPT, knob="reasoning_effort", effort="low", max_tokens=1024)
    high = reasoning_body(CHAT, REASONING_PROMPT, knob="reasoning_effort", effort="high", max_tokens=1024)
    assert low["reasoning_effort"] == "low" and high["reasoning_effort"] == "high"
    # Identical apart from the knob: same question, same cap, same message shape.
    stripped = [{k: v for k, v in b.items() if k != "reasoning_effort"} for b in (baseline, low, high)]
    assert stripped[0] == stripped[1] == stripped[2]
    # Engine-specific knob spelling (the --knob seam) just renames the field.
    think = reasoning_body(CHAT, REASONING_PROMPT, knob="thinking_budget", effort="high", max_tokens=1024)
    assert think["thinking_budget"] == "high" and "reasoning_effort" not in think


def test_answer_extraction_reads_openai_llamacpp_and_deepseek_shapes():
    openai_shape = {"choices": [{"message": {"content": "Answer: 112 minutes"}}],
                    "usage": {"completion_tokens": 90,
                              "completion_tokens_details": {"reasoning_tokens": 64}}}
    assert _extract_chat_answer(openai_shape) == (len("Answer: 112 minutes"), 0, 64)

    llamacpp_shape = {"choices": [{"message": {"content": "112", "reasoning": "60km/45min -> speed..."}}]}
    a, r, rt = _extract_chat_answer(llamacpp_shape)
    assert (a, r, rt) == (3, len("60km/45min -> speed..."), None)

    deepseek_shape = {"choices": [{"message": {"content": "x", "reasoning_content": "thinking..."}}],
                      "usage": {"reasoning_tokens": 12}}
    assert _extract_chat_answer(deepseek_shape) == (1, len("thinking..."), 12)

    assert _extract_chat_answer(None) == (0, 0, None)


def test_sse_capture_accumulates_deltas_and_usage():
    a, r, ct, rt = 0, 0, None, None
    a, r, ct, rt = _accumulate_sse('{"choices":[{"delta":{"reasoning":"think"}}]}', a, r, ct, rt)
    a, r, ct, rt = _accumulate_sse('{"choices":[{"delta":{"content":"Answer: "}}]}', a, r, ct, rt)
    a, r, ct, rt = _accumulate_sse('{"choices":[{"delta":{"content":"112 minutes"}}]}', a, r, ct, rt)
    a, r, ct, rt = _accumulate_sse('{"usage":{"completion_tokens":77,'
                                   '"completion_tokens_details":{"reasoning_tokens":40}}}', a, r, ct, rt)
    _accumulate_sse("[DONE]", a, r, ct, rt)  # DONE line changes nothing
    assert (a, r, ct, rt) == (len("Answer: 112 minutes"), len("think"), 77, 40)


# --------------------------------------------------------------------------- verdicts
async def test_varying_outputs_yield_varies_verdict(capsys):
    # Non-stream tokens grow with effort (reasoning depth exposed); stream mirrors via chars.
    tok = {"low": 60, "medium": 140, "high": 310}

    def responder(spec, stream, body):
        effort = body.get("reasoning_effort")
        if effort is None:
            return _ok(spec, tok=45, achars=80)
        if stream:
            return _ok(spec, tok=tok[effort], achars=tok[effort] * 2, stream=True)
        return _ok(spec, tok=tok[effort], rtok=tok[effort] // 2, achars=tok[effort])

    rc = await cmd_reasoning(
        _StubReasoningClient([CHAT], responder), question=REASONING_PROMPT, knob="reasoning_effort",
        efforts=["low", "medium", "high"], max_tokens=1024, stream=False, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "verdict: VARIES — output lengths 60/140/310" in out
    assert "varies=1 ignored=0 skipped=0" in out
    assert "7 requests" in out  # baseline + 3 efforts x 2 transports


async def test_identical_outputs_are_attributed_to_an_ignored_knob(capsys):
    def responder(spec, stream, body):
        return _ok(spec, tok=42, achars=100, stream=stream)

    rc = await cmd_reasoning(
        _StubReasoningClient([CHAT], responder), question=REASONING_PROMPT, knob="reasoning_effort",
        efforts=["low", "medium", "high"], max_tokens=1024, stream=False, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0  # ignoring the knob is a finding, not a fault
    assert "verdict: IGNORED — identical output across efforts (42/42/42)" in out
    assert "varies=0 ignored=1 skipped=0" in out


async def test_knob_rejection_is_a_clean_skip_not_a_failure(capsys):
    def responder(spec, stream, body):
        if "reasoning_effort" in body:
            return _http(spec, 400, "unsupported_param")
        return _ok(spec, tok=42, achars=100, stream=stream)

    rc = await cmd_reasoning(
        _StubReasoningClient([CHAT], responder), question=REASONING_PROMPT, knob="reasoning_effort",
        efforts=["low", "medium", "high"], max_tokens=1024, stream=False, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0  # non-reasoning model: skipped, never a manufactured failure
    assert "verdict: SKIPPED — engine rejects the knob (4xx unsupported_param)" in out
    assert "varies=0 ignored=0 skipped=1" in out


async def test_baseline_4xx_skips_the_matrix_for_that_model(capsys):
    def responder(spec, stream, body):
        return _http(spec, 404, "model_not_found")

    rc = await cmd_reasoning(
        _StubReasoningClient([CHAT], responder), question=REASONING_PROMPT, knob="reasoning_effort",
        efforts=["low", "medium", "high"], max_tokens=1024, stream=False, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "verdict: SKIPPED — model rejects even the baseline request (4xx)" in out
    # The knob runs never happen once the baseline itself 4xx'd.
    assert "Reasoning comparison: stub.chat-model" in out
    assert "1 requests" in out


async def test_5xx_and_transport_faults_drive_exit_2(capsys):
    def responder(spec, stream, body):
        if body.get("reasoning_effort") == "high":
            return _http(spec, 502, "engine_unreachable")
        return _ok(spec, tok=50, achars=90, stream=stream)

    rc = await cmd_reasoning(
        _StubReasoningClient([CHAT], responder), question=REASONING_PROMPT, knob="reasoning_effort",
        efforts=["low", "medium", "high"], max_tokens=1024, stream=False, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "2 5xx/transport failures" in out  # one per transport at effort=high
    assert "FAULT: 502" in out


async def test_401_aborts_the_comparison_with_exit_1(capsys):
    def responder(spec, stream, body):
        return _http(spec, 401, "invalid_api_key")

    rc = await cmd_reasoning(
        _StubReasoningClient([CHAT], responder), question=REASONING_PROMPT, knob="reasoning_effort",
        efforts=["low", "medium", "high"], max_tokens=1024, stream=False, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "client key rejected (401) — stopping the comparison" in out


async def test_embedding_models_excluded_and_only_knob_varies_across_sent_bodies(capsys):
    responses = itertools.cycle([_ok(CHAT, tok=10, achars=20), _ok(CHAT, tok=11, achars=22),
                                 _ok(CHAT, tok=12, achars=24), _ok(CHAT, tok=13, achars=26),
                                 _ok(CHAT, tok=14, achars=28), _ok(CHAT, tok=15, achars=30),
                                 _ok(CHAT, tok=16, achars=32)])

    def responder(spec, stream, body):
        return next(responses)

    stub = _StubReasoningClient([CHAT, EMBED], responder)
    rc = await cmd_reasoning(
        stub, question=REASONING_PROMPT, knob="reasoning_effort",
        efforts=["low", "medium", "high"], max_tokens=512, stream=False, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "stub.embed-model" not in out
    questions = {b["messages"][0]["content"] for _, b in stub.sent}
    assert questions == {REASONING_PROMPT}  # fixed question across every single request
    caps = {b["max_tokens"] for _, b in stub.sent}
    assert caps == {512}
    streams = [s for s, _ in stub.sent]
    assert streams[0] is False  # baseline is non-streaming
    assert False in streams[1:] and True in streams[1:]  # both transports get knob runs


def test_reasoning_subcommand_flags():
    args = _build_parser().parse_args(
        ["reasoning", "--efforts", "minimal,high", "--max-tokens", "256", "--knob", "thinking",
         "--api-key", "k"]
    )
    assert args.command == "reasoning"
    assert args.efforts == "minimal,high"
    assert args.max_tokens == 256 and args.knob == "thinking"
    assert args.question == REASONING_PROMPT
