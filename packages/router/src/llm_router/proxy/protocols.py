"""Wire-protocol dimension (#192) — which client-facing API dialect an engine actually speaks.

Routing is same-protocol pass-through (#163, #192): a client's request may only reach servers
that speak that client's protocol. This module owns the vocabulary (the names stored in
``Server.protocols_json`` and validated on the admin surface), the interpretation of the stored
JSON, and the *inference-free* probe battery that decides whether an endpoint mounts the
Anthropic Messages API same-origin with its OpenAI surface. Seam B (proxy/wire.py) consumes
these names when it filters candidates and translates request handling per protocol.

Why probes and not engine-family assumptions: LM Studio, llama.cpp, Ollama, vLLM and hosted
OpenAI-compatible gateways all gained Anthropic compatibility on the *same origin* as their
OpenAI endpoints, at different versions and behind different deployment flags. A fingerprinted
family name therefore cannot say whether *this* deployment answers ``/v1/messages`` — the
battery asks the origin itself. Every probe reads an answer that costs no inference and loads
no model: a method or validation reply that a routed path gives before it ever resolves a
model. The claim rule mirrors the #139 nested-router gate — one conclusive signal or a
corroborating pair — and an engine whose answers stay undecidable (an auth-gated Messages
route, a single quirky signal) is pinned by the admin override (PATCH ``protocols``), which
survives ordinary discovery cycles exactly like the cached engine verdict does.
"""
from __future__ import annotations

import json

import httpx

from .engines import ProbeCache

# Protocol names the wire layer understands. ``Server.protocols_json``, the admin override
# and the eligibility filter all speak these plain strings (Seam B keys its adapters by them).
OPENAI = "openai"
ANTHROPIC = "anthropic"

KNOWN_PROTOCOLS: tuple[str, ...] = (OPENAI, ANTHROPIC)

# What "not yet protocol-probed" means on the wire: today's behavior — the OpenAI-compatible
# /v1 surface only. A server whose protocols_json is empty behaves exactly as it did pre-#192.
DEFAULT_PROTOCOLS: frozenset[str] = frozenset({OPENAI})


def parse_protocols(raw: str | None) -> frozenset[str]:
    """Interpret ``Server.protocols_json`` as the effective protocol set.

    A missing, empty or corrupt value means "never probed": ``{openai}`` — the pre-#192
    behavior, so existing rows need no data migration. A probed or overridden value is taken
    literally, which makes an anthropic-only server expressible for a future engine that
    speaks nothing else.
    """
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return DEFAULT_PROTOCOLS
    if not isinstance(data, list):
        return DEFAULT_PROTOCOLS
    names = {str(x).strip().lower() for x in data if isinstance(x, str) and str(x).strip()}
    return frozenset(names) or DEFAULT_PROTOCOLS


async def detect_protocols(client: httpx.AsyncClient) -> tuple[frozenset[str], list[str]]:
    """Probe one endpoint for the wire protocols it answers; return ``(protocols, signals)``.

    The OpenAI floor is safe by construction: discovery runs this only on a cycle whose
    ``GET /v1/models`` answered. The Anthropic claim comes from ``_anthropic_signals``; the
    signal names are returned too so discovery can log *why* a server was or was not claimed
    — the operator (or an agent reading the log) sees the same evidence the admin override
    decision should be based on.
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
