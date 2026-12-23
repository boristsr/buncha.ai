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
exist to prevent. **Realtime** is the one surface excluded: a WebSocket upgrade needs its own probe shape
rather than this JSON one, and it is logged as its own ticket. The **two decision doors** are in the battery
(#913): the maintainer ruled first-class support for them on 2026-12-22 — *"I know there isn't much traffic on
it, but that's because it's been poorly supported until recently, so lets make it first class support"* — so
two more `POST`s per engine per fingerprint cycle is the price of a card that answers whether a machine
mounts `/v1/systemone` before any caller has to find out, instead of learning it from the first request and
remembering it under #233.

Three verdicts, and the third is the important one (#66's discipline, #239's rule):

* ``supported`` — claimed only on a conclusive signal or a corroborating pair, below;
* ``unsupported`` — claimed only on a proven negative, because a wrong ``unsupported`` takes a
  working host out of routing, which is the failure #64 says is never worth guessing at;
* ``unmeasured`` — everything else, and the card says so rather than leaving a blank. An unprobed
  route must not read as "known not to support it": that is exactly the lie #239 removed for
  protocols, and it is what makes an unprobed route like a decision door legible as *not measured*.

A fourth thing a row can carry, and it is none of the three: :attr:`buncha_ai.models.RouteVerdict.note`
is one sentence about what one of this route's **own callers** saw (#913) — today, a structured-decision
door refusing a request because the engine cannot produce the logprobs a decision answer is built from.
The battery never writes it and precedence never overwrites it, and the row carrying it stays
``unmeasured`` from ``native-read``, the one source with no routing authority (#317's tier rule, kept by
#330). That is the whole policy the maintainer ruled on 2026-12-22: a caller's error sentence may explain
a machine's failure on the card and may never exclude the machine, because a capability inferred from
error wording is what #317 keeps out of routing.

The probe body is ``{"model": "<one id this engine has loaded>"}`` and nothing else (#310). LM
Studio refuses an empty body by complaining about the *model* — ``Missing required parameter:
'model'``, ``No models loaded`` — which says nothing about the route, and that left all nine of its
surfaces `unmeasured` on `box-d-lms`. Naming a model makes that route's own schema speak: with a
resident id, LM Studio answered ``'prompt' field is required`` and ``Invalid type for 'input'``,
which are claims about the path.

**Resident, and only resident.** LM Studio loads a model when a request names one it has not
loaded, so an advertised-but-cold id is not free: measured on `box-d-lms` on 2026-11-04, naming the
first advertised id left it `loaded` where it had been `not loaded`. A battery cannot spend a load —
that is #197's first rule, and on a single-model host a load evicts somebody's model — so discovery
names only an id the engine's own load-state read reports as loaded, and otherwise posts #197's
empty body. The empty body still proves LM Studio's absent paths, because its refusal there quotes
the *path* (see the self-naming rule below) rather than a model; only its mounted chat-adjacent
routes stay `unmeasured` until something is resident, which is the honest answer, not a guess.

The body still carries no ``messages``, ``input``, ``prompt`` or ``file``, so nothing can generate,
and a reply that refuses the *model* rather than the route stays `unmeasured`: a model problem is not
a route verdict.

The claim rules mirror the two batteries the router already trusts:

* **supported (conclusive)** — the engine rejects the probe with a 400/422/415 that names the field
  *that route's own schema* demands (``'input' field is required`` on `/v1/embeddings`, ``'prompt'``
  on `/v1/images/generations`). A catch-all handler cannot name a route it does not know about; this
  is the same evidence #64's embeddings probe already treats as "mounted and validating before any
  model resolves".
* **supported (corroborated)** — ``OPTIONS`` answers 405 *and* the POST answers 400/422/415. Either
  alone is a maybe: LM Studio's ``OPTIONS`` lies (it answers a 200 method listing on paths it does
  mount, #139's evidence comment 4925), and a gateway's default 422 says nothing about a path.
* **unsupported (absent, agreed)** — the POST answers 404 **and** the origin's answer for the control
  path is 404 too, with neither body blaming a model. Engines disagree about an unknown path far too
  much to assume it (Strata 404s, LM Studio answers 200 with an error body, oMLX 405s every OPTIONS,
  Ollama's shim 404s "model not found" on a route it serves), so the origin supplies its own
  definition of "nothing listens here" — the same control the embeddings probe uses.
* **unsupported (the origin says so in words)** — the POST answers 200 with an error body that quotes
  *the requested path* back (``Unexpected endpoint or method. (POST /v1/audio/speech)``, LM Studio's
  measured shape on `box-d-lms`) and the control path gives the identical sentence quoting *its* own
  path (#310). That is a negative the origin stated about this path rather than a catch-all: a gateway
  that 200s with a generic body quotes nothing and stays `unmeasured`, and requiring the control to
  agree is what keeps a mounted route whose error happens to name its own path from being read as
  absent.
* **unmeasured** — an auth refusal (comment 4925's keyed-engine lesson: a 401 says nothing about the
  route), a catch-all 200 that quotes no path, a 404 the control path disagrees with, a reply that
  refuses the model, a transport failure.

Cadence is the fingerprint gate, not the health gate (#239's reasoning): ``discovery.py`` runs this
only when it is re-deriving the engine's family and version — registration, "Refresh models", a tunnel
agent reconnect, an engine upgrade — so a steady server is probed once and a badge cannot flip between
two health cycles. There is no clock and no TTL on a stored verdict (#233, maintainer's decision
2026-10-30): the battery's answer replaces the whole blob when it runs again, and the server row going
away is what otherwise clears it.

**A surface the shipped support matrix settles is never dialed** (#329). Each engine family states what
it mounts at each version band the router has measured (:data:`buncha_ai.proxy.engines.base.KnownBand`),
and discovery applies that band before the battery runs, so the battery posts only the routes the table
cannot settle — and no control ``POST`` either, on a door whose every surface is settled. A verdict so
settled carries ``source: known-by-version`` instead of ``origin-answer``, and precedence is the same
bottom-tier, fill-only rule #318 chose for a known-model list: this origin's own recorded answer always
outranks the shipped claim and survives the cycle, and *Refresh models* asks the engine all eleven routes
so the operator's recovery action is still the truth. What a shipped verdict may **do** is answered
(**#330**, maintainer, 2026-11-04): it carries routing authority, so :func:`route_absence_source` accepts
it beside the origin's own answer and a host the table rules out for a surface is not a candidate for that
surface. :func:`matrix_source_map` is what says who decided each one, and it is what keeps that authority
auditable — the badge, the settings paragraph and the refusal all name the source rather than implying the
engine said it. A ``native-read`` inference is the one source with no authority (#317's tier rule, kept).

This module is the **only writer** of the route matrix's rows
(:class:`buncha_ai.models.RouteVerdict`), exactly as ``protocols.py`` is the only writer of
``protocols_json`` (#239): a hand-set value could only ever be overwritten by the next re-probe, so there
is no pin and no admin field. Storage moved from one JSON document on the server row to one row per
(server, route) in **#332**, answering #308's storage question — the row shape is what lets **#329** record
a per-route *source*, what lets **#327**/**#330** ask a fleet-wide question, and what removes the document's
size ceiling, whose failure mode was logging a refusal and writing nothing at all. The **document is still
the module's shape and the API's payload**: :func:`store_matrix` expands a verdict set into rows,
:func:`load_matrix` and :func:`load_matrices` reassemble it, and :func:`stored_matrix`, :func:`matrix_view`,
:func:`matrix_evidence`, :func:`matrix_probed_at`, :func:`matrix_authenticated`,
:func:`route_proven_absent` and :func:`route_absence_source` keep their signatures against that assembled
document. :func:`route_absence_source` is what routing reads (#327, maintainer's answer reversing #305's
boundary, with the routing authority #330 gave the shipped table), and it is read in one place only —
:func:`buncha_ai.proxy.eligibility.route_absent_servers` drops every host whose verdict says the path the
client is asking for is not mounted, whether that verdict came from this engine or from the shipped matrix,
so the request goes to a server that mounts the route instead of being dispatched onto one that cannot
answer it. That replaces #311's narrower rule of passing such a host over inside the candidate walk, which
kept it in the set and skipped it only where an answer would cost a load or a warm-up probe. A
`native-read` inference is the one verdict routing ignores (#317's tier rule, kept by #330). The chat
floor, `/v1/messages` and realtime have no rows, so nothing is proven about them. Everything else about
dispatch is still #233's in-process :mod:`buncha_ai.proxy.route_gaps` memory, which stays the authority
for what an engine answered on a real request and outranks a stored verdict; ranking candidates on a
verdict is a separate ticket. The card is the matrix's read-only view.
"""
from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import delete
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db import get_session_factory
from ..models import RouteVerdict
from .engines import KnownBand, ProbeCache
from .protocols import ANTHROPIC, OPENAI, PROBE_CONTROL_PATH

# The three states, in the words the card, the REST payload and (later) routing all use. Comment 8074
# requires the badge and the router to read the same three, so there is no second vocabulary to learn.
SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
UNMEASURED = "unmeasured"
MATRIX_VERDICTS: frozenset[str] = frozenset({SUPPORTED, UNSUPPORTED, UNMEASURED})

# How many evidence names one route keeps (#197's tooltip bound). This bound survives #332's move to
# rows because it bounds *per route*, which is what a row is; the document-wide `MAX_MATRIX_JSON_CHARS`
# it used to sit beside is gone with the document it bounded (#308's answer), and #298's arithmetic no
# longer applies to this shape — a row cannot grow past its own signal cap, so widening the vocabulary
# can no longer cost a machine its whole matrix by making the artifact unserializable.
MAX_SIGNALS_PER_ROUTE = 3

# Who decided a verdict (#329's column). Two sources exist today: the origin's own probe answer, and the
# support matrix shipped with this router (`known-by-version`), settled from the engine's family and
# version without dialing anything. A native read (`native-read`, #317's tier-1 inference) is the third
# name in this vocabulary and nothing produces it yet. Routing authority is read from this value rather
# than from the verdict word alone (**#330**, maintainer's answer of 2026-11-04: "the point of the
# compatibility matrix is the aid routing and queuing"). Spelled as text, not an enum, so a build that
# does not know a source yet reads it as unknown instead of failing to load (#66's rule).
SOURCE_ORIGIN_ANSWER = "origin-answer"
SOURCE_KNOWN_BY_VERSION = "known-by-version"
# The name a row carries when what it records was **read off an error an engine sent to a caller** rather
# than from any endpoint's answer: #317's tier-1 inference, and the one source with no routing authority.
# #329 spelled it and nothing produced it; #913's caller-visible note is what does (#317's note), and the
# row that carries it stays `unmeasured` so the tier rule holds in the data as well as in the code.
SOURCE_NATIVE_READ = "native-read"
# A row or a document that records no source is read as this. #332 prefilled every backfilled row with
# `origin-answer` and a document written before the column existed can only have come from a probe, so
# defaulting the other way would make eligibility stop trusting every verdict stored before #329 — the
# silent removal of #327's exclusion, which is the direction this codebase never guesses in.
DEFAULT_SOURCE = SOURCE_ORIGIN_ANSWER

# Which sources may take a host out of candidacy (#330's answer). The origin's own word and the shipped
# table are both statements about the surface this router can actually use: the table is scoped to the
# family *and* the exact version band it was measured at, so a build it has not seen settles nothing
# (#329's scope 4) and a wrong claim is one *Refresh models* away (#329's scope 6).
#
# `native-read` is deliberately absent, and that is #317's tier rule surviving #330: an inference read off
# a native endpoint is about *this* machine and may cancel a probe or rank a candidate, but it is not a
# claim about a route, so it never removes a host or skips a load. An unknown source is absent too — a
# vocabulary this build does not know is not evidence of anything (#66).
ROUTING_TRUSTED_SOURCES: frozenset[str] = frozenset({SOURCE_ORIGIN_ANSWER, SOURCE_KNOWN_BY_VERSION})

# The two structured-decision doors (#913), as paths. Named here because this module is what has to know
# which surfaces a caller's error sentence is worth recording about: the shapes are vLLM's, and a
# `/v1/systemone` refusal that blames the engine's logprobs mode says something about *that door on that
# machine* that no other route's refusal would.
DECISION_DOOR_PATHS: frozenset[str] = frozenset({"/v1/systemone", "/v1/decisions"})

# The one sentence a route's row may hold (#913). Bounded because it quotes an engine's error body, and an
# engine's error body is not a length this router controls.
MAX_NOTE_CHARS = 400

# What a caller-visible complaint about a decision door has to contain to be worth recording: the engine's
# own word for the thing a decision answer is built from. Deliberately literal rather than a learned
# matcher, and two spellings because an engine uses both — `logprobs`/`logprobs_mode` in its request and
# config sentences, `log_probs` in its field names. Recording a complaint is cheap and changes no routing;
# inventing a paraphrase detector would be the thing that could be wrong.
LOGPROBS_COMPLAINTS: tuple[str, ...] = ("logprob", "log_prob")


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
# (`protocols.py` owns those). `chat` is deliberately absent — the floor of a server that answered
# `GET /v1/models` is proven by construction, so a probe would add a request to say something already
# known. #523 widened the cycles this battery runs on to the ones where a detected family supplied the
# catalog instead, and such a cycle carries no construction proof of the chat floor; what bounds the
# gap is #239's rule (an unread surface is dispatched on, not refused) plus the shipped bands, which
# settle every surface except the two decision doors for both audio families — those two are `None`
# there because no audio box has been asked them (#913 added them to this registry after those bands
# were measured, and #329's completeness rule makes that a gap on the card rather than a guess).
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
    # #913's two doors, each keyed on the field only *its* shape demands: vLLM requires `state` on
    # `/v1/systemone` and `input` on `/v1/decisions` (both also require `questions`, which the two
    # shapes share, so naming it would let one door's validation sentence vouch for the other).
    Route("systemone", "/v1/systemone", OPENAI, "state"),
    Route("decisions", "/v1/decisions", OPENAI, "input"),
)

ROUTE_NAMES: tuple[str, ...] = tuple(r.name for r in ROUTES)
# Path-keyed view of the same registry. #233's memory is keyed by upstream path, so this is what lets a
# later cycle answer "does the durable matrix already know about this path?" without re-deriving it.
ROUTE_BY_PATH: dict[str, Route] = {r.path: r for r in ROUTES}
VALIDATION_STATUSES = (400, 422, 415)

# The probe body (#310): one model the engine has loaded, and nothing else. Naming it is what turns LM
# Studio's ``Missing required parameter: 'model'`` into the route's own schema error; requiring it to be
# resident is what stops the naming from loading a model, and the absence of every field below is what
# keeps the request unable to generate. `tests/test_route_matrix.py` asserts the bodies the battery
# actually emits against this set, so a field added here cannot quietly turn a probe into a request.
PROBE_MODEL_FIELD = "model"
GENERATION_FIELDS: frozenset[str] = frozenset({
    "messages", "prompt", "input", "file", "audio", "image", "images", "text", "content",
    "max_tokens", "max_completion_tokens", "temperature", "top_p", "stream", "n", "stop",
    "size", "response_format", "tools", "functions",
})


def probe_body(model: str | None) -> dict[str, str]:
    """The one body the battery posts, to every route and to the control path.

    ``model`` is an id this engine reported **loaded** on this cycle, so naming it cannot start a load
    (#310's rule, measured against LM Studio). `{}` when there is nothing resident to name — an engine
    that has loaded nothing, or a family that publishes no load state at all — which is #197's original
    shape, chosen over inventing an id the engine never mentioned or loading one it did not want
    loaded. A route and its control path are asked with the *same* body, because the claim rules compare
    the two replies: two bodies would be two different questions, and the comparison is the whole point
    of the control.
    """
    return {PROBE_MODEL_FIELD: model} if model else {}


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
    # Named by their paths rather than by one shared capability word, because #913's ruling is that a
    # deployment can mount either shape without the other and a badge called simply "decisions" would
    # say which of the two doors a machine answers is unknowable from the card.
    "systemone": "structured decisions, TypeSafe shape (/v1/systemone)",
    "decisions": "structured decisions, OpenAI Decisions shape (/v1/decisions)",
}


def matrix_explanation(
    name: str,
    verdict: str,
    signals: list[str],
    *,
    authenticated: bool,
    probed_at: str | None,
    source: str = DEFAULT_SOURCE,
) -> str:
    """One sentence naming what a badge measured, how it was reached, and when.

    Comment 8060's item 4 asks for the card equivalent of the ``discovery_route_matrix`` log line: an
    operator reading a badge must be able to see the evidence without shell access. The qualifier about
    the engine key is comment 4925's lesson stated where it is actionable — an unkeyed battery reads a
    keyed engine's mounted routes as auth refusals, so *its* unmeasured verdicts need a different next
    action (store the engine key) than a decidable-but-unmounted one.

    A ``known-by-version`` verdict gets its own sentence rather than the probe's with a caveat appended
    (#329): the first words have to say that nothing was asked of this machine, because the same two
    words — `supported`, `unsupported` — otherwise read as an observation of the engine in front of the
    operator. It also states the consequence that matters on the card: routing does act on a shipped
    verdict (#330), and *Refresh models* replaces it with an answer from this engine.
    """
    label = ROUTE_LABELS.get(name, name)
    if source == SOURCE_KNOWN_BY_VERSION:
        mounted = (
            f"Known from the support matrix shipped with this router: this engine family mounts {label} "
            "at the version it was fingerprinted as"
        )
        absent = (
            f"Known from the support matrix shipped with this router: this engine family does not mount "
            f"{label} at the version it was fingerprinted as"
        )
        head = mounted if verdict == SUPPORTED else absent
        evidence = f" ({', '.join(signals)})" if signals else ""
        return (
            f"{head}{evidence}. Nothing was asked of this engine for it (#329 saves those requests), and "
            "routing does act on it (#330), so a server can be left out of a request on this router's "
            "knowledge rather than on its engine's answer. Refresh models asks this engine the whole set, "
            "and its answer replaces the assumption."
        )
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


# --------------------------------------------------------------------------- the document
def matrix_json(
    verdicts: dict[str, str],
    signals: dict[str, list[str]],
    *,
    authenticated: bool,
    probed_at: datetime | None,
    sources: Mapping[str, str] | None = None,
) -> str:
    """Serialize one server's matrix into the document every reader reads.

    Key-stable, so a re-probe that decides nothing new produces the same text (the same reason #64's
    overlay serializer sorts its keys). Nothing stores this any more: **#332** moved the durable form to
    one row per (server, route), and this is what :func:`load_matrix` reassembles from those rows, what
    the REST payload and the card are built from, and what :func:`route_proven_absent` reads. The size
    bound this function used to enforce went with the stored blob (#308's answer): a row cannot outgrow
    its own :data:`MAX_SIGNALS_PER_ROUTE` cap, so widening the vocabulary can no longer cost a machine its
    whole matrix by making the artifact unserializable.

    ``authenticated`` says whether the battery ran with the server's stored engine key. Comment 4925's
    live evidence is the reason it is kept: oMLX answers `401 API key required` to an unkeyed probe of
    a route it really mounts, so a battery that ran without the key under-reports, and the card has to
    be able to say which of the two happened rather than leaving an operator to guess.

    ``sources`` (#329) records who decided each route, and the key is **omitted entirely** unless some
    route was decided by something other than the origin's own probe. That is not a saving: it is what
    keeps a document about an engine that answered everything byte-for-byte what it was before the
    source column existed, which is the contract #332's rows round-trip test holds.
    """
    decided = {
        name: source
        for name, source in (sources or {}).items()
        if name in ROUTE_NAMES and source != DEFAULT_SOURCE
    }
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
    if decided:
        blob["sources"] = decided
    return json.dumps(blob, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------------------- the rows (#332)
@dataclass(frozen=True)
class VerdictRow:
    """One route's answer for one cycle, as the row writer stores it.

    Five facts, all per-route, because #332 made a route the thing a verdict belongs to and **#329** put
    a second *source* of verdicts beside the battery. A route settled from the shipped matrix was answered
    at no moment — its ``probed_at`` is None, because the battery never answered *this* engine — and
    carries the band's provenance instead of signal names, while a route the battery asked carries a stamp
    and the signals that reached it. Carrying the five as one object is what stops the writer from taking
    five parallel dicts that can disagree about which routes they cover.

    ``note`` is a sixth, and it is not the battery's: a cycle never has anything to say there, so no
    constructor in this module passes it. It exists so :func:`record_route_note` can build the row that
    carries a caller's observation for a route no cycle has answered, without inventing a verdict to put
    beside it.
    """

    verdict: str
    signals: tuple[str, ...]
    source: str
    probed_at: datetime | None
    authenticated: bool
    note: str = ""


def _capped(signals: Sequence[str]) -> tuple[str, ...]:
    """Sorted and trimmed to the per-row evidence bound, so a writer cannot store a longer claim than a
    row can hold (#197's tooltip bound, unchanged by #332 because it bounds one route)."""
    return tuple(sorted(str(name) for name in signals)[:MAX_SIGNALS_PER_ROUTE])


def probed_rows(
    verdicts: Mapping[str, str],
    signals: Mapping[str, list[str]],
    *,
    authenticated: bool,
    probed_at: datetime | None,
) -> dict[str, VerdictRow]:
    """The battery's answers as rows, each sourced ``origin-answer`` and stamped.

    A row exists for every route the battery **asked**, including the `unmeasured` ones it could not
    decide: that is #197's rule that a battery's answer replaces the routes it ran, so a surface the
    origin has since dropped cannot keep a stale ``supported`` from an earlier cycle. A battery that ran
    its whole registry therefore still replaces every row the server had.

    A route that is *absent* from ``verdicts`` gets no row (#329). Absent means the battery never asked
    it, which is the case the shipped matrix exists for: padding an answer with `unmeasured` rows for the
    routes the table settled would erase the shipped verdict at the merge, and invent a full-registry probe
    that cost two requests per surface (#239's rule for an absent fact). A word outside the three is stored as
    ``unmeasured`` rather than as a claim (#66).
    """
    return {
        name: VerdictRow(
            verdict=(
                verdict if (verdict := verdicts[name]) in MATRIX_VERDICTS else UNMEASURED
            ),
            signals=_capped(signals.get(name, [])),
            source=SOURCE_ORIGIN_ANSWER,
            probed_at=probed_at,
            authenticated=authenticated,
        )
        for name in ROUTE_NAMES
        if name in verdicts
    }


def settled_rows(
    stored: Sequence[RouteVerdict],
    probed: Mapping[str, VerdictRow],
    band: KnownBand | None,
    *,
    authenticated: bool,
) -> dict[str, VerdictRow]:
    """Assemble the rows one fingerprint cycle writes, from what the battery asked and what the shipped
    matrix settled (#329's precedence: the origin's word outranks the table, and the table outranks
    nothing but silence).

    Three outcomes per route, in this order:

    * **asked this cycle** — the battery's answer, whatever it says, replacing a stored row. This is the
      "origin outranks the table" half of scope 6, and it is also #197's replace-the-whole-answer rule: a
      surface the engine has since dropped loses its stale ``supported``.
    * **settled by the band, and this origin answered it before** — the stored row is kept verbatim,
      verdict, evidence, stamp and source intact. Overwriting an engine's own answer with a shipped
      assumption would be the failure #318's fill-only precedence exists to prevent, and it would make
      *Refresh models* the only way back to the truth.
    * **settled by the band, never answered here** — the table's verdict, sourced ``known-by-version``,
      with the band's provenance as its evidence and no stamp, because the battery has never answered
      this route on this machine.

    Anything else gets **no row**. #332 could assume a cycle that ran answered the whole registry; with
    the table that is no longer true, and an ``unmeasured`` row for every question nobody asked would be a
    row of claims (#239's rule for an absent fact). :func:`matrix_pending_note` still lists the missing routes, so an
    unsettled surface reads on the card as *not measured* rather than as a blank.

    ``authenticated`` is this cycle's engine-key presence, written on the table's rows too: the column
    records whether the *server* has a stored key — which is what the card's caveat says — and says
    nothing about a verdict no probe produced. Whether such a verdict may take a host out of candidacy is
    decided from ``source``, not from this flag: **#330** answered yes for ``known-by-version`` on
    2026-11-04, and :data:`ROUTING_TRUSTED_SOURCES` is where that authority lives.
    """
    kept = {row.route: row for row in stored if row.route in ROUTE_NAMES}
    rows: dict[str, VerdictRow] = {}
    for name in ROUTE_NAMES:
        answer = probed.get(name)
        if answer is not None:
            rows[name] = answer
            continue
        claim = band.routes.get(name) if band is not None else None
        if claim is None:
            continue
        previous = kept.get(name)
        if previous is not None and previous.source == SOURCE_ORIGIN_ANSWER:
            rows[name] = VerdictRow(
                verdict=previous.verdict,
                signals=_capped(_signal_list(previous.signals_json)),
                source=SOURCE_ORIGIN_ANSWER,
                probed_at=previous.probed_at,
                authenticated=bool(previous.authenticated),
            )
            continue
        rows[name] = VerdictRow(
            verdict=SUPPORTED if claim.mounted else UNSUPPORTED,
            signals=_capped([*band.evidence, claim.proof]),
            source=SOURCE_KNOWN_BY_VERSION,
            probed_at=None,
            authenticated=authenticated,
        )
    return rows


async def load_rows(db: AsyncSession, server_id: int) -> list[RouteVerdict]:
    """One server's stored verdict rows, for the precedence a cycle has to apply (#329).

    Call it inside the write transaction, beside :func:`store_matrix`: reading the stored answers before
    replacing them is only meaningful if both are the same transaction, or a concurrent cycle could
    answer a route between the read and the delete.
    """
    return list((await db.exec(select(RouteVerdict).where(RouteVerdict.server_id == server_id))).all())


async def store_matrix(db: AsyncSession, server_id: int, rows: Mapping[str, VerdictRow]) -> str:
    """Replace one server's verdict rows with this cycle's answer — the matrix's **only writer** (#239).

    Deleting before inserting is #197's "the battery's answer replaces the whole document" rule carried
    onto rows: a surface the origin has since dropped must not keep a stale ``supported`` from an earlier
    cycle, and there is no pin to preserve. Routes the cycle did not settle get no row (#329) rather than
    an ``unmeasured`` placeholder: an absence is what a route nobody asked about actually is.

    Writes inside the caller's transaction — discovery commits this in the same transaction as the
    fingerprint it came from (`proxy/discovery.py`), so a cycle that fails afterwards leaves the previous
    answer in place rather than half a matrix.

    Returns the assembled document, so a caller that also wants to log or report the matrix does not read
    the rows back.
    """
    # A note is not the battery's answer, so a cycle that replaces every answer must not take it. Reading
    # them back before the delete is what keeps a caller's observation of a broken engine surviving the
    # fingerprint cycle that happens to run five minutes later (#913).
    kept = {
        str(route): str(note)
        for route, note in (
            await db.exec(
                select(RouteVerdict.route, RouteVerdict.note).where(
                    RouteVerdict.server_id == server_id, RouteVerdict.note != ""
                )
            )
        ).all()
        if note
    }
    await db.exec(delete(RouteVerdict).where(RouteVerdict.server_id == server_id))
    written: list[RouteVerdict] = []
    for name in ROUTE_NAMES:
        row = rows.get(name)
        if row is None:
            continue
        record = RouteVerdict(
            server_id=server_id,
            route=name,
            verdict=row.verdict if row.verdict in MATRIX_VERDICTS else UNMEASURED,
            signals_json=json.dumps(list(row.signals)),
            probed_at=row.probed_at,
            authenticated=row.authenticated,
            source=row.source or DEFAULT_SOURCE,
            note=row.note or kept.get(name, ""),
        )
        db.add(record)
        written.append(record)
    # Assembled from the rows rather than from the input mapping, so the value returned here is the same
    # text `load_matrix` answers a moment later: an unsettled route is absent from both, and a caller that
    # logs or reports this does not report a full-registry document the column cannot reproduce (#329 made
    # a partial answer possible, where before a battery always covered the registry).
    return document_from_rows(written)



# --------------------------------------------------------------------------- a caller's observation (#913)
def logprobs_complaint(body: str | bytes | None) -> bool:
    """Does this engine error body complain about **logprobs**, the thing a decision answer is built from?

    A decision model returns typed answers with calibrated probabilities, so the per-option masses come
    out of the engine's logprobs; a build started without a mode that can produce them refuses the door
    with a sentence about exactly that. Nothing else an engine complains about is this fact, so the test is
    the literal word (:data:`LOGPROBS_COMPLAINT`) and nothing is inferred about whether the door is
    mounted, whether the model has a decision head, or whether anything else on this machine works.
    """
    if not body:
        return False
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
    folded = text.casefold()
    return any(word in folded for word in LOGPROBS_COMPLAINTS)


async def record_route_note(
    server_id: int, route: str, note: str, *, db: AsyncSession | None = None
) -> bool:
    """Record one sentence about a route **from a caller's request**, and report whether it was new.

    The only writer of :attr:`buncha_ai.models.RouteVerdict.note`, and deliberately not a
    :func:`store_matrix` caller: a note is not this cycle's answer about what the engine mounts, so it
    neither replaces a verdict nor is replaced by a cycle that does (:func:`store_matrix` carries notes
    across its own delete). A route the battery has answered keeps its verdict and its source and gains a
    sentence; a route nobody has answered gets a row that says ``unmeasured`` from
    :data:`SOURCE_NATIVE_READ`, which is the one source routing is not allowed to act on (#317's tier
    rule, kept through #330) — the reason this function can exist without any possibility of taking a host
    out of candidacy for anything.

    Writes in its own session unless the caller is already inside one, so a note outlives the request that
    produced it: the dispatch path's transaction is the caller's, and a record of what an engine answered
    should not depend on whether that request completed.

    Returns True when this said something the card did not already say — the caller logs on that, because
    the whole point of the record is that the next reader does not have to find the ledger row for the one
    caller who saw it.
    """
    text = " ".join(note.split())[:MAX_NOTE_CHARS]
    if not text or route not in ROUTE_LABELS:
        return False

    async def _write(session: AsyncSession) -> bool:
        row = await session.get(RouteVerdict, (server_id, route))
        if row is None:
            session.add(RouteVerdict(
                server_id=server_id, route=route, verdict=UNMEASURED, signals_json="[]",
                probed_at=None, authenticated=False, source=SOURCE_NATIVE_READ, note=text,
            ))
            await session.flush()
            return True
        if row.note == text:
            return False
        row.note = text
        session.add(row)
        await session.flush()
        return True

    if db is not None:
        return await _write(db)
    factory = get_session_factory()
    async with factory() as session:
        written = await _write(session)
        await session.commit()
        return written


def _signal_list(raw: str | None) -> list[str]:
    """The evidence names stored on one row; ``[]`` when the column is empty, not a list, or corrupt.

    Sorted on the way out as well as on the way in: a row written by hand, or by a database edit, must
    read the same as one the battery wrote, because the card's tooltip and the REST payload compare these
    lists.
    """
    try:
        found = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    return sorted(str(name) for name in found) if isinstance(found, list) else []


def document_from_rows(rows: Sequence[RouteVerdict]) -> str:
    """Reassemble one server's document from its rows (#332).

    Emits only what the rows say, rather than padding out the registry: a battery that decided three
    routes leaves the other six absent, which is exactly what :func:`stored_matrix` reads as *not
    measured* and :func:`matrix_pending_note` lists as undecided (#66's rule for absent facts). No rows
    gives ``"{}"``, the never-probed document every reader already treats as unknown rather than as a row
    of refusals (#239's rule for protocols).

    The two qualifiers that used to sit on the document are re-derived here. ``authenticated`` is False if
    **any** row says so — not because dispatch gates on it any more (**#319** answered that an unkeyed
    verdict counts), but because a mixed set is honestly "part of this machine was asked through a
    credential and part was not", and the card's wording depends on it. ``probed_at`` is the latest stamp,
    which is the honest answer to "when was this machine last asked?" once **#329** lets one route's
    verdict come from the shipped table and another from the origin, at different moments.

    A row naming a route this build does not know is dropped rather than reported, the same way an unknown
    key in a hand-written document is dropped: a verdict nobody can name is not a fact about the engine.

    ``sources`` is emitted only when some row was decided by something other than the origin's probe
    (#329), for the same reason :func:`matrix_json` omits it otherwise: an all-``origin-answer`` row set —
    every row #332 backfilled, and every row a full battery writes — has to reassemble to the document the
    column held, which is what that ticket's byte-identity test asserts.
    """
    if not rows:
        return "{}"
    verdicts: dict[str, str] = {}
    signals: dict[str, list[str]] = {}
    sources: dict[str, str] = {}
    notes: dict[str, str] = {}
    authenticated = True
    probed_at: datetime | None = None
    for row in rows:
        if row.route not in ROUTE_NAMES:
            continue
        verdicts[row.route] = row.verdict
        found = _signal_list(row.signals_json)
        if found:
            signals[row.route] = found
        if getattr(row, "note", ""):
            notes[row.route] = str(row.note)
        if row.source and row.source != DEFAULT_SOURCE:
            sources[row.route] = str(row.source)
        authenticated = authenticated and bool(row.authenticated)
        stamp = row.probed_at
        if stamp is not None and (probed_at is None or stamp > probed_at):
            probed_at = stamp
    blob: dict[str, Any] = {
        "verdicts": verdicts,
        "signals": signals,
        "authenticated": authenticated,
        "probed_at": probed_at.isoformat() if probed_at is not None else None,
    }
    if sources:
        blob["sources"] = sources
    if notes:
        blob["notes"] = notes
    return json.dumps(blob, sort_keys=True, separators=(",", ":"))


async def load_matrices(db: AsyncSession, server_ids: Sequence[int]) -> dict[int, str]:
    """Assembled documents for a set of servers, in one query (#332 scope 4).

    Every requested id gets an entry, `"{}"` for a server with no rows, so a caller never needs a missing
    key branch and a never-probed engine reads as unknown instead of as an absent fact. Eligibility calls this
    once per request for the whole candidate set (#327's read), beside the `ServerModel` query
    `candidates_for_model` already runs on those same ids — which is the reason rows were affordable.
    """
    if not server_ids:
        return {}
    rows = (
        await db.exec(select(RouteVerdict).where(RouteVerdict.server_id.in_(list(server_ids))))
    ).all()
    by_server: dict[int, list[RouteVerdict]] = {}
    for row in rows:
        by_server.setdefault(row.server_id, []).append(row)
    return {
        server_id: document_from_rows(by_server.get(server_id, []))
        for server_id in server_ids
    }


async def load_matrix(db: AsyncSession, server_id: int) -> str:
    """One server's assembled document; `"{}"` when its battery has never run.

    The single-row form of the batched read, for the responses that describe one server. A page or a
    payload that reports several servers should batch through :func:`load_matrices` instead.
    """
    rows = (
        await db.exec(select(RouteVerdict).where(RouteVerdict.server_id == server_id))
    ).all()
    return document_from_rows(rows)


def _blob(raw: str | None) -> dict[str, Any]:
    """The assembled document, or an empty one when it is missing, empty or corrupt — never-probed."""
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def stored_matrix(raw: str | None) -> dict[str, str]:
    """What is *known* about one server's routed surfaces, with no fallback: `{}` means never probed.

    :func:`buncha_ai.proxy.protocols.stored_protocols` is the precedent this copies — a read surface
    must not invent a verdict for a server nobody asked. A server with no verdict rows — one written
    before #197, or one whose battery has not run since #332 moved the storage to rows — leaves every
    route simply unknown.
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


def matrix_notes(raw: str | None) -> dict[str, str]:
    """What one of this server's own callers observed about each route (#913), keyed by route.

    Not verdicts, not evidence for one: these are sentences an engine said to a caller in an error body,
    recorded because the card is where an operator looks at a machine and because the alternative is one
    ledger row among thousands. Nothing in this package reads them for a routing decision — the row that
    carries one stays `unmeasured` from `native-read`, the source outside
    :data:`ROUTING_TRUSTED_SOURCES` (#317's tier rule) — so an empty dict here means nothing was seen,
    and a sentence here changes which candidate serves a request exactly as much as a tooltip does.
    """
    recorded = _blob(raw).get("notes")
    if not isinstance(recorded, dict):
        return {}
    return {
        str(name): str(note)
        for name, note in recorded.items()
        if name in ROUTE_NAMES and note
    }


def matrix_sources(raw: str | None) -> dict[str, str]:
    """Who decided each verdict, for the routes that record a non-default source (#329).

    Routes decided by the origin's own probe are deliberately absent — that is the default, and a
    document that records nothing was written before the source column existed (#332's backfill). A
    caller therefore reads :meth:`dict.get` with :data:`DEFAULT_SOURCE`, or uses
    :func:`matrix_source_map` to get an entry for every reported route.
    """
    recorded = _blob(raw).get("sources")
    if not isinstance(recorded, dict):
        return {}
    return {
        str(name): str(source)
        for name, source in recorded.items()
        if name in ROUTE_NAMES and source
    }


def matrix_source_map(raw: str | None) -> dict[str, str]:
    """Who decided each route the matrix *reports*, one entry per reported route (#329).

    `GET /servers/{id}` answers `route_matrix` and `route_matrix_sources` together, and an agent
    deciding what to trust with them needs the same key set: filling the default here is what stops the
    two maps disagreeing about which routes are known. A route nobody settled has no entry in either,
    because there is no verdict to attribute.
    """
    recorded = matrix_sources(raw)
    return {name: recorded.get(name, DEFAULT_SOURCE) for name in stored_matrix(raw)}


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
    sources: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """The card's badge row: one badge per route the battery *decided*, in registry order.

    Deliberately not one badge per route. An engine that mounts three of these surfaces prints three
    supported tags and leaves the rest to the pending tag beside them; eleven tags would turn the card's
    tag line into a second table, and the row's job is to answer "can this host do speech?" at a glance
    (#219's tablet discipline). Only the two decided words become badges — an `unmeasured` route is not a
    fact about the engine, so it gets no badge of its own.

    Each badge carries its own `title`, the sentence from :func:`matrix_explanation`: comment 8060's item
    4 requires an operator to read *how* a badge was reached without shell access, and the evidence
    differs per route (`validation_names_input` here, `corroborated_options_and_validation` there), so it
    cannot live in one shared tooltip.

    A badge the shipped matrix settled is labelled `images (known)` rather than given a second tag
    (#329's scope 6, "an assumption is visibly an assumption"): one tag per route keeps the row
    scannable, and the suffix plus the tooltip's first sentence are enough to say this was not observed
    on this machine. It is spelled `known` and not `assumed` because the claim is measured — it came from
    a battery run on a build of this family, quoted in the tooltip — and what it is not is *this*
    engine's answer.
    """
    recorded = sources or {}
    badges: list[dict[str, str]] = []
    for route in ROUTES:
        verdict = verdicts.get(route.name)
        if verdict not in (SUPPORTED, UNSUPPORTED):
            continue
        source = recorded.get(route.name, DEFAULT_SOURCE)
        suffix = " (known)" if source == SOURCE_KNOWN_BY_VERSION else ""
        badges.append({
            "verdict": verdict,
            # A refusal is spelled as one rather than only coloured: `no images` survives a reader who
            # cannot see the colour, and it matches the words a request there actually answers.
            "label": (route.name if verdict == SUPPORTED else f"no {route.name}") + suffix,
            "title": matrix_explanation(
                route.name, verdict, evidence.get(route.name, []),
                authenticated=authenticated, probed_at=probed_at, source=source,
            ),
        })
    return badges


def matrix_pending_note(
    verdicts: dict[str, str],
    *,
    authenticated: bool,
    probed_at: str | None,
    sources: Mapping[str, str] | None = None,
) -> str | None:
    """Tooltip for the card's `not measured` tag: which routes the battery could not decide, and why.

    Returns None when every route is decided, so the tag disappears rather than printing `0 not
    measured`. The names are listed because a count alone invites the wrong action: six undecided routes
    beside a stored `authenticated: false` has one fix (store the engine key), while six undecided routes
    on a gateway that answers 200 everywhere has none.

    With #329 a route can also be undecided because neither the shipped matrix nor the probe settled it,
    which is a third reading an operator would otherwise misdiagnose as a failed probe — so when some
    routes *were* settled from the table, the note says the open ones are what the table could not answer
    and the engine was therefore asked about.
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
    settled = sorted(
        name for name, source in (sources or {}).items()
        if source == SOURCE_KNOWN_BY_VERSION
    )
    shipped = (
        f" The support matrix shipped with this router settled {', '.join(settled)} without asking; "
        "these are the surfaces it could not settle (#329)."
        if settled else ""
    )
    return (
        f"Not measured: the probe could not decide {', '.join(pending)}.{stamp}{auth}{shipped} "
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

    #329 adds a fourth: how much of what is known was never asked of this machine at all. Naming the
    count and the routes is what makes a card that reads as fully decided legible as partly shipped
    knowledge — and since **#330** that distinction matters operationally rather than only descriptively,
    because those verdicts are what leaves a host out of candidacy for a surface, so the paragraph has to
    say where the claim came from and what replaces it.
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
    known = sorted(
        name for name, source in matrix_sources(raw).items()
        if source == SOURCE_KNOWN_BY_VERSION and name in verdicts
    )
    shipped = (
        f" {len(known)} of these ({', '.join(known)}) are what the support matrix shipped with this "
        "router says about the engine's family and version rather than what this engine answered (#329), "
        "and routing does act on them (#330) — Refresh models asks the engine and its answer replaces "
        "the assumption."
        if known else ""
    )
    return (
        f"{matrix_summary(verdicts)}. {stamp} {key} Nothing pins any of it: discovery's probe is the only "
        "writer of the verdicts, the Refresh models button replaces the whole answer, and an unmeasured "
        f"route is not a refusal (#197, #239's rule).{shipped}"
    )


def matrix_notices(raw: str | None) -> list[str]:
    """One line per route whose own callers saw something the verdicts do not say (#913).

    Rendered beside the settings paragraph rather than as a badge, because a note is not a verdict and the
    badge row's rule is that only `supported` and `unsupported` get a badge. Each line names the route,
    what was seen, and the one thing that is explicitly *not* being claimed: that the router has excluded
    anything over it. A caller-visible error sentence is the weakest evidence this router acts on, and the
    sentence has to say so on the card or the next reader will assume it already moved routing.
    """
    return [
        f"{ROUTE_LABELS.get(name, name)}: {note} A caller's own request is what showed this; the router "
        "records it and still routes this surface here — a note never takes a host out of candidacy "
        "(#317's tier rule, #913)."
        for name, note in matrix_notes(raw).items()
    ]


def matrix_view(raw: str | None) -> dict[str, Any]:
    """Everything one card needs from one assembled document, read once.

    The template gets a ready-made view rather than four maps to line up: a card asks whether this
    engine was probed at all, which routes it decided, what is still open, who decided each one (#329),
    and the longer sentence for the settings section. Building it here keeps the parsing and the
    three-word vocabulary in one place and keeps the template free of storage shapes.
    """
    verdicts = stored_matrix(raw)
    evidence = matrix_evidence(raw)
    probed_at = matrix_probed_at(raw)
    authenticated = bool(matrix_authenticated(raw))
    sources = matrix_sources(raw)
    return {
        "probed": bool(verdicts),
        "summary": matrix_summary(verdicts),
        "sources": matrix_source_map(raw),
        "badges": matrix_badges(
            verdicts, evidence, authenticated=authenticated, probed_at=probed_at, sources=sources
        ),
        "pending": matrix_pending_note(
            verdicts, authenticated=authenticated, probed_at=probed_at, sources=sources
        ),
        "note": matrix_settings_note(raw),
        "notices": matrix_notices(raw),
    }


# --------------------------------------------------------------------------- eligibility's read
def route_absence_source(raw: str | None, path: str) -> str | None:
    """Which trusted source proves this path absent, or ``None`` when nothing does (#327's read, #330's authority).

    Returning the source rather than a bare yes is what lets the refusal say *who* said it: an operator
    reading "the route probe found no such route on a" has a stale verdict to refresh, and one reading
    "the shipped support matrix says no such route for b" has a shipped claim whose fix is the same button
    but a different expectation — that engine was never asked.

    This is a reader and nothing else. What acts on it is #327 (maintainer's answer, reversing #305's
    boundary) together with **#330** (maintainer's answer of 2026-11-04, giving the shipped table routing
    authority): :func:`buncha_ai.proxy.eligibility.route_absent_servers` uses it to drop the host from the
    candidate set for that surface, so the request goes to a server that mounts the route rather than being
    dispatched onto one that cannot answer it. #311's narrower rule — keep the host in the walk and pass it
    over only where an answer would cost a model load or a warm-up probe — went away with #327, which is why
    this answers a question about the *route* and says nothing about residency, warmth or queue.

    Three answers are ``None``, each for its own reason:

    * ``supported`` or ``unmeasured`` — an undecided route is not a refusal (#239's rule), so an engine
      the battery could not read, and an engine family the table has not measured, are dispatched exactly
      as they were before this filter existed;
    * a path outside :data:`ROUTE_BY_PATH` — the chat floor, `/v1/messages` and realtime have no row,
      because the battery only runs on a cycle whose ``GET /v1/models`` answered, so chat is proven by
      construction and a request on a route that was never measured is not evidence of anything;
    * a source outside :data:`ROUTING_TRUSTED_SOURCES` (#330) — a ``native-read`` inference stays tier 1
      (#317: it may cancel a probe and rank a candidate, never remove a host or skip a load), and a source
      this build does not name proves nothing. An empty or corrupt document reads the same as unmeasured:
      no rows, never probed.

    What this deliberately does **not** require is a keyed battery (**#319**, maintainer's answer of
    2026-11-04): ``route_matrix_authenticated`` is provenance for the card, not a trust gate on candidacy.
    An engine the router reaches without a credential *is* the engine the router routes to, so its
    agreeing ``404`` pair is a true statement about the surface this router can use — "it would mount the
    route if a key were present" is irrelevant, because it is not present. The two facts that make an
    origin's verdict trustworthy are still the ones the battery enforces: the word is ``unsupported``
    rather than ``unmeasured``, and the route's ``404`` agrees with the control path's (#310's rule that an
    origin answering a known path some other way is never called absent). A keyed engine that refuses the
    probe is untouched by this: it answers 401, which is undecidable, so it stores no verdict for routing
    to act on. A shipped verdict's equivalent discipline is its band: ``since == until``, measured on a
    named host on a named date (:mod:`buncha_ai.proxy.engines`), because an assumption about a build the
    fleet never asked must not cost that build its traffic.

    Note what this deliberately does **not** consult: #233's in-process memory of refusals seen on real
    requests. That table stays the authority for what an engine actually answered, and the caller defers to
    it — :func:`buncha_ai.proxy.eligibility.route_absent_servers` forgives a path that has since answered
    on a live request, so a verdict that went stale, or a shipped claim that was simply wrong, cannot keep
    a working host out of routing for longer than one answered request or one refresh.
    """
    route = ROUTE_BY_PATH.get(path)
    if route is None:
        return None
    if stored_matrix(raw).get(route.name) != UNSUPPORTED:
        return None
    source = matrix_sources(raw).get(route.name, DEFAULT_SOURCE)
    return source if source in ROUTING_TRUSTED_SOURCES else None


def route_proven_absent(raw: str | None, path: str) -> bool:
    """:func:`route_absence_source` as a yes-or-no question: has a trusted source proven this path absent?

    Kept because most readers only want the verdict word, and because #317's tier-1 acceptance is asserted
    through it: a ``native-read`` ``unsupported`` answers False here even though the verdict column says the
    route is not mounted, which is the whole difference between an inference about *this* machine and a
    claim about a route.
    """
    return route_absence_source(raw, path) is not None


def absent_route_refusal(
    named: str, server_names: Sequence[str], shipped_names: Sequence[str] = ()
) -> str:
    """The message behind an `endpoint_not_supported` whose candidates a stored verdict ruled out (#327).

    The names are in the sentence because a machine that disappears from routing with no explanation
    sends an operator hunting for a bug that does not exist: the verdict is stored on that server's row,
    and the reply has to say which servers it excluded and what re-asks the engine. *Refresh models*
    re-probes and replaces the whole answer, which is how a verdict that went stale — an engine that
    mounted the route behind a build flag without its version moving — gets undone.

    #330 adds the second kind of exclusion, and it has to say so: a host ruled out by the shipped support
    matrix was never asked about this route, so a caller reading the same sentence as an engine's own
    refusal would look for an engine bug that is not there. The remedy is identical — *Refresh models*
    ignores the table and asks (#329's scope 6) — which is why both clauses still end on that action.
    """
    origin = ", ".join(sorted(set(server_names)))
    shipped = ", ".join(sorted(set(shipped_names)))
    clauses: list[str] = []
    if origin:
        clauses.append(f"The route probe found no such route on {origin}")
    if shipped:
        clauses.append(
            f"the shipped support matrix (#329) says no such route for {shipped}, "
            "which is this router's knowledge of those engines' family and version rather than an "
            "answer from them"
        )
    if not clauses:
        clauses.append("the route probe found no such route on the servers it tried")
    return (
        f"No authorized server implements {named}. "
        + "; ".join(clauses)
        + "; press Refresh models on a server to ask its engine again (#197)."
    )


# --------------------------------------------------------------------------- the battery
async def detect_routes(
    clients: dict[str, httpx.AsyncClient],
    *,
    authenticated: bool,
    probe_model: str | None = None,
    skip_routes: Collection[str] = (),
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Probe one origin for every routed surface it mounts; return ``(verdicts, signals)``.

    ``probe_model`` is one model id this origin reported **loaded** on this cycle (#310). It is named
    in every probe body so the reply comes from the route's own schema instead of from model
    resolution, and it is never a cold id because naming a cold one makes some engines load it. None
    means there was nothing resident to name, and the battery posts #197's empty body.

    ``clients`` maps a door to a client already addressed at the origin with **that door's credential
    shape**: the OpenAI door's surfaces are asked with the OpenAI wire (the stored engine key travels as
    the header that door expects) and `/v1/messages/count_tokens` with the Anthropic one. Comment 4925's
    keyed-engine lesson is why this cannot be one client with one header set — a keyed origin answers 401
    to the wrong credential shape, and a 401 is deliberately not a verdict.

    ``skip_routes`` (#329) is the list of surfaces the shipped support matrix has already settled, and
    asking them again is the request this ticket exists to save. A skipped route gets **no entry** in
    either map, rather than ``unmeasured``: the caller knows what settled it, and writing an
    ``unmeasured`` here would erase the shipped verdict when the two are merged into rows. The saving
    goes one step past the route POSTs — a door whose every surface is settled gets no control POST
    either, because the control exists only to corroborate a route's answer, so a family the table
    answers completely costs this battery nothing at all.

    Every route the battery *asked* answers, always with one of the three words: a battery that ran
    leaves no gap for that route, so a later cycle cannot keep a stale verdict for a surface it just
    failed to decide. Requests are inference-free — one ``OPTIONS`` and one generation-free ``POST`` per
    path, plus one control ``POST`` per asked door — which is what lets this ride a health-triggered
    cycle without touching a model.
    """
    settled = set(skip_routes)
    asked = [route for route in ROUTES if route.name not in settled]
    # One cache per door that still has something to ask, so an unasked door never sees the control POST
    # either. `ProbeCache` dedupes its own OPTIONS and GETs across routes on the same door.
    caches = {door: ProbeCache(clients[door]) for door in dict.fromkeys(r.door for r in asked)
              if door in clients}
    controls = {door: await _control(caches[door], probe_model) for door in caches}
    verdicts: dict[str, str] = {}
    signals: dict[str, list[str]] = {}
    for route in asked:
        cache = caches.get(route.door)
        if cache is None:
            verdicts[route.name] = UNMEASURED
            signals[route.name] = ["door_not_probed"]
            continue
        verdict, found = await _verdict(route, cache, controls[route.door], probe_model=probe_model)
        verdicts[route.name] = verdict
        signals[route.name] = found
    return verdicts, signals


async def _control(cache: ProbeCache, probe_model: str | None) -> tuple[int | None, str]:
    """The origin's own answer for a path it cannot know about, as ``(status, text)``.

    Same control path as the #64 embeddings probe, one call per door per cycle, and the **same body** a
    route gets: it is what makes a 404 — or #310's path-quoting 200 — on a matrix route mean "this
    origin answers this way when it routes nothing" instead of "this gateway answers this way".
    """
    return await _empty_post(cache, PROBE_CONTROL_PATH, probe_model)


async def _verdict(
    route: Route, cache: ProbeCache, control: tuple[int | None, str], *, probe_model: str | None
) -> tuple[str, list[str]]:
    """One route's verdict and the signal names that reached it."""
    status, text = await _empty_post(cache, route.path, probe_model)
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
        # this route can produce. Read before the model rules below: a reply that names this route's
        # schema is the engine talking about the path even if it also happens to mention a model.
        return SUPPORTED, [*signals, f"validation_names_{route.required_field}"]
    if _refuses_the_model(text, probe_model) or (status == 404 and _mentions_model(text, probe_model)):
        # A complaint about the model is not an answer about the route: #310 measured LM Studio
        # refusing `/v1/embeddings` with `No models loaded. Please load a model…`, which #197 recorded
        # as undecided and correctly so. The 404 branch keeps #64's embeddings rule loose — a shim
        # that resolves the model first 404s about the model, and that route *exists*, so it must
        # never become a gap.
        return UNMEASURED, [*signals, "reply_blames_model"]
    if status == 404 and control[0] == 404 and not _mentions_model(control[1], probe_model):
        return UNSUPPORTED, [*signals, "route_absent_agreed_by_control"]
    if status == 404:
        return UNMEASURED, [*signals, "404_not_agreed_by_control"]
    if status in VALIDATION_STATUSES:
        # Corroborated pair: the path is routed for POST (405 on OPTIONS means "exists, other method")
        # and it validates. Either alone is a maybe, so neither claims.
        if options == 405:
            return SUPPORTED, [*signals, "corroborated_options_and_validation"]
        return UNMEASURED, [*signals, "validation_unconfirmed"]
    if status == 200 and _rejects_path(text, route.path) and _rejects_the_control(control, probe_model):
        # #310: LM Studio answers a path it does not mount with 200 and quotes that path in the
        # sentence. The control reply has to say the same thing about *its* path — without that, this
        # is the catch-all #197 already refused to read, and a mounted route whose error body happens
        # to name its own path would become a refusal.
        return UNSUPPORTED, [*signals, "self_naming_200_rejection"]
    if status == 200:
        # LM Studio's catch-all answers 200 with an error body. Nothing about this path is proven.
        return UNMEASURED, [*signals, "catch_all_200"]
    return UNMEASURED, [*signals, f"undecidable_{status}"]


async def _empty_post(cache: ProbeCache, path: str, probe_model: str | None) -> tuple[int | None, str]:
    """POST the probe body and report ``(status, raw text)``; status None on a transport failure.

    Raw text rather than parsed JSON: the conclusive claim reads a sentence out of the reply, and the
    engines that produce it do not all answer JSON (the #64 embeddings probe keeps the same rule for the
    same reason). The body carries one model the engine reported loaded, and no generation field, so it
    can neither load nor generate; with nothing resident to name it carries nothing at all (#197's shape).
    """
    return await cache.post_raw(path, probe_body(probe_model))


def _names_required_field(route: Route, text: str) -> bool:
    """True when a validation reply names the field this route's schema demands, as a word.

    Word-boundary matching rather than a substring: `input` must not be matched inside
    `inputs`, and a reply that merely repeats the path back is not evidence. This is the whole
    difference between claiming a route and admitting we cannot tell, so it stays strict.
    """
    return bool(re.search(rf"\b{re.escape(route.required_field)}\b", text.lower()))


# What an engine says when the *model* is the problem, in words rather than as a field name. The probe
# body now names one resident id (#310), so a reply can contain "model" merely by quoting what we
# sent — a FastAPI/Pydantic error echoes the request — and reading that as a model-level refusal would
# turn every conclusive claim back into `unmeasured`, which is the regression this rule exists to
# avoid. A negation beside the word is the difference: `model not found` (Ollama's shim, #64) and
# `No models loaded` (LM Studio, #310) both say the model is the problem; an echoed field name does not.
_MODEL_REFUSAL = re.compile(
    r"\b(?:no|not|unknown|invalid|missing|unsupported|unavailable|cannot|unable|expired|deleted)"
    r"[\w'\" .:/,-]{0,40}?\bmodels?\b"
    r"|\bmodels?\b[\w'\" .:/,-]{0,40}?\b(?:not|no|unknown|invalid|missing|unavailable|unsupported)\b",
    re.IGNORECASE,
)

# The words an engine uses to say "nothing is mounted here" inside a body it returns at 200. Quoting
# the path is only half of #310's rule: a 200 error that names its own path while complaining about
# something else (a bad request, a model) is not a statement about routing.
_REJECTION_MARKERS: tuple[str, ...] = (
    "error", "unexpected", "not found", "no route", "no handler", "no endpoint",
    "not supported", "unsupported", "unknown",
)


def _engine_words(text: str, probe_model: str | None) -> str:
    """The reply with the probe's own vocabulary removed — the id we named, and the field-name form.

    `{"model": "demo-model"}` echoed back is the router's sentence, not the engine's. A plain-language
    `model not found` survives, because its `model` is not followed by the `:`, `,` or `]` that a JSON
    or form field name is.
    """
    lowered = text.lower()
    if probe_model:
        lowered = lowered.replace(probe_model.lower(), " ")
    return re.sub(r"[\"'`]?model[\"'`]?\s*[:=}\],]", " ", lowered)


def _mentions_model(text: str, probe_model: str | None = None) -> bool:
    """True when a reply says something about a *model* rather than quoting our own request back.

    #64's embeddings rule carried over, deliberately loose for the 404 branches: an OpenAI-compatible
    shim that validates `model` first 404s about the model, and that route exists, so a 404 that
    mentions a model must never be read as a gap.
    """
    return "model" in _engine_words(text, probe_model)


def _refuses_the_model(text: str, probe_model: str | None = None) -> bool:
    """True when the reply's complaint is that the model is absent, unknown, invalid or not loaded.

    This is #310's rule: a model problem is not a route verdict, in either direction. It reads a
    negation beside the word so an echoed `model` field cannot silence a conclusive claim.
    """
    return bool(_MODEL_REFUSAL.search(_engine_words(text, probe_model)))


def _rejects_path(text: str, path: str) -> bool:
    """True when a reply states that *this* path is not mounted, quoting the path back (#310)."""
    lowered = text.lower()
    return path.lower() in lowered and any(marker in lowered for marker in _REJECTION_MARKERS)


def _rejects_the_control(control: tuple[int | None, str], probe_model: str | None) -> bool:
    """The corroboration #310's self-naming rule needs: the control path rejects its own path the same way."""
    return (
        control[0] == 200
        and _rejects_path(control[1], PROBE_CONTROL_PATH)
        and not _mentions_model(control[1], probe_model)
    )
