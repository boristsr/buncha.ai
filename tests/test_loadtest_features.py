"""#96: single-feature load-test modes — request shapes, classification, exit codes.

Every request must test exactly ONE feature; unsupported features (4xx) are recorded as skips,
5xx/transport as failures; queue-mode 503/504 are intended admission signals; a tool-call request
only "exercises" the feature when a tool_calls response actually comes back.
"""
from __future__ import annotations

import base64
import itertools
import pathlib
import struct
import sys
import zlib

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest.client import ModelSpec, Outcome, _payload_has_tool_calls  # noqa: E402
from scripts.loadtest.features import (  # noqa: E402
    IMAGE_B64,
    WEATHER_TOOL,
    cmd_features,
    feature_body,
    long_prompt,
)
from scripts.loadtest.run import _build_parser  # noqa: E402

CHAT = ModelSpec(id="stub.chat-model")
EMBED = ModelSpec(id="stub.embed-model", embedding=True)


class _StubFeatureClient:
    """Duck-typed RouterClient: answers feature requests per a canned responder."""

    def __init__(self, models, responder) -> None:
        self._models = models
        self._responder = responder
        self.sent: list[tuple[str, bool, dict]] = []

    async def list_models(self) -> list[ModelSpec]:
        return list(self._models)

    async def send_feature(self, spec, *, feature, body, stream) -> Outcome:
        self.sent.append((feature, stream, dict(body)))
        return self._responder(spec, feature, stream)


def _ok(spec, feature="chat", *, tool_calls=False) -> Outcome:
    return Outcome(spec.id, "/v1/chat/completions", True, 200, 10, feature=feature, tool_calls=tool_calls)


def _http(spec, status, error, feature="chat") -> Outcome:
    return Outcome(spec.id, "/v1/chat/completions", False, status, 5, error=error, feature=feature)


# --------------------------------------------------------------------------- request shapes
def test_each_feature_body_carries_exactly_one_feature():
    long_body = feature_body(CHAT, "long", 300)
    prompt = long_body["messages"][0]["content"]
    assert isinstance(prompt, str) and len(prompt.split()) >= 300
    assert "tools" not in long_body and "image_url" not in long_body  # long, but nothing else

    image_body = feature_body(CHAT, "image", 2048)
    content = image_body["messages"][0]["content"]
    assert isinstance(content, list) and any(part.get("type") == "image_url" for part in content)
    assert "tools" not in image_body  # image, but nothing else

    tools_body = feature_body(CHAT, "tools", 2048)
    assert tools_body["tools"] == [WEATHER_TOOL]
    assert isinstance(tools_body["messages"][0]["content"], str)
    assert len(tools_body["messages"][0]["content"].split()) < 25  # short prompt — tools only

    for feature in ("short", "queue"):
        body = feature_body(CHAT, feature, 2048)
        assert isinstance(body["messages"][0]["content"], str)
        assert "tools" not in body and len(body["messages"][0]["content"].split()) < 10


def test_long_prompt_is_deterministic_and_ends_with_instruction():
    a, b = long_prompt(120), long_prompt(120)
    assert a == b and a.endswith("Reply with exactly one word.")
    assert len(a.split()) >= 120


def _png_chunks(raw: bytes) -> dict[bytes, bytes]:
    """Parse PNG chunks and validate each CRC — proves the built image is structurally valid."""
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    chunks: dict[bytes, bytes] = {}
    off = 8
    while off < len(raw):
        (length,) = struct.unpack(">I", raw[off:off + 4])
        tag, data = raw[off + 4:off + 8], raw[off + 8:off + 8 + length]
        (stored_crc,) = struct.unpack(">I", raw[off + 8 + length:off + 12 + length])
        assert stored_crc == zlib.crc32(tag + data) & 0xFFFFFFFF
        chunks[tag] = data
        off += 12 + length
    return chunks


def test_tiny_png_is_a_real_png():
    chunks = _png_chunks(base64.b64decode(IMAGE_B64))
    assert set(chunks) == {b"IHDR", b"IDAT", b"IEND"}
    width, height, depth, color = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    assert (width, height, depth, color) == (8, 8, 8, 2)  # 8x8 RGB
    pixels = zlib.decompress(chunks[b"IDAT"])
    assert len(pixels) == 8 * (1 + 8 * 3)  # 8 filter-0 rows of 8 RGB pixels


def test_payload_tool_calls_detection():
    called = {"choices": [{"message": {"tool_calls": [{"id": "c1"}]}}]}
    plain = {"choices": [{"message": {"content": "Paris is sunny"}}]}
    assert _payload_has_tool_calls(called)
    assert not _payload_has_tool_calls(plain)
    assert not _payload_has_tool_calls(None)


# --------------------------------------------------------------------------- classification
async def test_image_4xx_is_a_skip_not_a_failure(capsys):
    def responder(spec, feature, stream):
        return _http(spec, 400, "engine_error", feature="image") if feature == "image" else _ok(spec)

    rc = await cmd_features(
        _StubFeatureClient([CHAT], responder), features=["image"], stream=False,
        context_tokens=64, parallel=2, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0  # unsupported is a skip: the matrix verdict stays PASS
    assert "skipped: engine rejects this feature (400" in out
    assert "skipped_4xx(unsupported)=1" in out  # each of the two transport sections skips once
    assert "verdict: PASS" in out


async def test_tools_requires_an_actual_tool_call_to_be_exercised(capsys):
    answered = await cmd_features(
        _StubFeatureClient([CHAT], lambda s, f, st: _ok(s, feature="tools")),
        features=["tools"], stream=False, context_tokens=64, parallel=2, model_filter=None,
    )
    out = capsys.readouterr().out
    assert answered == 0
    assert "answered WITHOUT a tool_calls response" in out
    assert "misses={'no_tool_call': 1}" in out  # per transport section

    called = await cmd_features(
        _StubFeatureClient([CHAT], lambda s, f, st: _ok(s, feature="tools", tool_calls=True)),
        features=["tools"], stream=False, context_tokens=64, parallel=2, model_filter=None,
    )
    out = capsys.readouterr().out
    assert called == 0
    assert "tool_calls confirmed" in out
    assert "exercised=1/1" in out  # per transport section


async def test_5xx_and_transport_failures_drive_exit_code_2(capsys):
    def responder(spec, feature, stream):
        return _http(spec, 502, "engine_unreachable", feature=feature)

    rc = await cmd_features(
        _StubFeatureClient([CHAT], responder), features=["short"], stream=True,
        context_tokens=64, parallel=2, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "--stream forces stream-only sections" in out or "stream-only" in out
    assert "verdict: FAILURES: 1 (5xx/transport)" in out


async def test_401_aborts_the_matrix_with_exit_1(capsys):
    def responder(spec, feature, stream):
        return _http(spec, 401, "invalid_api_key", feature=feature)

    rc = await cmd_features(
        _StubFeatureClient([CHAT], responder), features=["short", "image"], stream=False,
        context_tokens=64, parallel=2, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "AUTH 401" in out
    assert "client key rejected (401) — stopping the matrix" in out
    assert "image" not in out.split("stopping the matrix")[-1]  # the matrix stopped before feature 2


# --------------------------------------------------------------------------- queue mode
async def test_queue_mode_counts_admission_signals_without_failing(capsys):
    # Cycled so both transport sections (non-stream + stream) see the same 1-ok/1-503/1-504 mix.
    responses = itertools.cycle([
        _ok(CHAT, feature="queue"), _http(CHAT, 503, "server_overloaded", feature="queue"),
        _http(CHAT, 504, "queue_timeout", feature="queue"),
    ])

    def responder(spec, feature, stream):
        return next(responses)

    rc = await cmd_features(
        _StubFeatureClient([CHAT], responder), features=["queue"], stream=False,
        context_tokens=64, parallel=3, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0  # 503/504 in queue mode are the intended measurement, not faults
    assert "sent=  3 ok=  1 503= 1 504= 1" in out
    assert "queue_events(503+504)=2" in out
    assert "verdict: PASS" in out


# --------------------------------------------------------------------------- selection & plumbing
async def test_embedding_models_are_excluded_and_comparison_table_prints(capsys):
    rc = await cmd_features(
        _StubFeatureClient([CHAT, EMBED], lambda s, f, st: _ok(s, feature=f)),
        features=["short"], stream=False, context_tokens=64, parallel=2, model_filter=None,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "stub.embed-model" not in out  # feature modes are chat-route only
    assert "=== feature × transport comparison ===" in out
    assert "2 requests" in out  # one chat model x two transports


def test_features_subcommand_flags():
    args = _build_parser().parse_args(
        ["features", "--feature", "tools", "--feature", "queue", "--context-tokens", "128",
         "--parallel", "4", "--api-key", "k"]
    )
    assert args.command == "features"
    assert args.feature == ["tools", "queue"]
    assert args.context_tokens == 128 and args.parallel == 4
