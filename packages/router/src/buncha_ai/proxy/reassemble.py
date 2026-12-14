"""Turn an engine's streamed answer back into the single JSON body the caller asked for (#434).

The caller sent `stream: false`. When a server's `stream_to_upstream` flag is on the router asks the
engine for `stream: true` instead — because an engine that is still thinking has already sent its headers,
so the caller's wait stops depending on whether that particular engine starts its non-streamed response
before its answer exists (#432 measured the same 18 s of engine work as either 0.9 ms or 18.2 s of silence,
decided by that one flag) — and this module puts the answer back together again so the caller never learns
the difference.

The rule the whole module is written to is #434's ruling point 4: **a reassembled answer has to carry the
same numbers as the body the engine would have sent, or the ledger lies.** The cost and throughput columns
are computed from `usage`, and a body that quietly lost a clause is worse than a refused request: it
prices an answer that never happened and prints a shorter reply than the engine wrote. So this code
concatenates, it does not summarise, and where the stream is not something it can rebuild faithfully it
raises :class:`StreamNotReassemblable` and lets the caller refuse the *mechanism* rather than the answer.

What it refuses, and why each one is a refusal rather than a guess:

* **a stream that stops without finishing.** Every choice carries a `finish_reason`, or the transport's own
  `[DONE]` arrived. Anything else is a truncated answer, and a truncated answer returned with a 200 is the
  one failure mode this feature must never ship: the caller cannot tell a cut-off reply from a terse one.
* **an `object` it does not know.** `chat.completion.chunk` and the completions-family chunk are modelled
  because those are the two bodies this router passes through with a documented chunk→body mapping. A
  Responses-API or Anthropic stream is a different document with different fields, and reassembling one by
  analogy to the OpenAI shape would produce JSON that parses and means something else.
* **an error inside the body.** An engine that answers 200 and puts `{"error": …}` on the stream is saying
  something failed, and #231 already treats a lied-200 as a fact worth naming rather than an answer.

It is deliberately not a translator: the output is the shape the *engine* would have produced for a
non-streamed request, because the caller's own client is what has to read it.

Usage needs a word of its own. A streamed answer carries `usage` only if the engine chooses to
(`stream_options.include_usage` asks for it, and per #159 the router already knows which families accept
that ask and which emit usage unasked), so the reassembler takes whatever arrives and reports whether it
saw any. Whether the numbers *match* the non-streamed body is the per-family question the ruling gates the
default on, and `scripts/loadtest/streamprobe.py` is the tool that asks an engine that in the open.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

# Chunk `object` values this module can rebuild a body from. The completions family is spelled both ways
# in the wild — vLLM has shipped `text_completion.chunk` and plain `text_completion` — so both are listed
# rather than one of them being refused as unknown.
CHAT_CHUNK = "chat.completion.chunk"
COMPLETION_CHUNKS = frozenset({"text_completion.chunk", "text_completion"})

# The `error_class` on the ledger row and the `code` on the caller's envelope for a stream this module
# refused (#271's vocabulary rule: the Requests page filter and the client's error code name one
# condition with one name). It is the router's own translation failing, not an engine being sick, which
# is why it is not `upstream_5xx` and why the server is charged nothing that a healthy engine deserves.
NOT_REASSEMBLABLE = "stream_not_reassemblable"

# Top-level chunk keys the body derives rather than inherits: `object` is rewritten, `choices` and
# `usage` are accumulated, and `id`/`created`/`model` come from the first chunk that carried one.
_DERIVED = frozenset({"object", "choices", "usage", "id", "created", "model"})
# The per-choice equivalents: everything else a choice carries (`logprobs` beyond the list this module
# merges, a vendor's own scoring block) is copied from the chunk that had it, so a field this file has
# never heard of still reaches the caller instead of being silently dropped by the reassembly.
_DERIVED_CHOICE = frozenset({"index", "delta", "message", "text", "finish_reason", "logprobs"})

DONE = b"[DONE]"

# The doors #434's mechanism serves: the two OpenAI generation routes whose streamed and non-streamed
# bodies this router passes through and whose chunk→body mapping is documented. `/v1/responses` and
# `/v1/messages` stream documents of their own — a `response.completed` payload, a `message_delta` with
# block indices — and rebuilding those by analogy to the OpenAI shape is how you ship JSON that parses and
# answers a different question, so they are refused by the guard in `stream_upstream_for`, not here.
REASSEMBLABLE: dict[str, str] = {"/v1/chat/completions": "chat", "/v1/completions": "completions"}


def reassemblable(path: str) -> bool:
    """Whether a non-streamed request on this door can be served from a streamed engine answer."""
    return path in REASSEMBLABLE


class StreamNotReassemblable(Exception):
    """This stream cannot be turned back into the body the caller asked for.

    Carries the reason in a sentence, because the two places it is used both put it in front of a human:
    the refusal the caller sees, and the `stream_reassembly_failed` row that has to explain on the Requests
    page why the router's own translation was blamed on an engine.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _Choice:
    """One choice's answer, assembled from however many chunks carried that index."""

    index: int
    content: str | None = None
    reasoning: str | None = None
    tool_calls: dict[int, dict[str, object]] = field(default_factory=dict)
    logprobs: dict[str, object] | None = None
    finish_reason: str | None = None
    role: str = "assistant"
    extra: dict[str, object] = field(default_factory=dict)
    saw_logprobs: bool = False

    @property
    def finished(self) -> bool:
        return self.finish_reason is not None


@dataclass
class Reassembler:
    """Feed it the engine's bytes, ask for the body at the end.

    A push accumulator rather than a reader, because the two things that need to be tested separately are
    the SSE framing and the JSON assembly: the tests feed it the same bytes in 1-byte, chunk-boundary, and
    whole-stream pieces and expect one body out, which is how a parser that assumed a `data:` line arrives
    in one piece gets caught.

    `path` is the door the caller used; it decides which body shape is expected, and an engine that answers
    the completions door with chat chunks is refused rather than converted.
    """

    path: str
    _want: str = ""  # "chat" | "completions", fixed by the first chunk's `object`
    _buf: bytearray = field(default_factory=bytearray)
    _data: bytearray = field(default_factory=bytearray)  # the `data:` lines of the event being read
    _choices: dict[int, _Choice] = field(default_factory=dict)
    _extra: dict[str, object] = field(default_factory=dict)
    _usage: dict[str, object] | None = None
    _id: str | None = None
    _created: int | None = None
    _model: str | None = None
    _done: bool = False

    # --- feeding -------------------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        """Absorb one transport chunk; complete SSE events are parsed out of the buffer.

        Splitting on `\\n\\n` is the SSE event boundary; `\\r\\n` is normalised first because llama.cpp and
        several proxies emit it and a body that silently dropped every `data:` line would come back empty
        rather than wrong-looking.
        """
        if self._done:
            return  # past [DONE] there is nothing to parse but trailer bytes
        self._buf += chunk.replace(b"\r\n", b"\n")
        while (sep := self._buf.find(b"\n\n")) >= 0 and not self._done:
            event, self._buf = bytes(self._buf[:sep]), self._buf[sep + 2:]
            self._event(event)

    def _event(self, event: bytes) -> None:
        self._data.clear()
        for line in event.split(b"\n"):
            if not line or line.startswith(b":"):
                continue  # a keep-alive comment, or the padding of a long gap
            name, _, value = line.partition(b":")
            if name.strip() != b"data":
                continue  # `event:`/`id:`/`retry:` — the OpenAI shape carries no meaning in them
            value = value[1:] if value.startswith(b" ") else value
            # Several `data:` lines are one payload joined by a newline — SSE's own rule, and the reason
            # this joins instead of keeping the last line.
            if self._data:
                self._data += b"\n"
            self._data += value
        if not self._data:
            return
        if self._data.strip() == DONE:
            self._done = True
            return
        self._chunk(self._data)

    def _chunk(self, payload: bytes) -> None:
        try:
            part = json.loads(payload)
        except ValueError as exc:
            raise StreamNotReassemblable(f"the engine sent a data line that is not JSON: {payload[:120]!r}") from exc
        if not isinstance(part, dict):
            raise StreamNotReassemblable(f"the engine sent a JSON {type(part).__name__} where a chunk belonged")
        if part.get("error") is not None:
            raise StreamNotReassemblable("the engine reported an error inside a 200 stream")
        object_name = part.get("object")
        if not isinstance(object_name, str):
            # Metadata on the same socket, not an answer: a `{"type": "ping"}`, or an engine's own status
            # event. Nothing accumulates from it, so an answer cannot gain or lose text through something
            # this module does not understand. A payload that carries *choices* without an `object` is a
            # chunk nobody can identify, and inferring its shape is exactly the silent difference this
            # module exists to refuse.
            if part.get("choices"):
                raise StreamNotReassemblable("the engine streamed a choice with no `object` to name its shape")
            return
        self._shape(object_name)
        for key, value in part.items():
            if key not in _DERIVED and value is not None:
                self._extra[key] = value
        if part.get("id") is not None:
            self._id = part["id"]
        if part.get("created") is not None:
            self._created = part["created"]
        if part.get("model") is not None:
            self._model = part["model"]
        if isinstance(part.get("usage"), dict):
            # Last one wins: an engine that repeats usage on its final chunk is stating the same total,
            # and the one that changes it mid-stream is a broken engine whose last word is the honest one.
            self._usage = part["usage"]
        for raw in part.get("choices") or []:
            if isinstance(raw, dict):
                self._choice(raw)

    def _shape(self, object_name: str) -> None:
        want = REASSEMBLABLE.get(self.path)
        if want is None:  # unreachable: the dispatch loop only reassembles a reassemblable door
            raise StreamNotReassemblable(f"{self.path} is not a door this router reassembles")
        if object_name == CHAT_CHUNK:
            found = "chat"
        elif object_name in COMPLETION_CHUNKS:
            found = "completions"
        else:
            raise StreamNotReassemblable(
                f"the engine streamed {object_name!r}, which has no non-streamed body this router knows"
            )
        if found != want:
            raise StreamNotReassemblable(
                f"the engine streamed {object_name!r} at a caller asking on {self.path}"
            )
        self._want = want

    def _choice(self, raw: dict[str, object]) -> None:
        index = raw.get("index")
        if not isinstance(index, int):
            raise StreamNotReassemblable("a streamed choice carried no integer index")
        target = self._choices.setdefault(index, _Choice(index=index))
        for key, value in raw.items():
            if key not in _DERIVED_CHOICE and value is not None:
                target.extra[key] = value
        if raw.get("logprobs") is not None:
            # A streamed `logprobs` arrives per token and a body carries them as one block, so every list
            # the chunk holds is extended into the block and scalars (`finish_reason`) keep the last word.
            # `saw_logprobs` is what stops an engine that sends `logprobs: null` on every chunk from
            # becoming a body that says `[]` where it used to say `None`.
            target.saw_logprobs = True
            piece = raw["logprobs"]
            block = target.logprobs
            if not isinstance(piece, dict):
                block = block or {"content": []}
                target.logprobs = block
                entries = block.get("content")
                if isinstance(piece, list) and isinstance(entries, list):
                    entries.extend(piece)
            else:
                block = block if isinstance(block, dict) else {}
                target.logprobs = block
                for key, value in piece.items():
                    existing = block.get(key)
                    if isinstance(value, list) and isinstance(existing, list):
                        existing.extend(value)
                    else:
                        block[key] = value
        reason = raw.get("finish_reason")
        if isinstance(reason, str) and reason:
            # vLLM puts `""` on every chunk of an in-progress completions stream, which means "not yet",
            # not a finish reason. Taking it as one would let a truncated answer pass the check below.
            target.finish_reason = reason
        piece = raw.get("delta") if self._want == "chat" else raw.get("text")
        if self._want == "completions":
            if isinstance(piece, str):
                target.content = (target.content or "") + piece
            return
        if not isinstance(piece, dict):
            return
        if isinstance(piece.get("role"), str):
            target.role = piece["role"]
        if isinstance(piece.get("content"), str):
            target.content = (target.content or "") + piece["content"]
        # `reasoning_content` is what the reasoning families call the thinking they put on the wire; a
        # non-streamed body carries it, so dropping it here would shorten the answer the caller reads.
        for key in ("reasoning_content", "reasoning"):
            if isinstance(piece.get(key), str):
                target.reasoning = (target.reasoning or "") + piece[key]
        for call in piece.get("tool_calls") or []:
            if isinstance(call, dict):
                self._tool_call(target, call)

    def _tool_call(self, target: _Choice, call: dict[str, object]) -> None:
        """Merge one streamed tool-call delta into the call it belongs to.

        A tool call arrives split: the `id` and `function.name` on the first delta, then `arguments` in
        pieces. The `index` OpenAI puts on each delta is what says which call a piece belongs to — the
        order the calls *appear* in is not, because an engine interleaves two calls token by token. Without
        the index a parallel-tool-call answer comes back as one call with two names and a mangled JSON
        argument blob, which is the failure that would have made this whole feature look like a vLLM bug.
        """
        key = call.get("index") if isinstance(call.get("index"), int) else len(target.tool_calls)
        slot = target.tool_calls.setdefault(
            key, {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
        )
        function = slot.setdefault("function", {"name": "", "arguments": ""})
        if not isinstance(function, dict):  # cannot happen for a slot this method made; keeps mypy honest
            function = {"name": "", "arguments": ""}
            slot["function"] = function
        if call.get("id") is not None:
            slot["id"] = call["id"]
        if call.get("type") is not None:
            slot["type"] = call["type"]
        piece = call.get("function")
        if isinstance(piece, dict):
            if isinstance(piece.get("name"), str):
                function["name"] = str(function["name"]) + piece["name"]
            if isinstance(piece.get("arguments"), str):
                function["arguments"] = str(function["arguments"]) + piece["arguments"]

    # --- reading out -----------------------------------------------------------------

    @property
    def saw_usage(self) -> bool:
        """Whether the engine put `usage` on this stream at all.

        Not whether it is *right* — that comparison is the per-family measurement the ruling gates the
        default on, and it needs the engine's own non-streamed body to compare against, which only a probe
        against that engine has.
        """
        return self._usage is not None

    def body_dict(self) -> dict[str, object]:
        """The non-streamed body these chunks add up to, as the object the dispatch reads.

        Raises :class:`StreamNotReassemblable` unless the stream said how it ended: every choice has a
        `finish_reason`, or `[DONE]` arrived. That is the difference between "the model had nothing more to
        say" and "the connection did", and only the first may be answered with a 200 and a short reply.

        The dispatch reads the object rather than the bytes: `usage` feeds the ledger row, a
        `/v1/responses`-style `id` would feed the chain record, and §5 re-renders `model` to what this
        door reports. Serialising once at the end is what keeps that a read rather than a parse of JSON
        this module just wrote.
        """
        if not self._choices:
            raise StreamNotReassemblable("the engine's stream carried no choices at all")
        if not self._done and not all(choice.finished for choice in self._choices.values()):
            unfinished = sorted(index for index, choice in self._choices.items() if not choice.finished)
            raise StreamNotReassemblable(
                f"the engine's stream ended mid-choice (no finish_reason on choice {unfinished[0]})"
            )
        body: dict[str, object] = {
            "id": self._id,
            "object": "chat.completion" if self._want == "chat" else "text_completion",
            "created": self._created,
            "model": self._model,
        }
        body.update(self._extra)
        body["choices"] = [self._body_choice(choice) for _, choice in sorted(self._choices.items())]
        body["usage"] = self._usage if self._usage is not None else {}
        return body

    def body(self) -> bytes:
        """`body_dict()` rendered — the one body a non-streamed caller is answered with."""
        return json.dumps(self.body_dict(), ensure_ascii=False).encode("utf-8")

    def _body_choice(self, choice: _Choice) -> dict[str, object]:
        out: dict[str, object] = {"index": choice.index, "finish_reason": choice.finish_reason, "logprobs": None}
        if choice.saw_logprobs:
            out["logprobs"] = choice.logprobs
        out.update(choice.extra)
        if self._want == "completions":
            out["text"] = choice.content or ""
            return out
        message: dict[str, object] = {"role": choice.role, "content": choice.content}
        if choice.reasoning is not None:
            message["reasoning_content"] = choice.reasoning
        if choice.tool_calls:
            message["tool_calls"] = [choice.tool_calls[key] for key in sorted(choice.tool_calls)]
        out["message"] = message
        return out
