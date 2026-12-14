"""#434: an engine's streamed answer, put back into the body a non-streaming caller asked for.

`proxy/reassemble.py` is the only place the router turns `chat.completion.chunk` bytes back into a
`chat.completion` document, and it exists because of a measured asymmetry: the same 18 s of engine work
arrives as 0.9 ms or 18.2 s of silence depending on one flag on the upstream request (#432). Asking for
`stream: true` fixes the wait, and this module is what makes the fix invisible — which means its failures
are invisible too. Every test below is therefore about a *silent* difference: a clause that never made it
into the body, a tool call whose arguments lost a piece, usage that arrived empty and priced an answer as
free.

Grouping:

* **the body is the answer** — content, reasoning, tool calls, logprobs, finish reasons, and the numbers
  the ledger computes cost from;
* **framing is not the answer** — the same stream fed whole, line by line, and one byte at a time has to
  produce one body, because the router is handed transport chunks, not SSE events;
* **what it refuses** — a truncated stream, an unknown chunk document, an error inside a 200. A reassembler
  that guesses ships a short reply with a 200 and a happy percentage beside it, which is the one outcome
  this feature may not have.

Nothing here touches an engine: the bytes are written out below, in the shape vLLM, llama.cpp, LM Studio
and Ollama put on the wire. Whether each family's *numbers* match its own non-streamed body is a per-family
measurement no unit test can make — that is `scripts/loadtest/streamprobe.py`'s question, and the ruling
makes a family answer it before the default turns on for it.
"""
from __future__ import annotations

import json
import random
from collections.abc import Iterable

import pytest

from buncha_ai.proxy.reassemble import (
    REASSEMBLABLE,
    Reassembler,
    StreamNotReassemblable,
    reassemblable,
)

CHAT = "/v1/chat/completions"
COMPLETIONS = "/v1/completions"


def event(payload: object) -> bytes:
    """One SSE event, in the spelling OpenAI-compatible engines use."""
    if payload is DONE_SENTINEL:
        return b"data: [DONE]\n\n"
    return f"data: {json.dumps(payload)}\n\n".encode()


DONE_SENTINEL = object()


def stream(*events: object) -> bytes:
    return b"".join(event(one) for one in events)


def chunk(**fields: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "qwen/qwen3-4b",
        "choices": [],
    }
    base.update(fields)
    return base


def delta_chunk(content: str | None, **extra: object) -> dict[str, object]:
    return chunk(choices=[{"index": 0, "delta": {"content": content}, **extra}])


def feed(events: Iterable[object], path: str = CHAT, *, piece: int | None = None) -> bytes:
    """Run the reassembler over a stream, optionally in `piece`-sized transport chunks."""
    raw = stream(*events)
    return feed_bytes(raw, path, piece=piece)


def feed_bytes(raw: bytes, path: str = CHAT, *, piece: int | None = None) -> bytes:
    reassembler = Reassembler(path=path)
    if piece is None:
        reassembler.feed(raw)
    else:
        for start in range(0, len(raw), piece):
            reassembler.feed(raw[start:start + piece])
    return reassembler.body()


def body_of(events: Iterable[object], path: str = CHAT) -> dict[str, object]:
    return json.loads(feed(events, path))


SIMPLE = [
    chunk(choices=[{"index": 0, "delta": {"role": "assistant", "content": ""}}]),
    delta_chunk("Keys appear here "),
    delta_chunk("after the server "),
    chunk(choices=[{"index": 0, "delta": {"content": "answers."}, "finish_reason": "stop"}]),
    chunk(choices=[], usage={"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15}),
    DONE_SENTINEL,
]


# ------------------------------------------------------------------ the body is the answer -------------

def test_a_streamed_answer_becomes_the_body_the_caller_asked_for() -> None:
    """The three deltas are one sentence, and the document around them is the non-streamed shape."""
    body = body_of(SIMPLE)
    assert body["object"] == "chat.completion"
    assert body["id"] == "chatcmpl-1" and body["created"] == 1700000000
    assert body["model"] == "qwen/qwen3-4b"
    assert body["choices"] == [{
        "index": 0,
        "finish_reason": "stop",
        "logprobs": None,
        "message": {"role": "assistant", "content": "Keys appear here after the server answers."},
    }]


def test_the_usage_numbers_survive_because_the_ledger_prices_from_them() -> None:
    """#434's verification gate in one assertion: cost comes from `usage`, so `usage` is not optional.

    The router bills from these fields, and a reassembly that lost them would not fail — it would record a
    200 with no tokens, which reads as a free request rather than as a bug. That is why the ruling makes
    usage survival a per-engine measurement rather than an assumption, and why this test pins the half
    that *is* testable here: the reassembler keeps whatever the engine sent, including the cached-token
    block the vLLM family puts under `prompt_tokens_details`.
    """
    events = [delta_chunk("x", finish_reason="stop"),
              chunk(choices=[], usage={"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10,
                                       "prompt_tokens_details": {"cached_tokens": 6}}),
              DONE_SENTINEL]
    reassembler = Reassembler(path=CHAT)
    reassembler.feed(stream(*events))
    assert reassembler.saw_usage
    assert json.loads(reassembler.body())["usage"]["prompt_tokens_details"] == {"cached_tokens": 6}


def test_an_engine_that_sends_no_usage_is_said_so_rather_than_invented() -> None:
    """No usage is a fact about the engine, and the difference between "none" and "zero" is a bill."""
    events = [delta_chunk("x", finish_reason="stop"), DONE_SENTINEL]
    reassembler = Reassembler(path=CHAT)
    reassembler.feed(stream(*events))
    assert not reassembler.saw_usage
    assert json.loads(reassembler.body())["usage"] == {}


def test_reasoning_a_non_streamed_body_would_carry_is_not_dropped() -> None:
    """The thinking blocks the reasoning families stream are part of the answer's shape, not noise.

    A body that dropped them would still read fine to a human and differently to a client that renders
    them — and the content itself would be unchanged, so nothing downstream would notice.
    """
    events = [
        chunk(choices=[{"index": 0, "delta": {"reasoning_content": "count the keys"}}]),
        chunk(choices=[{"index": 0, "delta": {"content": "three"}, "finish_reason": "stop"}]),
        DONE_SENTINEL,
    ]
    message = body_of(events)["choices"][0]["message"]  # type: ignore[index]
    assert message == {"role": "assistant", "content": "three", "reasoning_content": "count the keys"}


def test_parallel_tool_calls_stay_two_calls_and_their_arguments_stay_whole() -> None:
    """The one stream shape that a naive concatenation destroys.

    An engine interleaves two tool calls token by token, and which call a piece belongs to is carried by
    `index`, not by order of appearance. Joined in arrival order this becomes one call with two names and
    an argument blob that is not JSON — and it fails *silently*, because the body parses and the caller's
    tool never runs.
    """
    # The argument JSON split across two deltas, spelled in pieces so this file's own quoting cannot be
    # what makes the test pass: the assertion below compares against their concatenation.
    first_piece = "{\"city\":"
    second_piece = " \"Oslo\"}"

    def call(index: int, **fields: object) -> dict[str, object]:
        return {"index": index, **fields}

    events = [
        chunk(choices=[{"index": 0, "delta": {"role": "assistant", "tool_calls": [
            call(0, id="call_a", type="function", function={"name": "get_", "arguments": ""})]}}]),
        chunk(choices=[{"index": 0, "delta": {"tool_calls": [
            call(0, function={"arguments": first_piece}),
            call(1, id="call_b", type="function", function={"name": "convert", "arguments": "{}"}),
        ]}}]),
        chunk(choices=[{"index": 0,
                        "delta": {"tool_calls": [call(0, function={"arguments": second_piece})]},
                        "finish_reason": "tool_calls"}]),
        DONE_SENTINEL,
    ]
    message = body_of(events)["choices"][0]["message"]  # type: ignore[index]
    assert message["content"] is None or message["content"] == ""
    assert message["tool_calls"] == [
        {"id": "call_a", "type": "function",
         "function": {"name": "get_", "arguments": first_piece + second_piece}},
        {"id": "call_b", "type": "function", "function": {"name": "convert", "arguments": "{}"}},
    ]
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"city": "Oslo"}
    assert body_of(events)["choices"][0]["finish_reason"] == "tool_calls"  # type: ignore[index]


def test_logprobs_arrive_per_token_and_leave_as_one_list() -> None:
    """A caller that asked for logprobs gets the list, not the stream's fragments."""
    events = [
        chunk(choices=[{"index": 0, "delta": {"content": "a"},
                        "logprobs": {"content": [{"token": "a", "logprob": -0.1}]}}]),
        chunk(choices=[{"index": 0, "delta": {"content": "b"},
                        "logprobs": {"content": [{"token": "b", "logprob": -0.2}]},
                        "finish_reason": "stop"}]),
        DONE_SENTINEL,
    ]
    body = body_of(events)
    assert [one["token"] for one in body["choices"][0]["logprobs"]["content"]] == ["a", "b"]  # type: ignore[index]


def test_a_completions_door_gets_a_completions_body() -> None:
    """`/v1/completions` streams `text`, not a message, and its body is not a chat one."""
    events = [
        {"id": "cmpl-1", "object": "text_completion", "created": 1700000000, "model": "gemma",
         "choices": [{"index": 0, "text": "Yer ", "finish_reason": ""}]},
        {"id": "cmpl-1", "object": "text_completion", "created": 1700000000, "model": "gemma",
         "choices": [{"index": 0, "text": "keys", "finish_reason": "stop"}]},
        {"id": "cmpl-1", "object": "text_completion", "created": 1700000000, "model": "gemma",
         "choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}},
        DONE_SENTINEL,
    ]
    body = body_of(events, COMPLETIONS)
    assert body["object"] == "text_completion"
    assert body["choices"][0]["text"] == "Yer keys"  # type: ignore[index]
    assert "message" not in body["choices"][0]  # type: ignore[index]


def test_a_second_choice_is_kept_as_a_second_choice() -> None:
    """`n=2` is one stream with two interleaved answers; a body that keeps one of them is a lie."""
    events = [
        chunk(choices=[{"index": 0, "delta": {"content": "one"}}]),
        chunk(choices=[{"index": 1, "delta": {"content": "two"}}]),
        chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"},
                       {"index": 1, "delta": {}, "finish_reason": "length"}]),
        DONE_SENTINEL,
    ]
    body = body_of(events)
    assert [(c["message"]["content"], c["finish_reason"]) for c in body["choices"]] == [  # type: ignore[index]
        ("one", "stop"), ("two", "length"),
    ]


def test_fields_this_module_has_never_heard_of_reach_the_caller() -> None:
    """Engines add top-level and per-choice fields; reassembly may not be where they are quietly dropped.

    `system_fingerprint` is the one a client can act on, so it is the example, but the rule is the general
    one: an unmodelled field is copied, because dropping it is a difference the caller cannot see.
    """
    events = [
        chunk(system_fingerprint="abc123", choices=[
            {"index": 0, "delta": {"content": "x"}, "vendor_score": 0.5, "finish_reason": "stop"}]),
        DONE_SENTINEL,
    ]
    body = body_of(events)
    assert body["system_fingerprint"] == "abc123"
    assert body["choices"][0]["vendor_score"] == 0.5  # type: ignore[index]


# ------------------------------------------------------------------ framing is not the answer -------

def test_the_same_stream_in_any_transport_pieces_makes_one_body() -> None:
    """The reassembler sees chunks, not events: an event can be split anywhere or two can share a chunk.

    Byte-at-a-time is not a torture test — it is what a keep-alive-dotted tunnel transport does to a
    stream, and the failure mode is a body that silently stops at whichever boundary landed mid-`data:`.
    """
    raw = stream(*SIMPLE)
    whole = feed_bytes(raw)
    assert feed_bytes(raw, piece=1) == whole
    assert feed_bytes(raw, piece=7) == whole
    rng = random.Random(434)  # the repo's rule for a randomised test: reproducible, and the seed is quoted
    for _ in range(20):
        reassembler = Reassembler(path=CHAT)
        cursor = 0
        while cursor < len(raw):
            step = rng.randint(1, 40)
            reassembler.feed(raw[cursor:cursor + step])
            cursor += step
        assert reassembler.body() == whole, "random piece sizes broke the body at one of the splits"


def test_a_keep_alive_or_comment_line_is_not_an_answer() -> None:
    """Engines and proxies pad a slow stream with `: ping`; #159's injected metadata is likewise not text."""
    raw = (b": ping\n\n"
           + b"data: {\"id\":\"x\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"m\","
             b"\"choices\":[{\"index\":0,\"delta\":{\"content\":\"a\"},\"finish_reason\":\"stop\"}]}\n\n"
           + b"event: ping\ndata: {\"type\":\"ping\"}\n\n"
           + b"data: [DONE]\n\n")
    assert json.loads(feed_bytes(raw))["choices"][0]["message"]["content"] == "a"  # type: ignore[index]


def test_crlf_framing_is_the_same_stream() -> None:
    """llama.cpp and several proxies frame with `\\r\\n`; a parser that only knew `\\n` would return nothing."""
    raw = stream(*SIMPLE).replace(b"\n", b"\r\n")
    assert json.loads(feed_bytes(raw))["choices"][0]["message"]["content"] == (  # type: ignore[index]
        "Keys appear here after the server answers."
    )


# ------------------------------------------------------------------------------ what it refuses -----

def test_a_stream_that_stops_mid_answer_is_refused_not_answered_shortly() -> None:
    """The one failure this feature may not have: a 200 whose body is half an answer.

    Nothing distinguishes it downstream — the JSON parses, the usage looks plausible, the caller reads a
    terse reply — so the choice is made here, where the missing `finish_reason` is still visible.
    """
    raw = stream(delta_chunk("Keys appear here after the serv"))
    with pytest.raises(StreamNotReassemblable, match="ended mid-choice"):
        feed_bytes(raw)


def test_an_error_inside_a_200_stream_is_an_error() -> None:
    """#231's lied-200, in its streamed form: the engine is saying something failed, not answering."""
    events = [delta_chunk("x"),
              {"error": {"message": "CUDA out of memory", "type": "server_error"}, "choices": []}]
    with pytest.raises(StreamNotReassemblable, match="error inside"):
        feed_bytes(stream(*events))


def test_an_empty_finish_reason_is_not_an_answer_ending() -> None:
    """vLLM's completions stream puts `""` on every chunk while it is still generating.

    Reading that as a finish reason would let the mid-answer cut pass the check above and return a short
    body with a 200 — the exact failure this module exists to refuse — so only a non-empty reason counts.
    """
    events = [
        {"id": "cmpl-1", "object": "text_completion", "created": 1, "model": "gemma",
         "choices": [{"index": 0, "text": "Yer ", "finish_reason": ""}]},
        {"id": "cmpl-1", "object": "text_completion", "created": 1, "model": "gemma",
         "choices": [{"index": 0, "text": "keys", "finish_reason": ""}]},
    ]
    with pytest.raises(StreamNotReassemblable, match="ended mid-choice"):
        feed_bytes(stream(*events), COMPLETIONS)


def test_a_document_this_router_has_no_body_mapping_for_is_refused() -> None:
    """A Responses-API payload on the wire is a different document, not a chat chunk with new keys.

    `object: "response"` is what a `response.completed` event actually carries, and its answer lives in
    `response.output_text` — reassembling that by analogy to the OpenAI shape would produce JSON that
    parses and answers a different question, so the unknown name is refused here rather than mapped.
    """
    events = [{"type": "response.completed", "object": "response",
              "response": {"id": "resp_1", "object": "response", "output_text": "x"}}]
    with pytest.raises(StreamNotReassemblable, match="no non-streamed body"):
        feed_bytes(stream(*events))


def test_a_stream_of_metadata_only_is_refused_as_having_no_answer() -> None:
    """Keep-alives and status events are not an answer, and a stream of only them is not a 200 body.

    This is the other half of ignoring metadata: the events are dropped, and dropping every one of them
    leaves nothing to answer with, which has to be a refusal rather than an empty reply.
    """
    with pytest.raises(StreamNotReassemblable, match="no choices"):
        feed_bytes(b"event: ping\ndata: {\"type\": \"ping\"}\n\n" + stream(DONE_SENTINEL))


def test_answering_the_wrong_door_with_the_wrong_document_is_refused() -> None:
    """A completions caller whose engine sent chat chunks must not be handed a converted body."""
    with pytest.raises(StreamNotReassemblable, match="at a caller asking on"):
        feed_bytes(stream(delta_chunk("x")), COMPLETIONS)


def test_a_data_line_that_is_not_json_is_refused() -> None:
    """An engine that streams an HTML error page from a 200 has said something is wrong, visibly."""
    with pytest.raises(StreamNotReassemblable, match="not JSON"):
        feed_bytes(b"data: <html>bad gateway</html>\n\n")


def test_a_stream_with_no_choices_at_all_is_refused() -> None:
    """`[DONE]` with nothing before it is an empty answer, and an empty answer is not what was asked."""
    with pytest.raises(StreamNotReassemblable, match="no choices"):
        feed_bytes(stream(DONE_SENTINEL))


def test_done_alone_is_enough_to_call_an_answer_finished() -> None:
    """The transport's own `[DONE]` says the stream ended, even from an engine that omits finish_reason.

    Stated as its own test because it is the exemption that keeps a real family working: refusing every
    stream that lacked a `finish_reason` would be the safe rule, and it would also be wrong about engines
    that end cleanly. The probe is what tells the two apart, which is why the default waits for it.
    """
    events = [delta_chunk("x"), DONE_SENTINEL]
    assert json.loads(feed(events))["choices"][0]["message"]["content"] == "x"  # type: ignore[index]


def test_a_chunk_after_done_is_a_trailer_not_a_second_answer() -> None:
    """Some engines pad the tail; nothing after the terminal marker may re-open the body."""
    raw = stream(*SIMPLE) + stream(delta_chunk(" and this was never asked for"))
    assert json.loads(feed_bytes(raw))["choices"][0]["message"]["content"] == (  # type: ignore[index]
        "Keys appear here after the server answers."
    )


# ---------------------------------------------------------------------------- the door guard --------

def test_exactly_two_doors_are_reassemblable() -> None:
    """The scope of #434's mechanism, as a fact the code and the docs have to agree on.

    Adding a door means writing its chunk→body mapping and measuring usage on it, so a door appearing here
    without either is the change this test is for.
    """
    assert sorted(REASSEMBLABLE) == sorted([COMPLETIONS, CHAT])
    assert reassemblable(CHAT) and reassemblable(COMPLETIONS)
    for door in ("/v1/responses", "/v1/messages", "/v1/embeddings", "/v1/images/generations"):
        assert not reassemblable(door), door
