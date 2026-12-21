"""#64 commit 2: what a request requires of the model, per wire.

`proxy/requirements.py` is the extraction half of capability-aware routing; it reads a body and
answers which capability flags the request *needs*, without ever looking at a server. These tests
pin the two things that make the answer trustworthy enough to gate routing on:

* the requirement shapes each door actually uses — including the Anthropic door's asymmetry, where
  structured output has no shape at all, so a `response_format` smuggled into a Messages body must
  not require a flag no Anthropic model on the fleet can report;
* the *negative* cases, because a false requirement excludes servers: `tool_choice: "none"`, a
  text-only string content, `reasoning_effort: "none"`, and a `{"type": "text"}` response format
  must all demand nothing;
* `missing()`, which is the exclusion rule itself — only an explicit ``False`` denies a capability,
  an absent key is unknown and ranks last (comment 5206), so an oMLX model is never excluded;
* the path families agreeing with `proxy.router._ENDPOINTS`, so dispatch and requirement extraction
  cannot drift apart on a new route.
"""
from __future__ import annotations

from buncha_ai.proxy.protocols import ANTHROPIC, OPENAI
from buncha_ai.proxy.requirements import Requirements, requirements_for


def flags(protocol: str, path: str, payload: dict | None) -> set[str]:
    return set(requirements_for(protocol, path, payload).required)


def describe_all(req: Requirements) -> None:
    assert all(req.describe(flag) for flag in req.required)


# --------------------------------------------------------------------------- OpenAI chat door

def test_a_plain_text_chat_request_requires_nothing():
    body = {"model": "srv/x", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 8}
    assert requirements_for(OPENAI, "/v1/chat/completions", body).is_empty()
    # A body that failed thin validation, or a route whose body we never parse, demands nothing
    # rather than guessing.
    assert requirements_for(OPENAI, "/v1/chat/completions", None).is_empty()
    assert requirements_for(OPENAI, "/v1/completions", {"model": "srv/x", "prompt": "hi"}).is_empty()


def test_tool_definitions_and_a_forced_choice_require_tools_but_none_does_not():
    chat = "/v1/chat/completions"
    assert flags(OPENAI, chat, {"tools": [{"type": "function"}]}) == {"tools"}
    assert flags(OPENAI, chat, {"tool_choice": {"type": "function", "function": {"name": "f"}}}) == {"tools"}
    assert flags(OPENAI, chat, {"tool_choice": "required"}) == {"tools"}
    assert flags(OPENAI, chat, {"functions": [{"name": "f"}]}) == {"tools"}, "the legacy spelling"
    assert flags(OPENAI, chat, {"function_call": {"name": "f"}}) == {"tools"}
    # Turning it off is not a requirement: excluding image models over `"tool_choice": "none"`
    # would be a bug, and every chat client sends one of these by default.
    for body in ({"tools": []}, {"tool_choice": "none"}, {"tool_choice": None},
                 {"function_call": "none"}, {"tools": "not-a-list"}):
        assert flags(OPENAI, chat, body) == set(), body


def test_image_and_audio_parts_are_detected_on_both_spellings():
    chat = "/v1/chat/completions"
    assert flags(OPENAI, chat, {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is in this picture?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
    ]}]}) == {"vision"}
    # The bare form LM Studio accepts (payload under its own key, no `type`).
    assert flags(OPENAI, chat, {"messages": [{"role": "user", "content": [
        {"image_url": {"url": "https://x/y.png"}}]}]}) == {"vision"}
    assert flags(OPENAI, chat, {"messages": [{"role": "user", "content": [
        {"type": "input_audio", "input_audio": {"data": "...", "format": "wav"}}]}]}) == {"audio"}
    # Asking for audio *out* is the same capability as far as the router's vocabulary goes.
    assert flags(OPENAI, chat, {"modalities": ["audio"], "audio": {"voice": "alloy"}}) == {"audio"}
    # A string content is text, whatever it says.
    assert flags(OPENAI, chat, {"messages": [{"role": "user", "content": "an image of a cat"}]}) == set()


def test_structured_output_and_reasoning_are_required_only_when_asked_for():
    chat = "/v1/chat/completions"
    assert flags(OPENAI, chat, {"response_format": {"type": "json_object"}}) == {"structured_output"}
    assert flags(OPENAI, chat, {"response_format": {"type": "json_schema",
                                                   "json_schema": {"name": "x"}}}) == {"structured_output"}
    assert flags(OPENAI, chat, {"reasoning_effort": "high"}) == {"reasoning"}
    assert flags(OPENAI, chat, {"reasoning": {"enabled": True}}) == {"reasoning"}
    assert flags(OPENAI, chat, {"thinking": {"type": "enabled", "budget_tokens": 100}}) == {"reasoning"}
    # `{"type": "text"}` and `"none"` ask for the ordinary path: JSON flavour is not a schema, and
    # an explicit "no thinking" must not exclude the fleet's non-reasoning models.
    assert flags(OPENAI, chat, {"response_format": {"type": "text"}}) == set()
    assert flags(OPENAI, chat, {"reasoning_effort": "none"}) == set()
    assert flags(OPENAI, chat, {"thinking": {"type": "disabled"}}) == set()


def test_requirements_compose_when_a_request_asks_for_several_things():
    req = requirements_for(OPENAI, "/v1/chat/completions", {
        "tools": [{"type": "function"}],
        "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "u"}}]}],
        "response_format": {"type": "json_schema"},
        "reasoning_effort": "medium",
    })
    assert req.required == {"tools", "vision", "structured_output", "reasoning"}
    describe_all(req)


# --------------------------------------------------------------------------- Responses door

def test_the_responses_api_shapes_are_read():
    body = {
        "model": "srv/x",
        "input": [{"role": "user", "content": [{"type": "input_image", "image_url": "u"}]}],
        "tools": [{"type": "function"}],
        "text": {"format": {"type": "json_schema", "schema": {}}},
        "reasoning": {"effort": "low"},
    }
    assert flags(OPENAI, "/v1/responses", body) == {"tools", "vision", "structured_output", "reasoning"}
    assert flags(OPENAI, "/v1/responses/compact", body) == {"tools", "vision", "structured_output", "reasoning"}
    # A string `input` is text, and a plain prompt asks for nothing.
    assert requirements_for(OPENAI, "/v1/responses", {"model": "srv/x", "input": "hi"}).is_empty()


# --------------------------------------------------------------------------- the Anthropic door

def test_the_messages_wire_uses_its_own_block_shapes():
    msgs = "/v1/messages"
    assert flags(ANTHROPIC, msgs, {"tools": [{"name": "get"}], "max_tokens": 8}) == {"tools"}
    assert flags(ANTHROPIC, msgs, {"tool_choice": {"type": "tool", "name": "get"}}) == {"tools"}
    assert flags(ANTHROPIC, msgs, {"messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}}]}]}) == {"vision"}
    assert flags(ANTHROPIC, msgs, {"messages": [{"role": "user", "content": [
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "..."}}]}]}) == {"vision"}, \
        "a PDF block is multimodal input"
    assert flags(ANTHROPIC, msgs, {"messages": [{"role": "user", "content": [
        {"type": "audio", "source": {"type": "base64", "media_type": "audio/wav", "data": "..."}}]}]}) == {"audio"}
    assert flags(ANTHROPIC, msgs, {"thinking": {"type": "enabled", "budget_tokens": 2048}}) == {"reasoning"}
    assert requirements_for(ANTHROPIC, msgs, {"messages": [{"role": "user", "content": "hi"}],
                                              "max_tokens": 8}).is_empty()


def test_a_image_block_in_the_system_or_a_tool_result_is_still_multimodal():
    assert flags(ANTHROPIC, "/v1/messages", {"system": [
        {"type": "image", "source": {"type": "file", "media_type": "image/png", "data": "..."}}]}) == {"vision"}
    assert flags(ANTHROPIC, "/v1/messages", {"messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "1", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}}]}]}]}) == {"vision"}, \
        "a screenshot returned by a tool is image input the model must be able to read"


def test_the_anthropic_door_has_no_structured_output_shape_at_all():
    """The Messages API has no `response_format`, so this door must never require that flag.

    Its structured output is a forced tool call, already reported as `tools`. Requiring
    structured_output here would exclude every Anthropic model on the fleet, because no engine
    endpoint reports it and nobody has declared it — the exact failure mode the overlay exists for.
    """
    smuggled = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8,
                "response_format": {"type": "json_schema"}, "reasoning_effort": "high"}
    req = requirements_for(ANTHROPIC, "/v1/messages", smuggled)
    assert req.required == set(), f"the OpenAI-only shapes must not leak onto this wire: {req.required}"
    # And the shape the door *does* use for JSON is captured as tools, not as structured_output.
    assert flags(ANTHROPIC, "/v1/messages", {"tools": [{"name": "out"}],
                                             "tool_choice": {"type": "tool", "name": "out"}}) == {"tools"}


def test_token_counting_uses_the_same_shapes_as_messages():
    # A count body carries the same tools and blocks, and the engine rejects what it cannot parse,
    # so counting on a server that cannot do it is a wrong route, not a cheap one.
    assert flags(ANTHROPIC, "/v1/messages/count_tokens",
                 {"messages": [{"role": "user", "content": "hi"}], "tools": [{"name": "a"}]}) == {"tools"}


# --------------------------------------------------------------------------- endpoints that ARE the requirement

def test_the_embeddings_and_media_routes_require_their_own_capability():
    assert flags(OPENAI, "/v1/embeddings", {"model": "srv/e", "input": "x"}) == {"embedding"}
    # A multipart body is never parsed; the route itself carries the requirement.
    assert flags(OPENAI, "/v1/embeddings", None) == {"embedding"}
    assert flags(OPENAI, "/v1/audio/transcriptions", None) == {"audio"}
    assert flags(OPENAI, "/v1/audio/speech", None) == {"audio"}
    assert flags(OPENAI, "/v1/images/edits", None) == {"vision"}
    assert flags(OPENAI, "/v1/images/variations", None) == {"vision"}
    # Generations sends no image *in*, and moderations names no model at all: nothing to require.
    assert requirements_for(OPENAI, "/v1/images/generations", {"prompt": "a cat"}).is_empty()
    assert requirements_for(OPENAI, "/v1/moderations", None).is_empty()


def test_each_decision_door_requires_its_own_capability_flag():
    """#913: the door *is* the requirement, and the two doors are not one requirement.

    A decision body says nothing that distinguishes a model with a decision head from one without — the
    body is the decision — so unlike chat, where the flags are read out of `tools` and content parts, the
    route carries the need. Splitting it per door is what lets a deployment that mounts only OpenAI's
    shape decline the other by name.
    """
    assert flags(OPENAI, "/v1/systemone", {"state": "s", "questions": {}}) == {"systemone"}
    assert flags(OPENAI, "/v1/decisions", {"state": "s", "questions": []}) == {"decisions"}
    # A multipart body is never parsed; like the media routes, the door answers without it.
    assert flags(OPENAI, "/v1/systemone", None) == {"systemone"}
    assert flags(OPENAI, "/v1/decisions", None) == {"decisions"}
    # And an unknown flag is still not a denial: a fleet that has never been asked is dispatched on.
    req = requirements_for(OPENAI, "/v1/systemone", None)
    assert req.missing({}) == [] and req.missing({"decisions": False}) == []
    assert req.describe("systemone") == "the endpoint is /v1/systemone"


def test_an_unknown_protocol_requires_nothing():
    """A wire this module has no vocabulary for must not exclude servers on guesses."""
    assert requirements_for("grpc", "/v1/chat/completions", {"tools": [{"type": "function"}]}).is_empty()


# --------------------------------------------------------------------------- the exclusion rule

def test_only_an_explicit_false_denies_a_capability():
    req = requirements_for(OPENAI, "/v1/chat/completions", {"tools": [{"type": "function"}]})
    assert req.missing({"tools": False}) == ["tools"], "a declared false excludes"
    assert req.missing({"tools": True}) == []
    assert req.missing({}) == [], "unknown ranks last, it does not exclude (the oMLX fleet)"
    assert req.missing({"vision": False}) == [], "a capability this request did not ask for is ignored"
    # Several denials are reported in the request's own order, so the refusal names what the client
    # asked for first.
    multi = requirements_for(OPENAI, "/v1/chat/completions", {
        "tools": [{"type": "function"}],
        "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "u"}}]}],
    })
    assert set(multi.missing({"tools": False, "vision": False})) == {"tools", "vision"}
    assert multi.describe("tools") and multi.describe("vision")
    assert Requirements().missing({"tools": False}) == []


def test_the_block_vocabularies_are_name_tuples_not_strings():
    """A one-element tuple written as ``("audio")`` *is* the string ``"audio"``, and ``in`` on a
    string is a substring test — an empty ``type`` (every plain text part) would then match, and a
    text-only chat request would demand audio and exclude the fleet's image models.
    """
    from buncha_ai.proxy import requirements as r

    for names in (r._OPENAI_IMAGE_TYPES, r._OPENAI_AUDIO_TYPES,
                  r._ANTHROPIC_IMAGE_TYPES, r._ANTHROPIC_AUDIO_TYPES):
        assert isinstance(names, tuple), names
        assert names and all(isinstance(n, str) and n for n in names), names
        assert "" not in names


# --------------------------------------------------------------------------- stays in step with dispatch

def test_the_path_families_agree_with_the_endpoint_table():
    """Requirements must be keyed by the paths `proxy.router` actually dispatches (#192 Seam B).

    If a route is added or renamed in the endpoint table and this module's families drift, this
    test fails: a request would then be gated on rules nobody applied, or applied to nothing.
    """
    from buncha_ai.proxy.requirements import (
        _AUDIO_PATHS,
        _CHAT_PATHS,
        _DECISIONS_PATHS,
        _IMAGE_INPUT_PATHS,
        _MESSAGES_PATHS,
        _RESPONSES_PATHS,
        _SYSTEMONE_PATHS,
    )
    from buncha_ai.proxy.router import _ENDPOINTS

    mounted = set(_ENDPOINTS)
    for family in (_CHAT_PATHS, _RESPONSES_PATHS, _MESSAGES_PATHS, _AUDIO_PATHS, _IMAGE_INPUT_PATHS,
                   _SYSTEMONE_PATHS, _DECISIONS_PATHS):
        assert family <= mounted, f"{sorted(family - mounted)} is not a mounted route"
    anthropic_routes = {p for p, ep in _ENDPOINTS.items() if ep.protocol == ANTHROPIC}
    assert anthropic_routes == _MESSAGES_PATHS
    assert {"/v1/embeddings", "/v1/completions", "/v1/moderations"} <= mounted
