"""The capability matrix's route dimension (#197) — which routed surfaces an engine mounts.

#192 answered one question per server, "does this origin speak the Anthropic wire", and stored it in
``Server.protocols_json``. #197 generalises that registry shape to the router's other routed surfaces:
each entry below is one named route with one **inference-free** support test, in the same two patterns
the protocol battery already uses — an ``OPTIONS`` reply that distinguishes "path exists, wrong method"
from "nothing listens here", and a request the engine answers with its own validation error *before it
resolves a model*. Nothing here generates, loads or unloads anything.

Why the word **route** and not "feature": the capability overlay (#64) already owns "capability" with
per-*model* flags spelled ``embedding``, ``image``, ``audio``, and those tags are on the same card as
this row. A dimension spelled the same way would be unreadable on the page it exists to make
legible, and #233's own docstring is what names the distinction — the overlay describes *request shapes*
a client can ask for, "not which HTTP routes an engine mounts". So this module keeps #233's vocabulary
and stores the durable version of exactly the fact its in-process memory holds today.

The vocabulary of routes is deliberately the router's own route table, not the engine's (comment 8074
settled the question comment 6818 raised as option (a)): a badge means *the router can serve this
surface here*, which is the only reading that is actionable. An engine-side capability the router cannot
route would put a badge on a card that no request can ever reach — the misleading reading #230 and #238
exist to prevent. Two exclusions follow from that rule: **System One** (#196, no `/v1/systemone` route
yet — the probe ships with that route when it does), and **realtime** (a WebSocket upgrade, which needs
its own probe shape rather than this JSON one; logged as its own ticket).

Three verdicts, and the third is the important one (#66's discipline, #239's rule):

* ``supported`` — claimed only on a conclusive signal or a corroborating pair, below;
* ``unsupported`` — claimed only on a proven negative, because a wrong ``unsupported`` takes a
  working host out of routing, which is the failure #64 says is never worth guessing at;
* ``unmeasured`` — everything else, and the card says so rather than leaving a blank. An unprobed
  route must not read as "known not to support it": that is exactly the lie #239 removed for
  protocols, and it is what makes an excluded route like System One legible as *not measured*.

The claim rules mirror the two batteries the router already trusts:

* **supported (conclusive)** — the engine rejects the empty body with a 400/422/415 that names the
  field *that route's own schema* demands (``'input' field is required`` on `/v1/embeddings`,
  ``'prompt'`` on `/v1/images/generations`). A catch-all handler cannot name a route it does not
  know about; this is the same evidence #64's embeddings probe already treats as "mounted and
  validating before any model resolves".
* **supported (corroborated)** — ``OPTIONS`` answers 405 *and* the empty POST answers 400/422/415.
  Either alone is a maybe: LM Studio's ``OPTIONS`` lies (it answers a 200 method listing on paths it
  does mount, #139's evidence comment 4925), and a gateway's default 422 says nothing about a path.
* **unsupported** — the empty POST answers 404 **and** the origin's answer for the control path is
  404 too, with neither body blaming a model. Engines disagree about an unknown path far too much to
  assume it (Strata 404s, LM Studio answers 200 with an error body, oMLX 405s every OPTIONS, Ollama's
  shim 404s "model not found" on a route it serves), so the origin supplies its own definition of
  "nothing listens here" — the same control the embeddings probe uses.
* **unmeasured** — an auth refusal (comment 4925's keyed-engine lesson: a 401 says nothing about the
  route), a catch-all 200, a 404 the control path disagrees with, a reply that blames a model, a
  transport failure.

Cadence is the fingerprint gate, not the health gate (#239's reasoning): ``discovery.py`` runs this
only when it is re-deriving the engine's family and version — registration, "Refresh models", a tunnel
agent reconnect, an engine upgrade — so a steady server is probed once and a badge cannot flip between
two health cycles. There is no clock and no TTL on a stored verdict (#233, maintainer's decision
2026-10-30): the battery's answer replaces the whole blob when it runs again, and the server row going
away is what otherwise clears it.

This module is the **only writer** of ``Server.route_matrix_json``, exactly as ``protocols.py`` is the
only writer of ``protocols_json`` (#239): a hand-set value could only ever be overwritten by the next
re-probe, so there is no pin and no admin field. Routing does not read this column yet — #233's
in-process :mod:`llm_router.proxy.route_gaps` memory still decides dispatch, and moving routing onto the
durable matrix is its own ticket. The card is the matrix's read-only view tonight.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

import httpx

from .engines import ProbeCache
from .protocols import ANTHROPIC, OPENAI, PROBE_CONTROL_PATH

# The three states, in the words the card, the REST payload and (later) routing all use. Comment 8074
# requires the badge and the router to read the same three, so there is no second vocabulary to learn.
SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
UNMEASURED = "unmeasured"
MATRIX_VERDICTS: frozenset[str] = frozenset({SUPPORTED, UNSUPPORTED, UNMEASURED})

# Bound on the stored blob, the same shape as #64's overlay bound: `eligibility` will one day parse
# this per candidate per request, so an unbounded blob is engine time, not a cosmetic excess. The
# registry below is closed, and each route keeps at most MAX_SIGNALS_PER_ROUTE evidence names, so the
# widest blob is far below this; the bound is enforced anyway so widening the vocabulary cannot grow a
# blob past it (#298 measured the same arithmetic for the overlay).
MAX_MATRIX_JSON_CHARS = 4096
MAX_SIGNALS_PER_ROUTE = 3


class Route:
    """One routed surface, its upstream path, and the credential shape that must carry the probe.

    ``required_field`` is the field that route's *own* schema demands. It is what turns a generic
    validation reply into a conclusive claim: an engine that mounts `/v1/audio/speech` complains
    about `text`, and an engine that mounts nothing on that path cannot produce that sentence.
    """

    def __init__(self, name: str, path: str, door: str, required_field: str) -> None:
        self.name = name
        self.path = path
        self.door = door
        self.required_field = required_field


# The registry: one row per route the router routes today, beside the two wires it routes
# (`protocols.py` owns those). `chat` is deliberately absent — discovery only ever runs this battery on
# a cycle whose `GET /v1/models` answered, so the chat floor is proven by construction and a probe
# would add a request to say something already known.
ROUTES: tuple[Route, ...] = (
    Route("completions", "/v1/completions", OPENAI, "prompt"),
    Route("responses", "/v1/responses", OPENAI, "input"),
    Route("embeddings", "/v1/embeddings", OPENAI, "input"),
    Route("images", "/v1/images/generations", OPENAI, "prompt"),
    Route("audio_speech", "/v1/audio/speech", OPENAI, "text"),
    Route("audio_transcriptions", "/v1/audio/transcriptions", OPENAI, "file"),
    Route("audio_translations", "/v1/audio/translations", OPENAI, "file"),
    Route("moderations", "/v1/moderations", OPENAI, "input"),
    Route("count_tokens", "/v1/messages/count_tokens", ANTHROPIC, "messages"),
)

ROUTE_NAMES: tuple[str, ...] = tuple(r.name for r in ROUTES)
# Path-keyed view of the same registry. #233's memory is keyed by upstream path, so this is what lets a
# later cycle answer "does the durable matrix already know about this path?" without re-deriving it.
ROUTE_BY_PATH: dict[str, Route] = {r.path: r for r in ROUTES}
VALIDATION_STATUSES = (400, 422, 415)

# What a badge means in words, for the card's tooltip and any later refusal message. The path is
# spelled out because a badge called `embeddings` has to say which route it measured — the capability
# overlay's `embedding` flag (#64) is a *per-model* fact and reads almost identically, so the two are
# only distinguishable if the path is named.
ROUTE_LABELS: dict[str, str] = {
    "completions": "legacy text completions (/v1/completions)",
    "responses": "the Responses API (/v1/responses)",
    "embeddings": "embeddings (/v1/embeddings)",
    "images": "image generation (/v1/images/generations)",
    "audio_speech": "text-to-speech (/v1/audio/speech)",
    "audio_transcriptions": "speech-to-text (/v1/audio/transcriptions)",
    "audio_translations": "audio translation (/v1/audio/translations)",
    "moderations": "moderations (/v1/moderations)",
    "count_tokens": "Anthropic token counting (/v1/messages/count_tokens)",
}


def matrix_explanation(
    name: str, verdict: str, signals: list[str], *, authenticated: bool, probed_at: str | None
) -> str:
    """One sentence naming what a badge measured, how it was reached, and when.

    Comment 8060's item 4 asks for the card equivalent of the ``discovery_route_matrix`` log line: an
    operator reading a badge must be able to see the evidence without shell access. The qualifier about
    the engine key is comment 4925's lesson stated where it is actionable — an unkeyed battery reads a
    keyed engine's mounted routes as auth refusals, so *its* unmeasured verdicts need a different next
    action (store the engine key) than a decidable-but-unmounted one.
    """
    label = ROUTE_LABELS.get(name, name)
    if verdict == SUPPORTED:
        head = f"Supported: the probe found this engine answers {label}"
    elif verdict == UNSUPPORTED:
        head = f"Not supported: the probe proved this engine routes nothing at {label}"
    else:
        head = f"Not measured: the probe could not decide {label}"
    evidence = f" ({', '.join(signals)})" if signals else ""
    stamp = f" Battery last ran {probed_at}." if probed_at else " The battery has never run here."
    auth = (
        "" if authenticated
        else " This server has no stored engine key, so a keyed route can answer the probe "
             "with an auth refusal."
    )
    return f"{head}{evidence}.{stamp}{auth}"


# --------------------------------------------------------------------------- the stored blob
def matrix_json(
    verdicts: dict[str, str],
    signals: dict[str, list[str]],
    *,
    authenticated: bool,
    probed_at: datetime | None,
) -> str:
    """Serialize one server's matrix. Key-stable, so a re-probe that decides nothing new does not churn
    the row (the same reason #64's overlay serializer sorts its keys).

    ``authenticated`` says whether the battery ran with the server's stored engine key. Comment 4925's
    live evidence is the reason it is stored: oMLX answers `401 API key required` to an unkeyed probe of
    a route it really mounts, so a battery that ran without the key under-reports, and the card has to
    be able to say which of the two happened rather than leaving an operator to guess.
    """
    blob: dict[str, Any] = {
        "verdicts": {name: verdicts.get(name, UNMEASURED) for name in ROUTE_NAMES},
        "signals": {
            name: sorted(signals.get(name, []))[:MAX_SIGNALS_PER_ROUTE]
            for name in ROUTE_NAMES
            if signals.get(name)
        },
        "authenticated": authenticated,
        "probed_at": probed_at.isoformat() if probed_at is not None else None,
    }
    text = json.dumps(blob, sort_keys=True, separators=(",", ":"))
    if len(text) > MAX_MATRIX_JSON_CHARS:
        raise ValueError(
            f"route matrix is {len(text)} chars, over the {MAX_MATRIX_JSON_CHARS} char bound; "
            "the registry or the signal names grew — shrink them before widening the vocabulary"
        )
    return text


def _blob(raw: str | None) -> dict[str, Any]:
    """The stored document, or an empty one when it is missing, empty or corrupt — never-probed."""
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def stored_matrix(raw: str | None) -> dict[str, str]:
    """What is *known* about one server's routed surfaces, with no fallback: `{}` means never probed.

    :func:`llm_router.proxy.protocols.stored_protocols` is the precedent this copies — a read surface
    must not invent a verdict for a server nobody asked. A row written before #197 has an empty column,
    and every route on it is simply unknown.
    """
    verdicts = _blob(raw).get("verdicts")
    if not isinstance(verdicts, dict):
        return {}
    return {
        str(name): str(verdict)
        for name, verdict in verdicts.items()
        if name in ROUTE_NAMES and verdict in MATRIX_VERDICTS
    }


def matrix_evidence(raw: str | None) -> dict[str, list[str]]:
    """The signal names each verdict rests on, so a tooltip can answer "how do you know?".

    This is the card-side equivalent of the ``discovery_route_matrix`` log line: an operator reading a
    badge has to be able to see the evidence without shell access (#140's tooltips, comment 8060's
    item 4). Empty for a server that has never been probed.
    """
    signals = _blob(raw).get("signals")
    if not isinstance(signals, dict):
        return {}
    return {
        str(name): [str(s) for s in found]
        for name, found in signals.items()
        if name in ROUTE_NAMES and isinstance(found, list)
    }


def matrix_probed_at(raw: str | None) -> str | None:
    """When the battery last ran, as an ISO string; None when it never has.

    #254's residual ask — noticing when a stale answer is costing a request — is answered by making
    the age of a verdict readable rather than by putting a clock on it.
    """
    stamp = _blob(raw).get("probed_at")
    return str(stamp) if stamp else None


def matrix_authenticated(raw: str | None) -> bool | None:
    """Whether the stored verdicts were probed *with* the engine key; None when nothing was probed."""
    blob = _blob(raw)
    value = blob.get("authenticated")
    return value if isinstance(value, bool) else None


def matrix_summary(verdicts: dict[str, str]) -> str:
    """One line per server for a narrow column (#219's tablet list): `2 supported · 1 refused · 6 not
    measured`. Built from the same three words, so a summary and the badges underneath cannot disagree.
    """
    counts = {SUPPORTED: 0, UNSUPPORTED: 0, UNMEASURED: 0}
    for name in ROUTE_NAMES:
        # Anything the caller hands in that is not one of the three words counts as not measured, the
        # same way `stored_matrix` drops an unknown verdict instead of inventing one.
        verdict = verdicts.get(name, UNMEASURED)
        counts[verdict if verdict in MATRIX_VERDICTS else UNMEASURED] += 1
    return (
        f"{counts[SUPPORTED]} supported · {counts[UNSUPPORTED]} refused · "
        f"{counts[UNMEASURED]} not measured"
    )


def matrix_badges(
    verdicts: dict[str, str],
    evidence: dict[str, list[str]],
    *,
    authenticated: bool,
    probed_at: str | None,
) -> list[dict[str, str]]:
    """The card's badge row: one badge per route the battery *decided*, in registry order.

    Deliberately not one badge per route. An engine that mounts three of these surfaces prints three
    supported tags and leaves the rest to the pending tag beside them; nine tags would turn the card's
    tag line into a second table, and the row's job is to answer "can this host do speech?" at a glance
    (#219's tablet discipline). Only the two decided words become badges — an `unmeasured` route is not a
    fact about the engine, so it gets no badge of its own.

    Each badge carries its own `title`, the sentence from :func:`matrix_explanation`: comment 8060's item
    4 requires an operator to read *how* a badge was reached without shell access, and the evidence
    differs per route (`validation_names_input` here, `corroborated_options_and_validation` there), so it
    cannot live in one shared tooltip.
    """
    badges: list[dict[str, str]] = []
    for route in ROUTES:
        verdict = verdicts.get(route.name)
        if verdict not in (SUPPORTED, UNSUPPORTED):
            continue
        badges.append({
            "verdict": verdict,
            # A refusal is spelled as one rather than only coloured: `no images` survives a reader who
            # cannot see the colour, and it matches the words a request there actually answers.
            "label": route.name if verdict == SUPPORTED else f"no {route.name}",
            "title": matrix_explanation(
                route.name, verdict, evidence.get(route.name, []),
                authenticated=authenticated, probed_at=probed_at,
            ),
        })
    return badges


def matrix_pending_note(
    verdicts: dict[str, str], *, authenticated: bool, probed_at: str | None
) -> str | None:
    """Tooltip for the card's `not measured` tag: which routes the battery could not decide, and why.

    Returns None when every route is decided, so the tag disappears rather than printing `0 not
    measured`. The names are listed because a count alone invites the wrong action: six undecided routes
    beside a stored `authenticated: false` has one fix (store the engine key), while six undecided routes
    on a gateway that answers 200 everywhere has none.
    """
    pending = [
        name for name in ROUTE_NAMES
        if verdicts.get(name, UNMEASURED) not in (SUPPORTED, UNSUPPORTED)
    ]
    if not pending:
        return None
    stamp = f" Battery last ran {probed_at}." if probed_at else " The battery has never run here."
    auth = (
        "" if authenticated
        else " This server has no stored engine key, so a keyed route can answer the probe with an "
             "auth refusal — store the key and refresh before reading too much into these."
    )
    return (
        f"Not measured: the probe could not decide {', '.join(pending)}.{stamp}{auth} "
        "An unmeasured route is not a refusal — the Refresh models button asks the engine again (#197)."
    )


def matrix_never_probed_note() -> str:
    """Tooltip for a server whose battery has never run: unknown, and what would make it known."""
    return (
        "The route probe has never run on this engine, so nothing is known about which of the router's "
        "other surfaces it mounts (#197). Unknown is not a refusal: routing still dispatches on what an "
        "engine actually answers. The Refresh models button asks it, inference-free."
    )


def matrix_settings_note(raw: str | None) -> str:
    """One sentence for the settings section: the counts, the stamp, the key caveat, and who writes it.

    The paragraph beside the wire-protocols one (#192, #239) is the card's longer-form answer, and it
    says the three things an operator needs before deciding to refresh: what is known, when it was
    asked, and whether the ask carried the engine key.
    """
    verdicts = stored_matrix(raw)
    if not verdicts:
        return matrix_never_probed_note()
    probed = matrix_probed_at(raw)
    stamp = f"The battery last ran {probed}." if probed else "The battery has never run here."
    authenticated = matrix_authenticated(raw)
    key = (
        "It ran with this server's stored engine key."
        if authenticated
        else "It ran without an engine key, so a keyed route may have answered the probe with an auth "
             "refusal and reads as not measured."
    )
    return (
        f"{matrix_summary(verdicts)}. {stamp} {key} Nothing pins any of it: discovery's probe is the only "
        "writer, the Refresh models button replaces the whole answer, and an unmeasured route is not a refusal "
        "(#197, #239's rule)."
    )


def matrix_view(raw: str | None) -> dict[str, Any]:
    """Everything one card needs from one stored blob, read once.

    The template gets a ready-made view rather than four maps to line up: a card asks whether this
    engine was probed at all, which routes it decided, what is still open, and the longer sentence for
    the settings section. Building it here keeps the parsing and the three-word vocabulary in one place
    and keeps the template free of storage shapes.
    """
    verdicts = stored_matrix(raw)
    evidence = matrix_evidence(raw)
    probed_at = matrix_probed_at(raw)
    authenticated = bool(matrix_authenticated(raw))
    return {
        "probed": bool(verdicts),
        "summary": matrix_summary(verdicts),
        "badges": matrix_badges(
            verdicts, evidence, authenticated=authenticated, probed_at=probed_at
        ),
        "pending": matrix_pending_note(
            verdicts, authenticated=authenticated, probed_at=probed_at
        ),
        "note": matrix_settings_note(raw),
    }


# --------------------------------------------------------------------------- the battery
async def detect_routes(
    clients: dict[str, httpx.AsyncClient], *, authenticated: bool
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Probe one origin for every routed surface it mounts; return ``(verdicts, signals)``.

    ``clients`` maps a door to a client already addressed at the origin with **that door's credential
    shape**: the OpenAI door's surfaces are asked with the OpenAI wire (the stored engine key travels as
    the header that door expects) and `/v1/messages/count_tokens` with the Anthropic one. Comment 4925's
    keyed-engine lesson is why this cannot be one client with one header set — a keyed origin answers 401
    to the wrong credential shape, and a 401 is deliberately not a verdict.

    Every route answers, always with one of the three words: a battery that ran leaves no gap, so a
    later cycle cannot keep a stale verdict for a surface it just failed to decide. Requests are
    inference-free — one ``OPTIONS`` and one empty-body ``POST`` per path, plus one control ``POST`` per
    door — which is what lets this ride a health-triggered cycle without touching a model.
    """
    caches = {door: ProbeCache(client) for door, client in clients.items()}
    controls = {door: await _control(caches[door]) for door in caches}
    verdicts: dict[str, str] = {}
    signals: dict[str, list[str]] = {}
    for route in ROUTES:
        cache = caches.get(route.door)
        if cache is None:
            verdicts[route.name] = UNMEASURED
            signals[route.name] = ["door_not_probed"]
            continue
        verdict, found = await _verdict(route, cache, controls[route.door])
        verdicts[route.name] = verdict
        signals[route.name] = found
    return verdicts, signals


async def _control(cache: ProbeCache) -> tuple[int | None, str]:
    """The origin's own answer for a path it cannot know about, as ``(status, text)``.

    Same control path as the #64 embeddings probe, one call per door per cycle: it is what makes a 404
    on a matrix route mean "this origin answers 404 when it routes nothing" instead of "this gateway
    404s everything, including routes it serves".
    """
    return await _empty_post(cache, PROBE_CONTROL_PATH)


async def _verdict(
    route: Route, cache: ProbeCache, control: tuple[int | None, str]
) -> tuple[str, list[str]]:
    """One route's verdict and the signal names that reached it."""
    status, text = await _empty_post(cache, route.path)
    options = await cache.options(route.path)
    signals: list[str] = []
    if options == 405:
        signals.append("options_405")

    if status is None:
        return UNMEASURED, [*signals, "transport_offline"]
    signals.append(f"post_{status}")

    if status in (401, 403):
        # Comment 4925: a keyed engine refuses a probe it has no credential for. The route may well be
        # mounted; the probe simply was not allowed to ask.
        return UNMEASURED, [*signals, "auth_refused"]
    if status in VALIDATION_STATUSES and _names_required_field(route, text):
        # Conclusive: the refusal names this route's own required field, which only a handler for
        # this route can produce.
        return SUPPORTED, [*signals, f"validation_names_{route.required_field}"]
    if status == 404 and _blames_model(text):
        # A route that validated `model` first and then 404'd is mounted (Ollama's /v1 shim).
        return UNMEASURED, [*signals, "reply_blames_model"]
    if status == 404 and control[0] == 404 and not _blames_model(control[1]):
        return UNSUPPORTED, [*signals, "route_absent_agreed_by_control"]
    if status == 404:
        return UNMEASURED, [*signals, "404_not_agreed_by_control"]
    if status in VALIDATION_STATUSES:
        # Corroborated pair: the path is routed for POST (405 on OPTIONS means "exists, other method")
        # and it validates. Either alone is a maybe, so neither claims.
        if options == 405:
            return SUPPORTED, [*signals, "corroborated_options_and_validation"]
        return UNMEASURED, [*signals, "validation_unconfirmed"]
    if status == 200:
        # LM Studio's catch-all answers 200 with an error body. Nothing about this path is proven.
        return UNMEASURED, [*signals, "catch_all_200"]
    return UNMEASURED, [*signals, f"undecidable_{status}"]


async def _empty_post(cache: ProbeCache, path: str) -> tuple[int | None, str]:
    """POST an empty JSON body and report ``(status, raw text)``; status None on a transport failure.

    Raw text rather than parsed JSON: the conclusive claim reads a sentence out of the reply, and the
    engines that produce it do not all answer JSON (the #64 embeddings probe keeps the same rule for the
    same reason). An empty body carries no `model`, so nothing can resolve, load or generate.
    """
    return await cache.post_raw(path, {})


def _names_required_field(route: Route, text: str) -> bool:
    """True when a validation reply names the field this route's schema demands, as a word.

    Word-boundary matching rather than a substring: `input` must not be matched inside
    `inputs`, and a reply that merely repeats the path back is not evidence. This is the whole
    difference between claiming a route and admitting we cannot tell, so it stays strict.
    """
    return bool(re.search(rf"\b{re.escape(route.required_field)}\b", text.lower()))


def _blames_model(text: str) -> bool:
    """True when a reply says something about a *model* rather than about the path.

    #64's embeddings rule copied verbatim: a 404 that blames a model came from a route that exists and
    validated first, so it must never be read as a gap.
    """
    return "model" in text.lower()
