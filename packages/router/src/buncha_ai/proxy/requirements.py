"""What a request requires of the model (#64) — per-door requirement extraction.

Pure and database-free: it reads a parsed JSON request body (or a path, for endpoints whose
requirement is the endpoint itself) and answers which capability flags the request *needs*.
``proxy.eligibility`` applies that answer to each candidate's capability map — a candidate that
answers an explicit ``false`` for a required flag is excluded, one whose key is absent is merely
ranked last (#64 comment 5206), so this module never decides anything about servers.

Why the rules are per door (#192): the two wires spell the same need differently, and one of them
cannot express a need at all.

| Need | openai door | anthropic door |
|---|---|---|
| tool calling | ``tools`` / ``tool_choice``, or the legacy ``functions`` / ``function_call`` | ``tools`` / ``tool_choice`` |
| image input | content parts ``image_url`` / ``image``, the ``/v1/images`` input routes | content blocks ``image`` / ``document`` |
| audio | content parts ``input_audio``, or ``modalities``/``audio`` asking for audio out, the ``/v1/audio`` routes | content block ``audio`` |
| embeddings | the ``/v1/embeddings`` route | — (no embeddings on this wire) |
| reasoning | ``reasoning_effort`` / ``reasoning``, or ``thinking`` | ``thinking`` with a budget |
| structured output | ``response_format`` json_schema/json_object, Responses API ``text.format`` | **no shape exists** |

That last row is the Anthropic door's asymmetry, and the reason the extractor takes a protocol:
the Messages API has no ``response_format``. A client that wants JSON out of it declares a tool and
forces ``tool_choice``, so the need arrives as ``tools`` and structured output must not be required
here — requiring it would exclude every Anthropic model on the fleet.

Nothing is required by inference from a *model name*: ``qwen3.5-2b`` naming a tool-capable
architecture proves nothing about how this server was launched, which is what the overlay exists to
record (#64).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .protocols import ANTHROPIC, OPENAI

# Capability flags a request can demand, and the wording of a refusal that names them.
_REASON_TOOL = "the request sends tool definitions"
_REASON_IMAGE = "the request sends image content"
_REASON_AUDIO = "the request sends or asks for audio"
_REASON_EMBED = "the endpoint is /v1/embeddings"
# #913: each decision door names itself, rather than sharing one flag with its sibling. A deployment can
# mount one shape and not the other (vLLM serves both; a shim may serve only OpenAI's Decisions), and the
# refusal has to name the door the caller actually asked for.
_REASON_SYSTEMONE = "the endpoint is /v1/systemone"
_REASON_DECISIONS = "the endpoint is /v1/decisions"
_REASON_REASONING = "the request asks for a thinking / reasoning channel"
_REASON_STRUCTURED = "the request requires JSON constrained by a schema"


@dataclass(frozen=True)
class Requirements:
    """The capability flags one request needs, with a reason per flag.

    ``reasons`` exists so the eventual refusal can say *what* the request needed instead of
    pointing at a capability the client never named; an empty ``required`` set means this request
    places no capability demand at all and every candidate stays eligible.
    """

    required: frozenset[str] = frozenset()
    reasons: dict[str, str] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not self.required

    def describe(self, flag: str) -> str:
        return self.reasons.get(flag, f"the request requires {flag}")

    def missing(self, caps: dict[str, bool]) -> list[str]:
        """The required flags a candidate's merged capability map denies it.

        Only an explicit ``False`` is a denial — an absent key is "unknown", and #64's policy ranks
        such a candidate last rather than excluding it. The order follows this request's own
        requirement order, so a refusal names the first thing the client asked for.
        """
        return [flag for flag in self.required if caps.get(flag) is False]


def _needs(flag: str, reason: str) -> Requirements:
    return Requirements(required=frozenset({flag}), reasons={flag: reason})


def _merge(*sets: Requirements) -> Requirements:
    """Union of requirements; the first reason for a flag wins (call order = specificity)."""
    required: frozenset[str] = frozenset()
    reasons: dict[str, str] = {}
    for req in sets:
        for flag in req.required:
            reasons.setdefault(flag, req.describe(flag))
        required |= req.required
    return Requirements(required=required, reasons=reasons)


# --------------------------------------------------------------------------- shared body reads

# Values that mean "I am not asking for this", on the flags whose toggles arrive as strings.
_OFF = ("none", "disabled", "off", "false")


def _tool_choice_requires(payload: dict) -> bool:
    choice = payload.get("tool_choice")
    if choice is None:
        return False
    if isinstance(choice, str):
        return choice.strip().lower() not in _OFF
    # An object naming a tool (OpenAI's {"type": "function", ...}, Anthropic's
    # {"type": "tool", ...}) forces a call, so the model must parse tool results.
    return isinstance(choice, dict) and bool(choice)


def _requires_tools(payload: dict) -> bool:
    """Tools declared on either wire, including OpenAI's legacy pre-``tools`` spelling."""
    for key in ("tools", "functions"):
        value = payload.get(key)
        if isinstance(value, list) and value:
            return True
    if _tool_choice_requires(payload):
        return True
    call = payload.get("function_call")  # legacy chat-completions partner of `functions`
    if isinstance(call, str):
        return call.strip().lower() not in _OFF
    return isinstance(call, dict) and bool(call)


def _requires_structured_output(payload: dict) -> bool:
    """A JSON-schema constraint on the response, on both OpenAI spellings.

    Chat-completions puts it in ``response_format``; the Responses API nests it in
    ``text.format``. ``{"type": "text"}`` and a plain ``"json"``-ish string that carries no schema
    are deliberately not enough — asking for JSON *flavour* is not asking for a schema the model
    must obey, and engines honor those two differently.
    """
    fmt = payload.get("response_format")
    if isinstance(fmt, dict) and str(fmt.get("type", "")).strip().lower() in ("json_schema", "json_object"):
        return True
    text = payload.get("text")
    if isinstance(text, dict):
        nested = text.get("format")
        if isinstance(nested, dict) and str(nested.get("type", "")).strip().lower() in (
            "json_schema", "json_object",
        ):
            return True
    return False


def _requires_reasoning(payload: dict) -> bool:
    """A thinking channel, on the spellings each family's OpenAI surface uses."""
    effort = payload.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip().lower() not in _OFF:
        return True
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, str) and reasoning.strip().lower() not in _OFF:
        return True
    if isinstance(reasoning, dict) and reasoning.get("enabled") is True:
        return True
    if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str) \
            and reasoning["effort"].strip().lower() not in _OFF:
        return True
    return _thinking_block_requires(payload.get("thinking"))


def _thinking_block_requires(thinking: object) -> bool:
    """Anthropic's ``thinking`` toggle (also what some OpenAI-compat engines borrow)."""
    if isinstance(thinking, dict):
        kind = str(thinking.get("type", "")).strip().lower()
        if kind and kind not in _OFF:
            return True
        budget = thinking.get("budget_tokens")
        return isinstance(budget, int) and not isinstance(budget, bool) and budget > 0
    return isinstance(thinking, bool) and thinking


def _asks_for_audio_output(payload: dict) -> bool:
    """Output-side audio: ``modalities`` / ``audio`` asking the model to speak."""
    modalities = payload.get("modalities")
    if isinstance(modalities, list) and any(str(m).strip().lower() == "audio" for m in modalities):
        return True
    return isinstance(payload.get("audio"), dict) and bool(payload.get("audio"))


# How deep a multimodal block can be nested before we stop looking: a message's content list, a
# tool_result's own content list, and nothing beyond that is worth a second thought.
_MAX_BLOCK_DEPTH = 2


def _scan_parts(items: object, image_types: tuple[str, ...], audio_types: tuple[str, ...],
                depth: int = _MAX_BLOCK_DEPTH) -> tuple[bool, bool]:
    """(needs image input, needs audio input) across a list of messages, blocks, or parts.

    One function serves every shape: OpenAI's ``messages``/``input`` item lists, an Anthropic
    ``system`` block list, and the nested ``content`` list of a tool_result (a screenshot returned
    by a tool is still image input the model must be able to read). A plain string content yields
    nothing — text is text.

    A part is matched by its ``type`` *or* by carrying its payload under a key of the same name,
    because engines accept the bare form too (LM Studio takes ``{"image_url": ...}`` with no
    ``type``), and a real multimodal part must never read as text. ``document`` counts as image
    input on the Anthropic door: a PDF block is multimodal an image-blind model cannot accept.
    """
    needs_image = needs_audio = False
    if not isinstance(items, list) or depth < 0:
        return needs_image, needs_audio
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type", ""))
        if kind in image_types or any(name in item for name in image_types):
            needs_image = True
        if kind in audio_types or any(name in item for name in audio_types):
            needs_audio = True
        nested_image, nested_audio = _scan_parts(item.get("content"), image_types, audio_types,
                                                 depth - 1)
        needs_image |= nested_image
        needs_audio |= nested_audio
    return needs_image, needs_audio


# --------------------------------------------------------------------------- path families

# Body-shaped requirement rules, keyed by the client path. These literals mirror
# ``proxy.router._ENDPOINTS`` (the dispatch source of truth); this module owns the *body shapes*,
# the endpoint table owns routing, and the tests here pin that the two agree on the path names.
_CHAT_PATHS = frozenset({"/v1/chat/completions"})
_RESPONSES_PATHS = frozenset({"/v1/responses", "/v1/responses/compact"})
_MESSAGES_PATHS = frozenset({"/v1/messages", "/v1/messages/count_tokens"})
_AUDIO_PATHS = frozenset({"/v1/audio/speech", "/v1/audio/transcriptions", "/v1/audio/translations"})
# Input-image routes: an image goes *in*, so the model must see images. `/v1/images/generations`
# sends none, so it demands nothing (our vocabulary has no image-*output* flag, and inventing one
# for a route no bundled engine serves would rank every model "unknown" for nothing).
_IMAGE_INPUT_PATHS = frozenset({"/v1/images/variations", "/v1/images/edits"})
# The two structured-decision doors (#913). Like the media routes, the door *is* the requirement: there is
# no body shape to read that says "this one needs a decision head", because the body is the decision. Each
# door requires its own flag so a deployment that mounts only one answers honestly about the other.
_SYSTEMONE_PATHS = frozenset({"/v1/systemone"})
_DECISIONS_PATHS = frozenset({"/v1/decisions"})

# OpenAI content-part type names, including the bare-key spellings engines accept.
_OPENAI_IMAGE_TYPES = ("image_url", "image", "image_path")
_OPENAI_AUDIO_TYPES = ("input_audio", "audio_url", "audio")
# Anthropic content-block types (docs/anthropic.md §2: the body rides through unparsed, so this
# scan is the only place the router looks at Messages content at all).
_ANTHROPIC_IMAGE_TYPES = ("image", "document")
_ANTHROPIC_AUDIO_TYPES = ("audio",)


def requirements_for(protocol: str, path: str, payload: dict | None) -> Requirements:
    """What this request needs from the model, read from its door and its body.

    A ``payload`` of None is normal and not a gap: multipart routes (audio transcription, image
    edits) carry their requirement in the path itself, and a body that failed thin validation never
    reaches this call.
    """
    if path == "/v1/embeddings":
        return _needs("embedding", _REASON_EMBED)

    # Endpoint-level requirements, independent of the body.
    endpoint_needs: list[Requirements] = []
    if path in _AUDIO_PATHS:
        endpoint_needs.append(_needs("audio", _REASON_AUDIO))
    if path in _IMAGE_INPUT_PATHS:
        endpoint_needs.append(_needs("vision", _REASON_IMAGE))
    if path in _SYSTEMONE_PATHS:
        endpoint_needs.append(_needs("systemone", _REASON_SYSTEMONE))
    if path in _DECISIONS_PATHS:
        endpoint_needs.append(_needs("decisions", _REASON_DECISIONS))

    if payload is None:
        return _merge(*endpoint_needs)

    if protocol == ANTHROPIC or path in _MESSAGES_PATHS:
        body = _anthropic_requirements(payload)
    elif protocol == OPENAI and path in _RESPONSES_PATHS:
        body = _responses_requirements(payload)
    elif protocol == OPENAI and path in _CHAT_PATHS:
        body = _chat_requirements(payload)
    else:
        # /v1/completions (a text prompt only — images and audio are not expressible in it),
        # moderations, and any protocol with no shape vocabulary here: nothing to gate on.
        body = Requirements()

    return _merge(*endpoint_needs, body)


def _chat_requirements(payload: dict) -> Requirements:
    parts: list[Requirements] = []
    if _requires_tools(payload):
        parts.append(_needs("tools", _REASON_TOOL))
    needs_image, needs_audio = _scan_parts(payload.get("messages"),
                                              _OPENAI_IMAGE_TYPES, _OPENAI_AUDIO_TYPES)
    if needs_image:
        parts.append(_needs("vision", _REASON_IMAGE))
    if needs_audio or _asks_for_audio_output(payload):
        parts.append(_needs("audio", _REASON_AUDIO))
    if _requires_reasoning(payload):
        parts.append(_needs("reasoning", _REASON_REASONING))
    if _requires_structured_output(payload):
        parts.append(_needs("structured_output", _REASON_STRUCTURED))
    return _merge(*parts)


def _responses_requirements(payload: dict) -> Requirements:
    """The Responses API (#159's other OpenAI shape): ``tools``, ``input``, ``text.format``.

    ``input`` is either a string or an item list whose types are prefixed ``input_``
    (``input_image``, ``input_audio``), which is why its names differ from chat's.
    """
    parts: list[Requirements] = []
    if _requires_tools(payload):
        parts.append(_needs("tools", _REASON_TOOL))
    needs_image, needs_audio = _scan_parts(payload.get("input"),
                                              (*_OPENAI_IMAGE_TYPES, "input_image"),
                                              (*_OPENAI_AUDIO_TYPES, "input_audio"))
    if needs_image:
        parts.append(_needs("vision", _REASON_IMAGE))
    if needs_audio or _asks_for_audio_output(payload):
        parts.append(_needs("audio", _REASON_AUDIO))
    if _requires_reasoning(payload):
        parts.append(_needs("reasoning", _REASON_REASONING))
    if _requires_structured_output(payload):
        parts.append(_needs("structured_output", _REASON_STRUCTURED))
    return _merge(*parts)


def _anthropic_requirements(payload: dict) -> Requirements:
    parts: list[Requirements] = []
    if _requires_tools(payload):
        parts.append(_needs("tools", _REASON_TOOL))
    # `system` may be a block list, and a tool_result block can carry an image inside it, so the
    # scan walks messages and system alike.
    needs_image, needs_audio = _scan_parts(payload.get("messages"),
                                              _ANTHROPIC_IMAGE_TYPES, _ANTHROPIC_AUDIO_TYPES)
    sys_needs_image, sys_needs_audio = _scan_parts(payload.get("system"),
                                                      _ANTHROPIC_IMAGE_TYPES, _ANTHROPIC_AUDIO_TYPES)
    if needs_image or sys_needs_image:
        parts.append(_needs("vision", _REASON_IMAGE))
    if needs_audio or sys_needs_audio:
        parts.append(_needs("audio", _REASON_AUDIO))
    if _thinking_block_requires(payload.get("thinking")):
        parts.append(_needs("reasoning", _REASON_REASONING))
    # Deliberately no structured_output here: the Messages API has no response_format (§ module
    # docstring). Its structured output is a forced tool call, already captured as `tools`.
    return _merge(*parts)
