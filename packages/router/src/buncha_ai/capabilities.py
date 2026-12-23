"""Capability metadata: the engine-reported floor and the operator/probe overlay (#64, #85).

Two columns say what a model on a server can do, and they are deliberately separate:

- ``ServerModel.capabilities_json`` — the **floor** (#85): the map the matching engine adapter's
  ``enrich()`` learned from that engine's own native endpoint, with the OpenAI ``/v1/models`` entry
  as the fallback. Discovery rewrites it every time it learns something.
- ``ServerModel.capability_overlay_json`` — the **overlay** (#64): facts no engine endpoint can
  report. Two scopes inside one object::

      {"declared":  {"tools": true, "structured_output": false},   # the operator's word
       "protocols": {"anthropic": {"tools": true}}}                # one door's own observation

  ``declared`` is what an operator asserts — authoritative, and the reason the column exists: on
  vLLM-style boxes tool-calling is a *launch flag*, and on engines that publish nothing (oMLX
  reports no capabilities at all, even for its embedding models) there is no endpoint to ask.
  ``protocols`` is keyed by wire protocol (#192) and carries what the probe cycle learns about a
  single door — an engine that answers Anthropic may not do tools the same way there as on its
  OpenAI surface. That hook runs inside #192's fingerprint battery (`protocols.probe_door_capabilities`)
  and records only what a door can be *shown not* to carry. An operator may write the same scope by
  hand, and inside one door the probe rewrites only the keys it owns (``PROBE_OWNED_KEYS``).

Precedence when answering "can this model do *flag* on *door*": **declared > protocols[door] >
floor > absent**. The operator's word beats an observation; an observation beats the engine's
general answer; an absent key means *unknown*, never *unsupported* — that distinction is the whole
point of the column, and the eligibility policy built on it (#64) excludes a candidate only on an
explicit ``false`` and merely ranks an unknown one last.

Discovery writes only the probe-owned keys of the ``protocols`` scope, and only on a fingerprint
cycle — an ordinary health cycle leaves the overlay alone, so an operator's tag survives it exactly
like the model params (#150) and the cost columns (#162) do. What does *not* survive is a door the
re-probe can no longer answer for: see ``merge_probe_observations``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .models import ServerModel
from .proxy.engines import CAP_KEYS
from .proxy.protocols import KNOWN_PROTOCOLS
from .storage_range import SQLITE_INT_MAX

# The overlay's two scopes. Both are optional; a stored object may carry either, both, or neither.
DECLARED_SCOPE = "declared"
PROTOCOLS_SCOPE = "protocols"

# An overlay is config, not payload: a submitted blob is refused past this size rather than
# silently truncating (the params blob's precedent, `genparams.MAX_PARAMS_JSON_CHARS`).
MAX_OVERLAY_JSON_CHARS = 4096


class CapabilitiesError(ValueError):
    """A submitted capability blob cannot be stored; the message is user-facing."""


def validate_declared_context_length(value: object) -> int | None:
    """Validate an operator-declared context length (#1071): positive int, or None to clear."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > SQLITE_INT_MAX:
        raise CapabilitiesError(
            "declared_context_length must be a positive integer within the storable range "
            f"1…{SQLITE_INT_MAX}, or null to clear the declaration"
        )
    return value


@dataclass(frozen=True)
class Overlay:
    """The parsed overlay: what the operator declared, and what each door was observed to do."""

    declared: dict[str, bool]
    protocols: dict[str, dict[str, bool]]

    def is_empty(self) -> bool:
        return not self.declared and not self.protocols


@dataclass(frozen=True)
class CapabilityField:
    """One capability flag of the vocabulary, with the wording an operator declares it from (#64).

    The hints say *who actually knows* the fact: most of these are deployment properties the engine
    cannot report on an endpoint the router reads, which is exactly why the overlay exists. The
    labels are what a UI renders beside a checkbox.
    """

    key: str
    label: str
    hint: str


# Ordered as the vocabulary reads best, and keyed so `GET /fields` and a later form share one list.
CAPABILITY_FIELDS: dict[str, CapabilityField] = {f.key: f for f in (
    CapabilityField(
        "tools", "Tool calling",
        "Declare it when the engine was started with tool parsing enabled. On vLLM that is a launch "
        "flag (--enable-auto-tool-choice plus --tool-call-parser) no endpoint reports; LM Studio and "
        "Ollama report it themselves.",
    ),
    CapabilityField(
        "vision", "Image input",
        "Declare it when the model accepts image content. Derived from the model type by LM Studio "
        "and from input_modalities by Strata; oMLX publishes nothing, so its models stay unknown.",
    ),
    CapabilityField(
        "audio", "Audio",
        "Declare it when the engine accepts audio content. No bundled adapter reports it today, so "
        "an absent key here means nobody has said either way.",
    ),
    CapabilityField(
        "embedding", "Embeddings",
        "Declare it for models served by /v1/embeddings. oMLX hosts embedding models and reports "
        "nothing about them, so a declared true is what makes them findable. Discovery owns the "
        "`embedding` key inside a door's observation map and rewrites or withdraws it every "
        "fingerprint cycle — false where a door demonstrably cannot embed (an origin whose "
        "/v1/embeddings answers 404, and the Anthropic door always, since the Messages API has no "
        "embeddings endpoint) — so a durable claim belongs in `declared`, which outranks it.",
    ),
    CapabilityField(
        "reasoning", "Reasoning / thinking",
        "Declare it when the model emits a thinking channel a client can consume (the Anthropic door "
        "surfaces it as content blocks of type thinking).",
    ),
    CapabilityField(
        "structured_output", "Structured output",
        "Declare it when a response_format / json_schema request is honored. No engine endpoint the "
        "router reads reports it today, so this flag is almost always the operator's word.",
    ),
    CapabilityField(
        "systemone", "Structured decisions (System One)",
        "Declare it when this checkpoint answers POST /v1/systemone: a non-generative read that prefills "
        "one state and returns a probability per option, a confidence and label masses. It needs a "
        "decision checkpoint (JEV-style), and the engine must expose the logprobs the answer is built "
        "from. No engine endpoint the router reads reports a decision head today, so this flag is the "
        "operator's word; an undeclared model is unknown, not refused.",
    ),
    CapabilityField(
        "decisions", "Structured decisions (OpenAI Decisions)",
        "Declare it when this checkpoint answers POST /v1/decisions. It is a separate flag from "
        "`systemone` because a deployment can mount one door and not the other, and a refusal should "
        "name the door the caller asked for rather than the capability they might have meant.",
    ),
)}


def parse_flags(raw: object) -> dict[str, bool]:
    """Read a capability map tolerantly: a stored blob that is missing, corrupt, or not an object
    answers `{}` (i.e. "nothing known"), and a value that is not a bool is dropped rather than
    coerced — a truthy string must not read as a reported ``True``."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except (ValueError, TypeError):
            return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): value for key, value in raw.items() if isinstance(value, bool)}


def parse_overlay(raw: str | None) -> Overlay:
    """Interpret ``ServerModel.capability_overlay_json``. Missing/corrupt/not-an-object means an
    empty overlay, so a row written before #64 behaves exactly as it did before it."""
    try:
        blob = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return Overlay(declared={}, protocols={})
    if not isinstance(blob, dict):
        return Overlay(declared={}, protocols={})
    declared = parse_flags(blob.get(DECLARED_SCOPE))
    protocols_raw = blob.get(PROTOCOLS_SCOPE)
    protocols: dict[str, dict[str, bool]] = {}
    if isinstance(protocols_raw, dict):
        for name, flags in protocols_raw.items():
            door = str(name).strip().lower()
            parsed = parse_flags(flags)
            if door in KNOWN_PROTOCOLS and parsed:
                protocols[door] = parsed
    return Overlay(declared=declared, protocols=protocols)


def overlay_json(declared: dict[str, bool], protocols: dict[str, dict[str, bool]]) -> str:
    """Serialize an overlay with stable key order, so an unchanged overlay does not churn its row.

    Empty scopes are omitted rather than stored as ``{}``: a row that declares nothing reads as
    ``{}`` and inherits the engine's floor.
    """
    blob: dict[str, Any] = {}
    if declared:
        blob[DECLARED_SCOPE] = {flag: declared[flag] for flag in CAP_KEYS if flag in declared}
    if protocols:
        blob[PROTOCOLS_SCOPE] = {
            door: {flag: flags[flag] for flag in CAP_KEYS if flag in flags}
            for door, flags in sorted(protocols.items())
        }
    return json.dumps(blob)


def overlay_scopes(raw: str | None) -> dict[str, Any]:
    """The overlay's two scopes as plain mappings, so one stored blob can be diffed against another.

    `parse_overlay` answers with the structure routing reads; a history sentence (#273 D) needs two
    comparable mappings, and the shape of a stored blob is this module's business rather than the
    caller's. A corrupt blob therefore reads as an empty overlay here exactly as routing sees it, and
    a door whose map is empty is absent — the same thing `overlay_json` stores.
    """
    overlay = parse_overlay(raw)
    return {
        DECLARED_SCOPE: dict(overlay.declared),
        PROTOCOLS_SCOPE: {door: dict(flags) for door, flags in overlay.protocols.items()},
    }


# Inside one door's observation map, the keys a discovery probe owns. Everything else in that scope
# is the operator's word — `PATCH /admin/api/v1/model-capabilities/{row}` writes the same map — so a
# probe cycle must not erase it. #239's decision is about the *server's* dialect list, which nobody
# may write; this scope is per-model and stays the operator's to declare.
PROBE_OWNED_KEYS: frozenset[str] = frozenset({"embedding"})


def merge_probe_observations(raw: str | None, doors: dict[str, dict[str, bool]]) -> str:
    """Rewrite the probe-owned part of the ``protocols`` scope from one fingerprint cycle.

    ``declared`` is left exactly as stored, and inside every door's map the operator's keys are left
    as stored: a probe may only write the keys it owns (``PROBE_OWNED_KEYS``). For a door the cycle
    did not probe, its own key is *dropped* rather than kept — a verdict from an earlier deployment
    must not survive the cycle that could no longer check it, and a stale ``false`` would go on
    excluding a door the server regained. That withdrawal is what a forced refresh does to a door it
    can no longer answer for (#239's wording fix: the button promises model re-detection, and this
    is the part of it nobody sees on the card).

    A probe's own key may overwrite an operator's claim about the same door, because an origin that
    does not mount the route is evidence rather than opinion. An operator who wants the last word
    uses ``declared``, which outranks every door observation.
    """
    overlay = parse_overlay(raw)
    protocols: dict[str, dict[str, bool]] = {}
    for door in sorted(set(overlay.protocols) | set(doors)):
        flags = {key: value for key, value in overlay.protocols.get(door, {}).items()
                 if key not in PROBE_OWNED_KEYS}
        flags.update({key: value for key, value in doors.get(door, {}).items()
                      if key in PROBE_OWNED_KEYS})
        if flags:
            protocols[door] = flags
    return overlay_json(overlay.declared, protocols)


def stored_capabilities(row: ServerModel, protocol: str | None = None) -> dict[str, bool]:
    """The capability map to act on for ``row`` on ``protocol`` — precedence declared > door > floor.

    ``protocol=None`` is the door-independent view: the floor plus the operator's word, with no
    door-specific observation applied, because such an observation says something about *one* wire.
    Keys stay in ``CAP_KEYS`` order so the merged map renders and compares stably.
    """
    merged = parse_flags(row.capabilities_json)
    overlay = parse_overlay(row.capability_overlay_json)
    if protocol is not None:
        for flag, value in overlay.protocols.get(protocol.strip().lower(), {}).items():
            merged[flag] = value
    merged.update(overlay.declared)
    return {flag: merged[flag] for flag in CAP_KEYS if flag in merged}


def merge_views(views: list[dict[str, bool]]) -> dict[str, bool]:
    """What every host of one advertised id agrees it can do (#64 step 4, intersection since #800).

    An id that several servers host is served by whichever of them can answer, and a virtual model
    dispatches across its pool, so what the entry may *claim* is a fact about all of those machines and
    not about the best of them. A capability is ``true`` only when every host that answered claims it,
    ``false`` when any host denies it, and absent when at least one host has not answered — the three
    answers the router's own vocabulary keeps apart, and the last of them is not a silent ``false``
    (#66). #64 shipped this as a union, on the reasoning that the listing should describe what routing
    would do; #800 reversed that on the maintainer's principle that a shared id must not advertise a
    feature some of its machines lack — *"if a member does not offer a feature, it shouldn't be
    advertised"* — and the same sentence the pool's context window already follows, the ``min`` in
    `advertised.advertised_view` (comment 5018).

    The change is to the **advertisement**, and it is deliberately stricter than the hot path: routing
    still reads each candidate row on its own (`eligibility.capability_gap`, an explicit ``false`` only),
    so a caller that sends an image to a pool whose listing does not promise vision is still routed to
    the member that can take it. What the entry no longer does is promise that outcome, because a client
    cannot see which member will answer and the pool said nothing about the rest of them.
    """
    out: dict[str, bool] = {}
    for flag in CAP_KEYS:
        values = [view[flag] for view in views if flag in view]
        if not values:
            continue
        if not all(values):
            out[flag] = False
        elif len(values) == len(views):
            # Every host claimed it. A host that answered nothing has not claimed it either, and an
            # unasked question is not an assurance: the key stays absent.
            out[flag] = True
    return out


def validate_flags(blob: object, *, field: str) -> dict[str, bool]:
    """Validate a submitted ``{flag: bool}`` map: every key must be a known capability and every
    value a real bool. Unknown names are refused rather than dropped — a typo'd flag would store a
    fact nobody can read back, and `structured_ouput` would silently mean "nothing known"."""
    if not isinstance(blob, dict):
        raise CapabilitiesError(f"{field} must be an object of capability: true/false")
    out: dict[str, bool] = {}
    for key, value in blob.items():
        flag = str(key).strip().lower()
        if flag not in CAP_KEYS:
            raise CapabilitiesError(
                f"{field}: unknown capability {key!r}. Known flags: {', '.join(CAP_KEYS)}"
            )
        if not isinstance(value, bool):
            raise CapabilitiesError(f"{field}: {key} must be true or false, not {type(value).__name__}")
        out[flag] = value
    return out


def validate_protocol_map(blob: object, *, field: str) -> dict[str, dict[str, bool]]:
    """Validate a submitted ``{protocol: {flag: bool}}`` map: doors must be protocols the router
    knows (#192) and each door's flags go through the same capability check."""
    if not isinstance(blob, dict):
        raise CapabilitiesError(f"{field} must be an object of protocol: capability map")
    out: dict[str, dict[str, bool]] = {}
    for key, value in blob.items():
        door = str(key).strip().lower()
        if door not in KNOWN_PROTOCOLS:
            raise CapabilitiesError(
                f"{field}: unknown protocol {key!r}. Known protocols: {', '.join(KNOWN_PROTOCOLS)}"
            )
        out[door] = validate_flags(value, field=f"{field}[{door}]")
    return out


def overlay_size_ok(blob: str) -> None:
    if len(blob) > MAX_OVERLAY_JSON_CHARS:
        raise CapabilitiesError(
            f"capability overlay is too large ({len(blob)} chars, max {MAX_OVERLAY_JSON_CHARS})"
        )
