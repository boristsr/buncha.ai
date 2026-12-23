"""Engine-adapter registry — Seam A of docs/extensibility.md §6 (#192).

One file per engine family in this package. Each family self-registers an adapter carrying
the engine-specific knowledge that used to be hand-ordered ``if`` chains inside
``engine_fingerprint`` / ``engine_enrich`` / ``engine_state``:

* ``detect``     — the family's native probe(s) (#87 fingerprinting) yielding a ``Match``.
* ``enrich``     — the native read for context length + capabilities (#84, #85), plus the chat
  template's own capabilities for the two families that serve ``/props`` (#501); optional.
* ``load_state`` — the native load-state publish (#103 Tier 1); optional.
* ``owned_by``   — the ``/v1/models`` hint the family answers in, plus its position in the
  hint phase.

``fingerprint_engine``, ``enrich_models`` and ``load_state_map`` iterate the registry instead
of branching on engine names, so adding an engine family is one new module and the core
loops are never edited. Which families enrich or publish state is *derived* from which
adapters define those hooks — no hand-maintained sets (the §4.2 friction this seam removes).

Adapters are stateless and one instance per class is created at registration. The
per-cycle ``ProbeCache`` dedupes native GETs across adapters: it reproduces today's
combined ``/health`` probe (Strata / oMLX read the same response) with no extra HTTP calls,
and the previous probe chain is reproduced exactly through ``priority`` ordering.

``route_knowledge`` is the third kind of family knowledge (#329): what the router *ships*
about which routed surfaces the family mounts, per measured version band, so discovery can
settle those surfaces without dialing them. It is stated per family, never defaulted — a
family that ships nothing says so with a reason, which is what stops a new adapter module
from inheriting silence (#329's scope 7).
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import ClassVar

import httpx

from ...models import EngineType
from ..body_limit import read_bounded

# Normalized capability vocabulary surfaced to agents (#85, #64). Lives here so adapters and
# their callers share one definition; engine_enrich re-exports it for existing callers.
# `structured_output` has no producing adapter yet: no bundled engine reports it on an endpoint we
# read, so an absent key means "unknown" (#64's eligibility policy ranks such a candidate last
# rather than excluding it) and the fact comes from the overlay's declared tags. The fold below
# exists so an engine that *does* spell it lands on this key instead of being dropped.
# `systemone` and `decisions` (#913) are the same case in stronger form: a decision head is a property
# of the checkpoint and of how the engine was launched, and no endpoint the router reads reports it, so
# these two keys exist for the operator's declared tags alone. They are two keys rather than one because
# the two doors are two doors — a deployment can mount either shape without the other, and a refusal that
# named a capability the caller never mentioned would send them looking in the wrong place.
CAP_KEYS = ("tools", "vision", "audio", "embedding", "reasoning", "structured_output",
            "systemone", "decisions")

# Normalized engine load state (#103 Tier 1). Lives here so adapters and warmth's proxy
# (engine_state) share one definition; engine_state re-exports it for existing callers.
LOADED = "loaded"
LOADING = "loading"
NOT_LOADED = "not-loaded"


@dataclass(frozen=True)
class Match:
    """An adapter's claim on the endpoint, carrying the engine version when the probe had one."""

    version: str | None = None


# --------------------------------------------------------------------------- shipped route knowledge (#329)
# What the router knows about an engine family *before* asking it anything. This is curated data, not
# a learning mechanism: the maintainer's instruction on 2026-11-04 was that identifying a build already
# answers most of #197's battery, so the battery should dial only what is left. The three rules the data
# obeys, each of which is a test in `tests/test_route_knowledge.py`:
#
# * a band is scoped to the versions it was **measured at**, never to "everything up to" one — an engine
#   newer than every band matches nothing and keeps its full battery (#329's scope 4, and the fail-open
#   direction #330's routing authority depends on, because a wrong `unsupported` removes a working host);
# * a claim states the machine, version and date it came from, so a shipped verdict is auditable rather
#   than folklore;
# * every routed surface appears in every band, with ``None`` where nothing was measured, so adding a
#   route to the registry cannot slip past the table (#329's scope 7).
#
# Verdicts are spelled as *mounted / not mounted* rather than as ``supported`` / ``unsupported``: this
# package cannot import ``proxy.route_matrix`` (the matrix imports these adapters, so the dependency runs
# the other way), and a second vocabulary spelled slightly differently here would drift from the one the
# card, the payload and routing read.
def version_parts(value: str | None) -> tuple[int, ...] | None:
    """A version string as dotted integer parts for band comparison; None when it is not one.

    Deliberately strict: `0.7.2` reads as ``(0, 7, 2)`` and `0.7.2.post1`, `0.7.2rc1` and `0.7.2+cu124`
    read as None. A suffixed build is a build nobody measured, and the direction that is safe to get
    wrong is the one that spends a few extra probes rather than the one that assumes a route away.
    None is also what an engine that publishes no version gives — LM Studio, #358 — and it matches no
    band, because an assumption has to be scoped to something.
    """
    if not value:
        return None
    text = value.strip()
    if not re.fullmatch(r"\d+(?:\.\d+)*", text):
        return None
    return tuple(int(part) for part in text.split("."))


def _aligned(left: tuple[int, ...], right: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Two version tuples padded to equal length, so `(0, 7)` and `(0, 7, 0)` compare as equal.

    Engines disagree about whether to write a trailing `.0`; a band must not miss a build over a digit
    nobody meant. Padding on the right only, because an omitted part means "the first of that series".
    """
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)), right + (0,) * (width - len(right))


@dataclass(frozen=True)
class RouteClaim:
    """One routed surface at one version: whether the family mounts it, and the sentence saying so.

    ``proof`` is stored as the route's evidence, so the card's tooltip answers "how do you know?" for a
    shipped verdict exactly as it does for a probed one (#140's discipline) — and it is what an operator
    re-checks when a verdict turns out to be wrong about their machine.
    """

    mounted: bool
    proof: str


@dataclass(frozen=True)
class KnownBand:
    """What a family mounts across one inclusive range of its versions.

    The bands this router ships are exact — ``since == until`` — because that is the only claim the
    fleet can support: each one came from a battery run against one build. A range would be a claim
    about every build between two measured ones, which is the shape #330 refuses to let cost a machine
    its traffic. The range form exists so a band measured across several builds can be written later
    without changing the matching code.

    ``routes`` must carry every name in the matrix's registry; ``None`` means "not measured here", which
    leaves that surface to the battery rather than making it a silent refusal.
    """

    since: str
    until: str
    routes: Mapping[str, RouteClaim | None]
    evidence: tuple[str, ...] = ()

    def covers(self, version: str | None) -> bool:
        """True when this band was measured at the engine's version; False for anything it has not seen.

        A version the parser refuses, a band whose bounds the parser refuses, and a version outside the
        range all answer False: the table contributes nothing rather than guessing (#329's scope 4).
        """
        parts = version_parts(version)
        low, high = version_parts(self.since), version_parts(self.until)
        if parts is None or low is None or high is None:
            return False
        measured, floor = _aligned(parts, low)
        at_ceiling, ceiling = _aligned(parts, high)
        return floor <= measured and at_ceiling <= ceiling

    def settled(self) -> dict[str, RouteClaim]:
        """The surfaces this band actually answers, with ``None`` entries left out."""
        return {name: claim for name, claim in self.routes.items() if claim is not None}


@dataclass(frozen=True)
class RouteKnowledge:
    """A family's shipped position: the bands it has measured, or why it has shipped none.

    ``reason`` is required when there are no bands, and the completeness test asserts it. It is not
    decoration: "LM Studio publishes no version, so a band cannot be scoped to one" (#358) and "its
    embeddings route is a launch flag, which is a fact about a deployment and never about a family"
    (#329's scope 5) are different reasons, and the next person has to be able to tell them apart
    without re-deriving either.
    """

    bands: tuple[KnownBand, ...] = ()
    reason: str | None = None


@dataclass(frozen=True)
class InferredModels:
    """The model ids a family can name for its engine, and the sentence saying where they came from.

    #523's shape: an engine that refuses ``GET /v1/models`` has nothing to route, because that response
    is the router's only source of model rows. A family may supply the ids from the endpoint the engine
    *does* answer instead — but the record must carry which of the two happened, because a row the engine
    listed and a row the router inferred are not the same claim about someone's machine. ``evidence`` is
    stored alongside the rows and shown to the operator for exactly that reason.
    """

    models: tuple[str, ...]
    evidence: str


class ProbeCache:
    """Lazy per-detection-cycle probe cache shared by every adapter.

    Each native GET (and OPTIONS) path is fetched at most once per fingerprint cycle — which
    is what the hand-written chain effectively did for the combined ``/health`` probe (Strata
    and oMLX read the same body) and now guarantees for every shared path (e.g. the router
    gate's and oMLX's ``/openapi.json`` reads). POSTs are never cached: the Ollama
    ``/api/show`` fan-out posts a distinct body per model.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._responses: dict[str, httpx.Response | None] = {}
        self._options: dict[str, int | None] = {}

    async def response(self, path: str) -> httpx.Response | None:
        """GET once per cycle, returning the raw response at any status (the #139 gate
        probes read 401/403/503 envelopes); None when the engine is unreachable.

        Capped while reading (#949): an engine answering more than `max_response_body_bytes` to a probe
        path raises `AnswerBufferOverflow`, which this arm already reads as "no answer" — the router must
        not hold somebody's 400 MB reply just because it asked politely.
        """
        if path not in self._responses:
            try:
                self._responses[path] = await read_bounded(self._client, "GET", path)
            except Exception:  # transport offline / engine unreachable / tunnel closed / answer too large
                self._responses[path] = None
        return self._responses[path]

    async def json(self, path: str):
        """GET a path and parse JSON; None if it is not 200 or not JSON (a web UI returning
        HTML for an unknown path must not be mistaken for a native endpoint)."""
        resp = await self.response(path)
        if resp is None or resp.status_code != 200:
            return None
        if "json" not in resp.headers.get("content-type", ""):
            return None
        try:
            return resp.json()
        except Exception:
            return None

    async def text(self, path: str) -> str | None:
        """GET a path and return its body as text on HTTP 200; None otherwise (the
        Prometheus ``/metrics`` scan reads raw text, whatever the content type says)."""
        resp = await self.response(path)
        if resp is None or resp.status_code != 200:
            return None
        try:
            return resp.text
        except Exception:
            return None

    async def post_json(self, path: str, body: dict):
        """POST a JSON body and parse the JSON response; None on any error or non-JSON."""
        status, parsed = await self.post_json_status(path, body)
        return parsed if status == 200 else None

    async def post_json_status(self, path: str, body: dict) -> tuple[int | None, object]:
        """POST a JSON body and report ``(status_code, parsed JSON body or None)``; the status
        code carries the verdict while the body is parsed only when it is JSON at all. Never
        cached — POST bodies differ per call (the Ollama /api/show fan-out, one-shot protocol
        probes). status None means the transport failed, or the answer was over #266's cap (#949):
        an engine that replies 400 MB to a probe has not given the router a verdict.
        """
        try:
            resp = await read_bounded(self._client, "POST", path, json=body)
        except Exception:  # transport offline / engine unreachable / tunnel closed / answer too large
            return None, None
        parsed: object = None
        if "json" in resp.headers.get("content-type", ""):
            try:
                parsed = resp.json()
            except Exception:
                parsed = None
        return resp.status_code, parsed

    async def options(self, path: str) -> int | None:
        """OPTIONS a path at most once per cycle and return its status code; None when the
        engine is unreachable. The status *is* the answer: 405 means the path is routed for
        another method, 404 that nothing listens at it (#192 protocol probes)."""
        if path not in self._options:
            try:
                self._options[path] = (await read_bounded(self._client, "OPTIONS", path)).status_code
            except Exception:  # transport offline / engine unreachable / tunnel closed / answer too large
                self._options[path] = None
        return self._options[path]

    async def post_raw(self, path: str, body: dict) -> tuple[int | None, str]:
        """POST a JSON body and report ``(status_code, raw text)``; status None when the transport
        failed. Raw text rather than parsed JSON: a probe that reads a *sentence* out of a reply must
        not depend on the engine answering JSON at all (#197's feature battery claims a route on the
        field name its schema demands, and not every engine wraps that in JSON). Never cached — every
        probe body is one-shot. An answer over #266's cap counts as no answer at all, the same as a
        transport failure (#949).
        """
        try:
            resp = await read_bounded(self._client, "POST", path, json=body)
        except Exception:  # transport offline / engine unreachable / tunnel closed / answer too large
            return None, ""
        return resp.status_code, resp.text


class EngineAdapter:
    """Engine-family knowledge: detection, and the optional native reads.

    ``priority`` places the adapter in the detection chain. The bundled priorities reproduce
    the old hand-written probe order exactly (Ollama ``/api/version`` first, then LM Studio
    ``/api/v0/models``, then the combined ``/health`` Strata/oMLX claims, then llama.cpp
    ``/props``, then the ``/metrics`` text claims with Strata's ``strata:*`` namespace
    before vLLM's).

    ``owned_by`` + ``fallback_priority`` cover the ``/v1/models`` hint phase, which runs
    only after every native probe chain has been tried — the old chain's tail order was
    vllm, ollama, llama.cpp, omlx, so the fallback priorities reproduce that.
    """

    engine: ClassVar[EngineType]
    priority: ClassVar[int]
    fallback_priority: ClassVar[int] = 0
    owned_by: ClassVar[tuple[str, ...]] = ()
    # True when enrichment fans out one request per model, so discovery bounds the fan-out
    # to the models it has not cached yet instead of the full advertised set (Ollama /api/show).
    enrich_fanout: ClassVar[bool] = False
    # True for the families the maintainer ruled hold a **residency fact** the router has to infer
    # itself (#375's answer, comment 13394): "the model this machine last served is resident until
    # something else loaded". #333's swap guard and #478's lease both bind only where a load requires
    # eviction, so a family that cannot be asked what it holds is a family whose thrash cannot be
    # bounded — which is how `7600` booked a 5th swap inside a window capped at 4 (#366). The flag is
    # stated per family, like `route_knowledge`: `False` is a statement that nothing may be inferred,
    # and it is the conservative side #333's scope 4 asks for (a guard that imagines a resident model
    # can refuse a load that evicts nothing).
    infers_residency: ClassVar[bool] = False
    # What this router ships about this family's routed surfaces (#329). ``None`` means the family has
    # not stated a position at all — which is not the same as stating that nothing is known, and
    # `tests/test_route_knowledge.py` fails an adapter that leaves it unset. A family that knows nothing
    # says so with `RouteKnowledge(reason=...)`.
    route_knowledge: ClassVar[RouteKnowledge | None] = None
    # Whether this family's streamed answer may be handed to a caller that asked for a non-streamed one
    # (#434, ruling 23215): True only where a probe has measured that the family's `stream: true` answer
    # reassembles into the body the engine would have sent, carrying the same `usage` numbers the ledger
    # prices from. False is the **unprobed** statement and the default — a family nobody has measured must
    # not reach the mechanism by default, which is where the ruling expects its edge cases to live. A
    # family that turns it on states the machine, version and date that earned it in
    # `stream_to_upstream_evidence`, the same discipline `route_knowledge` holds its bands to (#329): a
    # shipped verdict that cannot be audited is folklore, and the gate here is a measurement, not a guess.
    # `scripts/loadtest/streamprobe.py` is the measurement, and it prints the sentence this field holds.
    stream_to_upstream_default: ClassVar[bool] = False
    stream_to_upstream_evidence: ClassVar[str | None] = None
    # True where this family answers a streamed request with its **first token before prefill has
    # finished** (#620's ruling 23071, question 2). Such a `ttft_ms` is a first-token time — real, and
    # worth publishing as one — but it is not the interval the prompt's computation took, so a rate built
    # on it is not a prefill speed. #620 measured that on three Strata hosts the first token does not move
    # with the prompt at all (`box-anon` correlation -0.165 across 97 streamed rows the engine said it
    # computed in full: 7,765 ms of first token on a 2k-token prompt, 681 ms on a 128k one), and that
    # non-Strata hosts do behave like a prefill clock (`box-anon` correlation 0.922). The statement is per family
    # and it is a measurement, like `route_knowledge` and `stream_to_upstream_evidence`: `True` says this
    # family's first token failed the prompt-vs-TTFT test on a named machine, and the surfaces that price
    # prefill report the figure as unavailable there rather than publishing it with a footnote.
    stamps_first_token_before_prefill: ClassVar[bool] = False

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        """Claim the endpoint with this family's native probes; None defers to the next adapter."""
        return None

    async def fallback(self, probe: ProbeCache, owned: set) -> Match | None:
        """Claim from the ``/v1/models`` ``owned_by`` hints, after every native probe phase."""
        if any(hint in owned for hint in self.owned_by):
            return Match()
        return None

    async def enrich(self, probe: ProbeCache, model_ids: list[str]) -> dict[str, dict] | None:
        """Native read yielding ``{model_id: {context_length, capabilities[, template_caps][, state]}}``;
        None when the family publishes nothing beyond the OpenAI list.

        ``template_caps`` is the engine's own ``chat_template_caps`` object, normalized by
        :func:`normalize_template_caps`: what the *chat template* accepts, which the boolean
        ``capabilities`` floor has no shape for. :func:`read_template_caps` scopes it to the model the
        engine's props describe. #501 takes the read; storing it is #502's half, so discovery carries
        it and does not yet persist it.
        """
        return None

    async def load_state(
        self, probe: ProbeCache, advertised: Callable[[], Awaitable[list[str]]]
    ) -> dict[str, str] | None:
        """Native ``{model_id: loaded|loading|not-loaded}`` for admission decisions (#103).

        ``advertised`` reads the DB's advertised model set lazily: adapters whose native
        endpoint covers everything themselves (LM Studio) never pay for the query; adapters
        that diff against the advertised set (Ollama) await it.
        """
        return None

    async def infer_models(self, probe: ProbeCache) -> InferredModels | None:
        """Ids this family can name when its engine refused ``GET /v1/models`` (#523).

        Called only on a cycle where that route refused — an engine that answered keeps its own list,
        which always outranks anything the router can say about it. Two legitimate answers live here:
        read the ids off an endpoint the engine does publish (the Parakeet ASR shim names them on
        ``/health``), or state the one entry this family ships and nothing else (Kokoro's single weight
        set). Return None to say the family cannot name anything, which leaves the cycle refusing the
        server as it did before this hook existed.

        The read must not generate inference: a probe on the family's own native endpoint, through the
        cycle's shared ``ProbeCache``, so it costs a GET the fingerprint chain may already have made.
        """
        return None


_REGISTRY: list[EngineAdapter] = []


def register(cls: type[EngineAdapter]) -> type[EngineAdapter]:
    """Class decorator: instantiate the adapter once and append it to the registry."""
    _REGISTRY.append(cls())
    return cls


def unregister(adapter: EngineAdapter) -> None:
    """Remove an adapter from the registry.

    Bundled families live in their modules and are never unregistered in production; this
    exists so tests can register a synthetic family to prove the chains are registry-driven
    and take it back out afterwards.
    """
    _REGISTRY.remove(adapter)


def detection_adapters() -> list[EngineAdapter]:
    """Adapters in detection order (most distinctive native probe first)."""
    return sorted(_REGISTRY, key=lambda a: a.priority)


def fallback_adapters() -> list[EngineAdapter]:
    """Adapters with an ``owned_by`` hint, in hint-phase order."""
    return sorted((a for a in _REGISTRY if a.owned_by), key=lambda a: (a.fallback_priority, a.priority))


def adapter_for(engine_value: str | None) -> EngineAdapter | None:
    """The adapter owning a stored ``Server.engine_type`` value. When a family registers a
    secondary claim (Strata's metrics-only fallback), the primary adapter wins: it has the
    lower priority, and it is the instance carrying ``enrich`` / ``load_state``."""
    if not engine_value:
        return None
    for adapter in detection_adapters():
        if adapter.engine.value == engine_value:
            return adapter
    return None


def _overrides(adapter: EngineAdapter, hook: str) -> bool:
    return getattr(type(adapter), hook) is not getattr(EngineAdapter, hook)


def enriches(adapter: EngineAdapter) -> bool:
    """True when the adapter defines ``enrich`` — the fact ``_ENRICH_ENGINES`` used to hand-maintain."""
    return _overrides(adapter, "enrich")


def publishes_state(adapter: EngineAdapter) -> bool:
    """True when the adapter defines ``load_state`` (the fact ``_ENGINES_WITH_STATE`` hand-maintained)."""
    return _overrides(adapter, "load_state")


def state_adapter_for(engine_value: str | None) -> EngineAdapter | None:
    """The adapter for a stored engine value, only when it publishes load state."""
    adapter = adapter_for(engine_value)
    return adapter if adapter is not None and publishes_state(adapter) else None


def enrichable_engines() -> set[str]:
    """Engine values whose adapter defines ``enrich`` — derived, never a hand-maintained set."""
    return {a.engine.value for a in _REGISTRY if enriches(a)}


def state_engines() -> set[str]:
    """Engine values whose adapter defines ``load_state``."""
    return {a.engine.value for a in _REGISTRY if publishes_state(a)}


def supplies_models(adapter: EngineAdapter) -> bool:
    """True when the adapter defines ``infer_models`` — the #523 hook, derived the same way."""
    return _overrides(adapter, "infer_models")


def model_supplying_engines() -> set[str]:
    """Engine values whose adapter can name models without ``GET /v1/models`` (#523).

    The set is small on purpose, and the completeness test asserts it: supplying an id is the one act
    in discovery that creates a model the engine did not list, so which families may do it has to be a
    stated position rather than something a reader infers from the registry.
    """
    return {a.engine.value for a in _REGISTRY if supplies_models(a)}


def infers_last_served_residency(adapter: EngineAdapter) -> bool:
    """True when this family's last-served model is a residency fact for this router (#375).

    A stated flag rather than a derived hook: unlike ``enrich`` / ``load_state`` there is no method to
    override here, because the inference is not a read of the engine — it is what the router concludes
    about an engine it cannot ask. So the flag is per-family data, and a family that states nothing
    (no adapter at all, which is every hosted OpenAI-compatible endpoint) infers nothing.
    """
    return bool(getattr(type(adapter), "infers_residency", False))


def infers_residency_for(engine_value: str | None) -> bool:
    """Whether residency may be inferred for a stored ``Server.engine_type`` (#375).

    None — a server nobody fingerprinted — infers nothing, which keeps an unmeasured engine on the
    conservative path the ruling assigned to vLLM and hosted endpoints rather than making detection
    a precondition for the guard to work.
    """
    adapter = adapter_for(engine_value)
    return adapter is not None and infers_last_served_residency(adapter)


def residency_inferring_engines() -> set[str]:
    """Engine values whose adapter states the #375 inference — derived, never hand-maintained."""
    return {a.engine.value for a in _REGISTRY if infers_last_served_residency(a)}


def first_token_is_prefill_clock(adapter: EngineAdapter) -> bool:
    """True when this family's `ttft_ms` bounds the prompt's computation (#620's ruling 23071).

    The inverse of a stated flag, because the statement #620's measurement supports is a negative one:
    "this family answers with its first token before prefill completes". A family that states nothing is
    not a family that failed a measurement, so it keeps the clock — see :func:`prefill_clock_for` for why
    absence of a statement must not remove a published figure.
    """
    return not bool(getattr(type(adapter), "stamps_first_token_before_prefill", False))


def prefill_clock_for(engine_value: str | None) -> bool:
    """Whether a stored ``Server.engine_type`` gives a prefill clock, i.e. whether a prefill rate built
    from its rows answers the question its name asks (#620).

    ``None`` — a server nobody fingerprinted, which is every hosted OpenAI-compatible endpoint — keeps
    the clock. The ruling withdraws the instrument where the first token was **measured** to arrive early,
    and an unmeasured engine is not a failed one: refusing on absence would take `prefill_tps` from every
    hosted machine on a statement the ticket does not make, which is the opposite of the ruling's reason
    (an instrument that answers a different question says so, not an instrument nobody has read).
    """
    adapter = adapter_for(engine_value)
    return adapter is None or first_token_is_prefill_clock(adapter)


def prefill_clockless_engines() -> set[str]:
    """Engine values that have stated their first token is not a prefill clock — derived, never a
    hand-maintained list, so a family cannot opt out in prose while the arithmetic still prices it."""
    return {a.engine.value for a in _REGISTRY if not first_token_is_prefill_clock(a)}


def states_knowledge(adapter: EngineAdapter) -> bool:
    """True when the family has stated a route-knowledge position (#329's completeness guard).

    Identity comparison, like the two above: an empty ``RouteKnowledge`` is a statement that nothing
    ships, while ``None`` is the absence of any statement, and the guard is only worth having if it can
    tell those apart.
    """
    return adapter.route_knowledge is not None


def knowledgeable_engines() -> set[str]:
    """Engine values whose adapter has stated a position — derived, never a hand-maintained list.

    A family with two claims (Strata's metrics-only fallback) appears once, because the statement lives
    on the primary adapter that :func:`adapter_for` resolves to.
    """
    return {a.engine.value for a in _REGISTRY if states_knowledge(a)}


def family_knowledge(engine_value: str | None) -> RouteKnowledge | None:
    """What the router ships about a family, read through the adapter that owns it (#329).

    ``None`` means the family has not stated a position, which the completeness test treats as a
    failure rather than as "nothing known".
    """
    adapter = adapter_for(engine_value)
    return None if adapter is None else adapter.route_knowledge


def routes_known_at(engine_value: str | None, version: str | None) -> KnownBand | None:
    """The shipped band covering this family at this version; None when nothing applies.

    Unknown family, no stated position, no readable version, and a version past every band all answer
    None, and the caller then asks the engine everything (#329's scope 4). That is the only direction it
    is safe to get wrong: an extra probe costs a request, a stale refusal costs a working host its
    traffic (#64's rule that a wrong ``unsupported`` is never worth guessing at).
    """
    knowledge = family_knowledge(engine_value)
    if knowledge is None:
        return None
    for band in knowledge.bands:
        if band.covers(version):
            return band
    return None


async def openapi_version(probe: ProbeCache) -> str | None:
    """Some OpenAI-compatible servers (oMLX) publish their engine version only in the FastAPI
    schema they serve: ``/openapi.json`` → ``info.version``. Returns None when absent."""
    openapi = await probe.json("/openapi.json")
    if isinstance(openapi, dict):
        info = openapi.get("info")
        if isinstance(info, dict) and info.get("version") is not None:
            return str(info["version"])
    return None


def _map_cap(name: str) -> str | None:
    """Map an engine's varied capability spelling onto the normalized vocabulary."""
    name = name.strip().lower()
    if name in ("tools", "tool_calling", "tool-calling", "function_calling", "functions", "tool_use"):
        return "tools"
    if name in ("vision", "images", "image", "image_input", "mmproj", "multimodal", "is_multimodal"):
        return "vision"
    if name == "audio":
        return "audio"
    if name in ("embedding", "embeddings", "embed"):
        return "embedding"
    if name in ("reasoning", "thinking"):
        return "reasoning"
    # Structured output is what a `response_format`/`json_schema` request needs (#64). Nothing the
    # router reads reports it today, so this flag normally comes from the operator's declared
    # overlay; the spellings below are the ones engines in this space use when they do publish it.
    if name in (
        "structured_output", "structured_outputs", "structured-output",
        "supports_structured_output", "json_schema", "json_schema_output", "json_mode", "grammar",
    ):
        return "structured_output"
    return None


def normalize_capabilities(raw) -> dict[str, bool]:
    """Normalize an engine's capability representation (list of names or {name: bool}) to
    ``{flag: bool}``. Unrecognized names are dropped; a reported False is preserved."""
    caps: dict[str, bool] = {}
    if isinstance(raw, dict):
        for key, val in raw.items():
            flag = _map_cap(str(key))
            if flag and isinstance(val, bool):
                caps[flag] = val
    elif isinstance(raw, list):
        lowered = {str(x).strip().lower() for x in raw}
        for name in lowered:
            flag = _map_cap(name)
            if flag:
                caps[flag] = True
    return caps


# --------------------------------------------------------------------------- chat-template capabilities (#501)
# The one object an inference engine answers with what a *chat template* accepts — as opposed to what a
# server was started with, which is the fact `capabilities_json` carries for llama.cpp's embeddings flag
# (#329's scope 5). llama.cpp serves it at `/props` as `chat_template_caps`; Strata serves the same names
# from its own template probe (measured on `apoc`, Strata 0.1.65, 2026-11-27: five booleans, no levels).
#
# Since llama.cpp 2026-10-27 (#31271) the object also answers "which thinking levels does this model
# take": `reasoning_effort_levels`, produced by rendering one user turn per candidate level and keeping
# the candidates that render distinctly (`common/jinja/caps.cpp`), ordered lowest to highest, with
# `reasoning_effort_rejected` naming the candidates the template raises on. Nothing in this fleet answers
# that half today, and no engine can report a *scalar* effort even when its template takes one —
# Inkling-2's template maps level names onto a float in [0.0, 0.99], and the probe reports the names only.
#
# The keys below are the engine's own spellings, kept verbatim. Inventing a router vocabulary here would
# be a third name for one fact: #502 decides what the router calls it once it is stored, and #503 emits
# it to clients in the spelling the engine accepts. Anything unrecognized is dropped, exactly as
# `normalize_capabilities` drops it, and an absent key means "the engine did not answer" — never "the
# engine refused".
TEMPLATE_CAP_FLAGS = (
    "supports_reasoning_effort",      # the template reads a reasoning_effort variable at all
    "supports_preserve_reasoning",    # prior thinking may be replayed into the prompt
    "supports_tools",
    "supports_tool_calls",
    "supports_parallel_tool_calls",
    "supports_system_role",
)

# The two list-valued keys, kept as the engine ordered them: `reasoning_effort_levels` is the menu, and
# `reasoning_effort_rejected` is the evidence behind it — a level the template raises on rather than
# ignores, which is why "the effort did not apply" and "the effort is refused" are different verdicts.
TEMPLATE_CAP_LEVEL_KEYS = ("reasoning_effort_levels", "reasoning_effort_rejected")


def normalize_template_caps(raw) -> dict[str, object]:
    """Normalize an engine's ``chat_template_caps`` to ``{key: bool | list[str]}``.

    Tolerant on purpose: engines put different things in this object, a build that adds a key must not
    make the read fail, and a key the router does not recognize is not a fact the router can act on.
    Level lists keep the engine's order because the order *is* the answer (llama.cpp sorts lowest →
    highest, and levels that render identically are aliases collapsed to the highest name).

    An empty ``reasoning_effort_levels`` is an answer only when ``supports_reasoning_effort`` is true:
    a template that never reads the variable is not probed at all, so its empty list means "not asked"
    rather than "no level works".
    """
    caps: dict[str, object] = {}
    if not isinstance(raw, dict):
        return caps
    for key in TEMPLATE_CAP_FLAGS:
        value = raw.get(key)
        if isinstance(value, bool):
            caps[key] = value
    for key in TEMPLATE_CAP_LEVEL_KEYS:
        value = raw.get(key)
        if isinstance(value, list):
            names: list[str] = []
            for item in value:
                if isinstance(item, str) and item.strip() and item.strip() not in names:
                    names.append(item.strip())
            caps[key] = names
    return caps


async def read_template_caps(probe: ProbeCache, model_ids: list[str]) -> dict[str, dict]:
    """``/props`` ``chat_template_caps``, keyed to the model those props actually describe.

    Both families that serve this object serve it for the model they have **loaded**: llama.cpp's
    ``/props`` describes the one model in its slot, and Strata answers ``model not found`` for a model it
    does not have and names the loaded one when asked for none. A template's levels are a wrong answer for
    a model that renders with a different template, so the caps are attached only where the engine can be
    pinned to one model: its props' ``model_alias``, else — the alias absent or naming something else, on
    a host advertising more than one model — the model its ``/health`` reports loaded. A host advertising
    one model is answered by that model, since its props can only be describing it. Nothing that names an
    advertised id yields ``{}`` — the same rule every other native read follows, where learning nothing
    leaves the stored fact alone.
    """
    wanted = [str(mid) for mid in model_ids]
    if not wanted:
        return {}
    props = await probe.json("/props")
    caps = normalize_template_caps(props.get("chat_template_caps") if isinstance(props, dict) else None)
    if not caps:
        return {}

    alias = props.get("model_alias") if isinstance(props, dict) else None
    if isinstance(alias, str) and alias.strip() in wanted:
        return {alias.strip(): caps}

    # No alias, or an alias that is a display name rather than the advertised id. A single-model host
    # has nothing else to name: the props describe the only model it advertises. A multi-model host has to
    # be asked which one it holds — `/health` is a cached path, and a multi-model host whose props name
    # nothing is the rare case, so this is at most one extra GET per cycle rather than a wrong answer.
    if len(wanted) == 1:
        return {wanted[0]: caps}
    health = await probe.json("/health")
    loaded = health.get("model") if isinstance(health, dict) else None
    if isinstance(loaded, str) and loaded.strip() in wanted:
        return {loaded.strip(): caps}
    return {}

