"""Wire-protocol dimension (#192) — which client-facing API dialect an engine actually speaks.

Routing is same-protocol pass-through (#163, #192): a client's request may only reach servers
that speak that client's protocol. This module owns the vocabulary (the names stored in
``Server.protocols_json``), the interpretation of the stored JSON, and the *inference-free* probe
battery that decides whether an endpoint mounts the Anthropic Messages API same-origin with its
OpenAI surface. Seam B (proxy/wire.py) consumes these names when it filters candidates and
translates request handling per protocol.

Why probes and not engine-family assumptions: LM Studio, llama.cpp, Ollama, vLLM and hosted
OpenAI-compatible gateways all gained Anthropic compatibility on the *same origin* as their
OpenAI endpoints, at different versions and behind different deployment flags. A fingerprinted
family name therefore cannot say whether *this* deployment answers ``/v1/messages`` — the
battery asks the origin itself. Every probe reads an answer that costs no inference and loads
no model: a method or validation reply that a routed path gives before it ever resolves a
model. The claim rule mirrors the #139 nested-router gate — one conclusive signal or a
corroborating pair.

This module is the *only* writer of ``Server.protocols_json``: discovery's fingerprint cycle, and
nothing else (#239). There used to be an admin override — a ``protocols`` field on the server edit
surface — and it was removed rather than fixed, because the conflict it created *was* the bug: a
forced refresh re-fingerprints, and a re-probe that quietly replaces a hand-set dialect is somebody
changing an engine they do not own without saying so. An origin whose answers stay undecidable
(an auth-gated Messages route, a single quirky signal) is re-probed until it decides itself —
``POST /servers/{id}/refresh`` — and until a probe has run it reports *unknown* rather than an
assumed dialect, which is what :func:`stored_protocols` is for.
"""
from __future__ import annotations

import json

import httpx

from .body_limit import read_bounded
from .engines import ProbeCache

# Protocol names the wire layer understands. ``Server.protocols_json`` and the eligibility filter
# speak these plain strings (Seam B keys its adapters by them). Names only ever arrive from a probe.
OPENAI = "openai"
ANTHROPIC = "anthropic"

KNOWN_PROTOCOLS: tuple[str, ...] = (OPENAI, ANTHROPIC)

# What "not yet protocol-probed" means *on the wire*: the OpenAI-compatible /v1 surface only, which
# is exactly how such a server behaved before #192 and how it behaves today. This is a routing
# fallback, not a claim about the engine — see :func:`stored_protocols` for what the server reports.
DEFAULT_PROTOCOLS: frozenset[str] = frozenset({OPENAI})


def _stored_names(raw: str | None) -> set[str]:
    """The names a probe actually recorded: a missing, empty, corrupt or non-list value is `set()`."""
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return set()
    if not isinstance(data, list):
        return set()
    return {str(x).strip().lower() for x in data if isinstance(x, str) and str(x).strip()}


def stored_protocols(raw: str | None) -> frozenset[str]:
    """What is *known* about a server's wires, with no fallback: an empty set means never probed.

    #239's honest-reporting half. A read surface must not present ``{openai}`` for a server nobody
    has asked: that reads as "we know it cannot speak Anthropic" when the truth is "we have not
    looked". Routing still needs a working answer for such a server, and that is
    :func:`parse_protocols`'s job; a card, a REST response or a report uses this function so the
    unknown stays visible.
    """
    return frozenset(_stored_names(raw))


def parse_protocols(raw: str | None) -> frozenset[str]:
    """The protocol set **routing** honours for ``Server.protocols_json``.

    A missing, empty or corrupt value means "never probed" and routes as ``{openai}`` — the pre-#192
    behaviour, so existing rows need no data migration and a server whose battery has not run yet
    keeps serving the dialect discovery proved it has (a fingerprint cycle only runs after
    ``GET /v1/models`` answered). A probed value is taken literally, which makes an anthropic-only
    server expressible for a future engine that speaks nothing else.

    Do not use this to *report* a server: the fallback is a routing decision, and reading it back as
    knowledge is the lie #239 removes. Use :func:`stored_protocols`.
    """
    return frozenset(_stored_names(raw)) or DEFAULT_PROTOCOLS


async def detect_protocols(client: httpx.AsyncClient) -> tuple[frozenset[str], list[str]]:
    """Probe one endpoint for the wire protocols it answers; return ``(protocols, signals)``.

    The OpenAI floor is safe by construction: discovery runs this only on a cycle whose
    ``GET /v1/models`` answered. The Anthropic claim comes from ``_anthropic_signals``; the
    signal names are returned too so discovery can log *why* a server was or was not claimed —
    the ``discovery_protocols`` log event is where an operator (or an agent) reads the evidence a
    verdict rests on, and re-probing is the only way to change that verdict (#239).
    """
    probe = ProbeCache(client)
    signals = await _anthropic_signals(probe)
    conclusive = "anthropic_error_envelope" in signals
    corroborated = "messages_options_405" in signals and "messages_validation_error" in signals
    protocols = {OPENAI}
    if conclusive or corroborated:
        protocols.add(ANTHROPIC)
    return frozenset(protocols), signals


async def _anthropic_signals(probe: ProbeCache) -> list[str]:
    """Collect the observed Anthropic-side signals, claim rule left to ``detect_protocols``.

    - ``messages_options_405`` — ``OPTIONS /v1/messages`` answers 405: the path *is* routed,
      for a method other than OPTIONS. Frameworks distinguish "path exists, wrong method"
      (405) from "nothing listens here" (404) with no engine work at all; a CORS preflight
      handler answering 200/204 simply leaves the signal unobserved.
    - ``messages_validation_error`` — ``POST /v1/messages`` with an empty JSON body answers
      400/422: a routed Messages route rejects the incomplete request *before resolving a
      model*, so the probe never generates, loads or unloads anything; an absent route
      answers 404 like any unknown path.
    - ``anthropic_error_envelope`` (conclusive) — that error body is Anthropic's own error
      envelope, ``{"type": "error", "error": {...}}``: the engine is not merely routing the
      path, it answers in the protocol's own dialect. OpenAI-style errors carry no top-level
      ``type``, FastAPI validation errors answer ``{"detail": [...]}`` — neither matches.
    """
    signals: list[str] = []

    if await probe.options("/v1/messages") == 405:
        signals.append("messages_options_405")

    status, body = await probe.post_json_status("/v1/messages", {})
    if status in (400, 422):
        signals.append("messages_validation_error")
        if isinstance(body, dict) and body.get("type") == "error" and isinstance(body.get("error"), dict):
            signals.append("anthropic_error_envelope")

    return signals


# --------------------------------------------------------------------------- per-door capabilities (#64)
# The one capability-shaped route the OpenAI door's battery can decide. A model's ability to serve
# `/v1/embeddings` is per-model, while the origin answers for the whole origin — so this probe may
# only ever record the *negative* fact: a route the origin does not mount rules embeddings out for
# every model on it, while a route that answers says nothing about a particular model.
EMBEDDINGS_ROUTE = "/v1/embeddings"

# A path no engine mounts and the router never routes, asked beside the embeddings route as the
# origin's own definition of "nothing listens here". Engines disagree about that answer far too much
# to assume it — Strata 404s unknown paths, LM Studio answers HTTP **200** with
# `{"error": "Unexpected endpoint or method."}`, oMLX 405s every `OPTIONS`. A lone 404 on the
# embeddings route is therefore only conclusive when the origin's answer for a path it cannot know
# about is 404 too.
PROBE_CONTROL_PATH = "/v1/lm-router-probe-unrouted"

# Facts of a wire that no probe needs to ask about: the Messages API has no embeddings endpoint, so
# a model cannot embed on the Anthropic door however its engine reports the capability. Writing it
# per door is what keeps a per-door listing honest on a server whose floor claims `embedding: true`
# for models that are reachable on both doors (#64 comment 5206's oMLX/LM Studio observation).
DOOR_RULES: dict[str, dict[str, bool]] = {ANTHROPIC: {"embedding": False}}


async def probe_door_capabilities(
    client: httpx.AsyncClient, doors: frozenset[str]
) -> tuple[dict[str, dict[str, bool]], list[str]]:
    """What each door of an origin is known *not* to carry (#64 step 1's probe hook).

    Returns ``(observations, signals)`` covering **every** door in ``doors`` — an empty map means
    "this door was probed and nothing was decided", which is how an earlier cycle's verdict for a
    door that has since gone quiet gets withdrawn rather than left behind.

    Inference-free in the same way as the protocol battery: two ``POST`` requests with an empty body
    — no model field, so nothing can resolve a model, load one, or generate. ``embedding`` is
    recorded ``false`` on the OpenAI door only when the origin's two answers agree it routes nothing
    at `/v1/embeddings`:

    - ``404`` at the embeddings route **and** ``404`` at the control path, neither body naming a
      model (**conclusive**) — that pair is the origin's own answer for an unrouted path (Strata
      replies ``{"error": {"message": "not found"}}`` to both, LM Studio's catch-all 200s both).
    - ``400``/``422`` at the embeddings route — mounted and validating before any model resolves
      (LM Studio: ``"'input' field is required"``; a second box: "No models loaded"). Reachability is
      proven, nothing about a model is, so no fact is recorded.
    - Everything else is undecidable, and undecidable stores nothing: a ``404`` the control path does
      not agree with (a gateway whose unknown-path default is a catch-all), a ``404`` that blames a
      model (an OpenAI-compatible shim validating `model` first — Ollama's `/v1` shim serves
      embeddings and 404s "model not found"), a ``401`` (oMLX without its engine key), a catch-all
      ``200`` (LM Studio answers HTTP 200 with an error body), or a transport failure. #64's
      asymmetry is that only a proven ``false`` may exclude a candidate, so a wrong ``false`` here —
      which would silently take a working embeddings host out of routing — is never worth guessing
      at.
    """
    signals: list[str] = []
    observations: dict[str, dict[str, bool]] = {}
    for door in sorted(doors):
        flags: dict[str, bool] = dict(DOOR_RULES.get(door, {}))
        if door == OPENAI:
            status, text = await _empty_post(client, EMBEDDINGS_ROUTE)
            control_status, control_text = await _empty_post(client, PROBE_CONTROL_PATH)
            if status is None or control_status is None:
                signals.append("embeddings_probe_offline")
            elif _names_model(status, text) or _names_model(control_status, control_text):
                signals.append("embeddings_probe_names_a_model")
            elif status == 404 and control_status == 404:
                flags["embedding"] = False
                signals.append("embeddings_route_absent")
            elif status == 404:
                signals.append("embeddings_404_not_agreed_by_control")
            elif status in (400, 422):
                signals.append("embeddings_route_mounted")
            else:
                signals.append(f"embeddings_route_undecidable_{status}")
        observations[door] = flags
    return observations, signals


async def _empty_post(client: httpx.AsyncClient, path: str) -> tuple[int | None, str]:
    """POST an empty JSON body and report ``(status, raw text)``; status None when the transport
    failed, or when the answer is over #266's cap (#949) — a route gate that replies 400 MB has not
    answered the question. Raw text rather than parsed JSON: a reply that blames a model need not be
    JSON, and the negative this probe records must not rest on a body the probe happened to parse.
    """
    try:
        resp = await read_bounded(client, "POST", path, json={})
    except Exception:  # transport offline / engine unreachable / tunnel closed / answer too large
        return None, ""
    return resp.status_code, resp.text


def _names_model(status: int, text: str) -> bool:
    """True when a ``404`` reply blames a *model* rather than a path.

    A 404 naming a model comes from a route that exists and validated first — an OpenAI-compatible
    gateway answering "model not found" to an empty body (Ollama's `/v1` shim) mounts embeddings and
    would be wrongly excluded. Only a 404 is examined: engines whose catch-all mentions a model
    (LM Studio's "No models loaded" behind a validation 400) are saying something else entirely.
    """
    return status == 404 and "model" in text.lower()
