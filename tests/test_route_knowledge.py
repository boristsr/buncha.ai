"""The support matrix the router **ships** (#329): what an engine family mounts, at each version band that
has actually been measured, applied the moment a server is fingerprinted as that family and version.

#197's battery asks eleven inference-free pairs per fingerprint cycle. Much of that is answered by the
identification itself — an oMLX 0.7.2 build does not change which routes it mounts between the battery
running and the battery not running — so the router carries those answers and dials only the rest. Six
things these tests pin:

* **a band is scoped to the version it was measured at** (`0.7.2`, never "up to 0.7.2"). Anything else — a
  newer build, a suffixed build, no version at all — matches nothing and keeps its full battery. That is the
  only direction safe to get wrong: an extra probe costs a request, a stale refusal costs a working host its
  traffic (#64's rule).
* **only measured facts ship.** Every band names the host, version and date it came from, and a surface the
  battery could not decide stays unset rather than becoming a silent refusal. What one machine's battery
  proved is not yet a claim about the family: Strata's seven unkeyed `404`s stay the battery's until the
  maintainer says the band may carry them (#359).
* **every family states a position.** A family that ships nothing says so with a reason, so a new adapter
  module cannot inherit silence; and every band covers every route in the registry, so widening the registry
  cannot slip past the table.
* **the saving is real.** A fingerprint cycle on a fully answered family spends no route `OPTIONS`, no route
  `POST` and no control `POST` for the surfaces its band measured, while *Refresh models* still asks the engine
  everything. #913's two decision doors are in the registry and in no band, so they are the two surfaces every
  shipped-band cycle still dials: a band carries measurements, not guesses.
* **precedence.** The engine's own recorded answer outranks the table, the table fills only what nobody has
  ever answered here, and a route neither settled gets no row.
* **the authority.** A shipped verdict rules its host out of candidacy exactly as an engine's own refusal
  does (**#330**), so these tests also hold the two directions that keep that from moving traffic on a
  guess: an unknown version settles nothing, and a `native-read` inference rules out nothing (#317's tier
  rule, kept). Every verdict still says who decided it, wherever an operator or an agent reads it.
"""
from __future__ import annotations

import asyncio
import json
import re

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlmodel import select
from structlog.testing import capture_logs

import test_route_matrix as rm
from buncha_ai.db import get_session_factory
from buncha_ai.models import EngineType, RouteVerdict, Server
from buncha_ai.proxy.engines import (
    KnownBand,
    RouteKnowledge,
    adapter_for,
    detection_adapters,
    family_knowledge,
    knowledgeable_engines,
    routes_known_at,
    version_parts,
)
from buncha_ai.proxy.protocols import ANTHROPIC, OPENAI, PROBE_CONTROL_PATH
from buncha_ai.proxy.route_matrix import (
    ROUTE_NAMES,
    ROUTES,
    SOURCE_KNOWN_BY_VERSION,
    SOURCE_ORIGIN_ANSWER,
    SUPPORTED,
    UNSUPPORTED,
    detect_routes,
    load_matrix,
    matrix_authenticated,
    matrix_source_map,
    matrix_view,
    probed_rows,
    route_absence_source,
    route_proven_absent,
    store_matrix,
    stored_matrix,
)

# The route registry keyed the way these tests want it: `ROUTE_BY_PATH` goes path -> route (#197's
# dispatch reads a path), and here the question is always "what does route X cost".
PATH_OF = {route.name: route.path for route in ROUTES}

# Any ISO-style date stamps a measurement. Hardcoding the date one band was measured at would make
# this guard expire on the next measurement rather than guard anything, which is how #523's two
# audio bands (measured 2026-11-29) were meant to pass it.
_MEASURED_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")

# What `box-d-omlx` answered on 2026-11-03, keyed: a second witness beside the band under test, so the
# router's shipped claim and the measurement it rests on are asserted separately and have to agree.
MEASURED_OMLX_0_7_2 = {
    "completions": SUPPORTED,
    "responses": SUPPORTED,
    "embeddings": SUPPORTED,
    "images": UNSUPPORTED,
    "audio_speech": SUPPORTED,
    "audio_transcriptions": SUPPORTED,
    "audio_translations": UNSUPPORTED,
    "moderations": UNSUPPORTED,
    "count_tokens": SUPPORTED,
}
# What `box-b` answered on 2026-11-03 **without an engine key**: two positive answers, each
# from its route's own validation sentence, and seven agreeing `404`s. #319 makes those refusals true of
# *that* origin, which is not the same claim as "Strata 0.1.45 routes nothing there", so only the two
# positives ship.
MEASURED_STRATA_0_1_45 = {"responses": SUPPORTED, "count_tokens": SUPPORTED}
# #913's two decision doors. They are in #197's registry and in no shipped band, because every band here was
# measured before either door was dialled (#329's scope 3: only what a battery proved ships). The mock origins
# below 404 them with the control path agreeing, which is what a server that never mounted them answers, so
# every test that counts a cycle states these two explicitly rather than folding them into a band's nine.
DECISION_DOORS = ("systemone", "decisions")
DOORS_FROM_ORIGIN = dict.fromkeys(DECISION_DOORS, UNSUPPORTED)

# #64's door-capability probe posts the embeddings route and the control path on the OpenAI door. Those two
# requests belong to the capability overlay, not to #197's battery, so they survive #329's saving and every
# request count below states them explicitly rather than pretending they are not there.
CAPABILITY_PROBE = {
    f"POST {PATH_OF['embeddings']}": 1,
    f"POST {PROBE_CONTROL_PATH}": 1,
}


# --------------------------------------------------------------------------- what ships, for which versions
def test_every_fingerprintable_family_states_a_position_on_the_matrix():
    """#329's completeness guard, derived from the registry rather than a hand-maintained list: a family
    that leaves `route_knowledge` unset is silence, not a claim of ignorance — and silence is the failure
    this ticket must not ship, because a new family would settle nothing *and* say nothing about why.

    Asserted per *family*, through `adapter_for`, rather than per registered adapter: Strata registers a
    secondary metrics-only claim (#139's chain reproduction) whose job is detection alone, so the
    position lives on the primary adapter the resolver returns.
    """
    families = {adapter.engine.value for adapter in detection_adapters()}
    assert families == knowledgeable_engines(), (
        f"families with an adapter but no stated position: {sorted(families - knowledgeable_engines())}"
    )
    for value in sorted(families):
        knowledge = family_knowledge(value)
        assert knowledge is not None, value
        if knowledge.bands:
            assert not knowledge.reason, f"{value} states both bands and a reason; one of them is wrong"
        else:
            assert knowledge.reason, f"{value} ships no bands and gives no reason"


def test_a_family_that_ships_nothing_says_why_in_words_another_person_can_check():
    """Four families ship nothing today and each reason is a different finding: LM Studio publishes no
    version to scope a band to (#358), llama.cpp's embeddings route is a launch flag rather than a family
    fact (#329's scope 5), vLLM's detection carries no version and nothing has been probed, and Ollama's
    shim refuses about a *model* on routes it serves (#64). Losing a sentence is how the next person
    re-derives the wrong conclusion, so the wording is the assertion."""
    reasons = {value: adapter_for(value).route_knowledge.reason
               for value in ("lmstudio", "llama.cpp", "vllm", "ollama")}
    assert all(reasons.values()), reasons
    assert "#358" in reasons["lmstudio"] and "version" in reasons["lmstudio"]
    assert "flag" in reasons["llama.cpp"] and "embedding" in reasons["llama.cpp"].lower()
    assert "probed" in reasons["vllm"] and "version" in reasons["vllm"]
    assert "#64" in reasons["ollama"]
    for value in reasons:
        assert routes_known_at(value, "9.9.9") is None, f"{value} ships a band it should not"


def test_a_version_is_matched_only_where_the_table_was_measured_at_that_version():
    """Fail-open is the whole safety argument: anything the matcher cannot place asks the engine everything,
    so a band can never speak for a build nobody asked (#329's scope 4)."""
    assert routes_known_at("omlx", "0.7.2") is not None
    assert routes_known_at("omlx", "0.7.3") is None, "an upgrade is not the build that was measured"
    assert routes_known_at("omlx", "0.8.0") is None
    assert routes_known_at("omlx", "0.7.2rc1") is None, "a suffixed build is a build nobody measured"
    assert routes_known_at("omlx", "0.7.2+cu124") is None
    assert routes_known_at("omlx", None) is None, "no version is no claim (#358's LM Studio)"
    assert routes_known_at("strata", "0.1.45") is not None
    assert routes_known_at("strata", "0.1.51") is None, "`apoc` runs this build and has never been asked"
    assert routes_known_at("lmstudio", "0.9.0") is None, "the family ships no band at all (#358)"
    assert routes_known_at(None, "0.7.2") is None, "an unknown family is not a family"
    assert routes_known_at("not_a_family", "1.0") is None


def test_version_parts_reads_dotted_digits_and_refuses_everything_else():
    assert version_parts("0.7.2") == (0, 7, 2)
    assert version_parts(" 0.7 ") == (0, 7)
    assert version_parts("1") == (1,)
    assert version_parts("0.7.2.post1") is None
    assert version_parts("v0.7.2") is None
    assert version_parts("b1234") is None
    assert version_parts("") is None
    assert version_parts(None) is None


def test_a_band_covers_its_own_range_and_pads_a_trailing_zero():
    """Engines disagree about whether to write `0.7` or `0.7.0`, so a band must not miss a build over a digit
    nobody meant. Range bounds exist so a band measured across several builds can be written later without
    touching the matcher — every band the router ships today is exact, because one build was asked."""
    band = KnownBand(
        since="1.2.0", until="1.4.3",
        evidence=("battery on mock-host, 1.2.0-1.4.3, 2026-11-03",),
        routes=dict.fromkeys(ROUTE_NAMES),
    )
    assert band.covers("1.2.0") and band.covers("1.4.3") and band.covers("1.3.1")
    assert band.covers("1.2") and band.covers("1.2.0.0"), "an omitted trailing zero is the same build"
    assert not band.covers("1.1.9") and not band.covers("1.4.4") and not band.covers("2.0")
    assert not band.covers(None) and not band.covers("1.4.3rc1")
    assert band.settled() == {}, "nothing measured is nothing settled, not eleven refusals"


def test_the_shipped_bands_answer_exactly_what_a_battery_measured():
    """The table is curated data, not folklore: oMLX 0.7.2 carries the nine answers its keyed battery
    recorded, and Strata 0.1.45 carries **only** the two positives from its unkeyed run. #319 decided that
    an unkeyed refusal is true of the engine that gave it, and #330 decided that a shipped claim carries
    routing authority — which is why widening this band to that machine's seven `404`s is a decision and not
    a detail: it takes every Strata 0.1.45 host out of candidacy for seven surfaces. That question is
    **#359**'s, and until it is answered a band ships only what its own battery proved."""
    omlx = {name: claim.mounted for name, claim in routes_known_at("omlx", "0.7.2").settled().items()}
    assert omlx == {name: verdict == SUPPORTED for name, verdict in MEASURED_OMLX_0_7_2.items()}
    assert set(omlx) == set(MEASURED_OMLX_0_7_2), (
        "that battery decided nine, and #913's two doors were added afterwards: unset, not refused (#329)"
    )

    strata = routes_known_at("strata", "0.1.45").settled()
    assert {name: claim.mounted for name, claim in strata.items()} == {
        name: verdict == SUPPORTED for name, verdict in MEASURED_STRATA_0_1_45.items()
    }
    assert set(strata) == set(MEASURED_STRATA_0_1_45), "an unkeyed battery's 404s stay the battery's (#330)"


def _shipped_bands() -> list[tuple[str, KnownBand]]:
    """Every band this router ships, paired with the family that ships it, read through the registry.

    The loop is over families rather than adapters because Strata registers a secondary metrics-only claim
    whose position is inherited from the primary adapter; iterating adapters would visit that claim twice
    and see `route_knowledge is None` on it.
    """
    return [
        (value, band)
        for value in sorted(knowledgeable_engines())
        for band in (family_knowledge(value) or RouteKnowledge()).bands
    ]


def test_every_shipped_claim_names_the_machine_version_and_date_it_came_from():
    """Scope 1's discipline: a shipped verdict is auditable, because the provenance is stored as the route's
    evidence — an operator whose engine disagrees knows exactly which measurement to re-check."""
    bands = _shipped_bands()
    assert bands, "the router ships no band at all, so #329 settles nothing"
    for value, band in bands:
        assert band.evidence, f"{value} ships a band with no provenance"
        for line in band.evidence:
            # Two spellings are legitimate, and the difference is a fact about the measurement rather
            # than a looseness in the guard: "battery on" is an answer this router's own probe cycle
            # recorded on a routable server, and "probes on" is the same inference-free shape asked by
            # hand of an engine discovery could not run a battery against — #523's Parakeet shim, whose
            # `/v1/models` refusal aborted the cycle before any verdict could be stored.
            assert "battery on" in line or "probes on" in line, \
                f"{line} does not name the host and the build it was measured on"
            assert _MEASURED_DATE.search(line), f"{line} does not name the date it was measured"
        for claim in band.settled().values():
            assert len(claim.proof.split()) >= 2, claim


def test_a_band_covers_every_route_in_the_registry():
    """#329's scope 7: adding a surface to #197's registry must make every shipped band incomplete, so the
    suite notices instead of quietly answering the new route with nothing."""
    for value, band in _shipped_bands():
        assert set(band.routes) == set(ROUTE_NAMES), (
            f"{value}'s band does not speak for {sorted(set(ROUTE_NAMES) - set(band.routes))}"
        )


def test_the_families_that_ship_a_band_are_the_ones_the_fleet_has_measured():
    """A shipped band is a claim about this project's own fleet, so the set that ships one is asserted, not
    implied: adding a band is a measurement, and this is what makes adding one visible."""
    assert sorted({value for value, _ in _shipped_bands()}) == [
        "kokoro", "omlx", "parakeet", "strata",
    ]
    assert adapter_for("openai") is None, "the OpenAI floor is a fallback, not a family with knowledge"
    assert adapter_for(EngineType.llm_router.value) is None, "a nested router is not an engine"
    assert "llm_router" not in knowledgeable_engines(), "a nested router states no position"


# --------------------------------------------------------------------------- a battery that asks less
def _omlx_origin(version: str) -> FastAPI:
    """oMLX 0.7.2 as the fleet answers it: `/health` carries `engine_pool`, the version lives only in the
    FastAPI schema at `/openapi.json`, four routes reject the probe with their own validation sentence and
    five 404 with the control path agreeing — three it has always refused and the two decision doors #913
    added after this band was measured. `/v1/chat/completions` is #197's counter-trap.

    `openapi_url=None` is what makes the version readable: FastAPI serves its *own* `/openapi.json` first,
    and its `0.1.0` would be the version discovery fingerprints, so the band would never match the build
    under test. Turning that route off lets the mock's own schema answer, as oMLX's does.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    mounted = {
        PATH_OF[name]: field
        for name, field in (
            ("completions", "prompt"), ("responses", "input"), ("embeddings", "input"),
            ("audio_speech", "text"), ("audio_transcriptions", "file"), ("count_tokens", "messages"),
        )
    }
    refused = {PATH_OF[name] for name in ("images", "audio_translations", "moderations", *DECISION_DOORS)}

    @app.get("/openapi.json")
    async def schema():
        return {"openapi": "3.1.0", "info": {"title": "oMLX", "version": version}, "paths": {}}
    assert refused.isdisjoint(mounted) and len(set(mounted) | refused) == len(ROUTES), \
        "the mock must cover the registry the band claims to cover"

    @app.get("/health")
    async def health():
        return {"engine_pool": {"demo-model": {"ready": True}}}

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "demo-model", "object": "model", "owned_by": "omlx"}]}

    @app.post("/v1/chat/completions")
    async def completions_floor():
        # #197's counter-trap: an inference route must never be posted to. Every test below also asserts
        # this path was asked zero times, because an exception inside the origin is not a test failure.
        return PlainTextResponse("the battery must never post to an inference route", status_code=500)

    @app.api_route("/{path:path}", methods=["GET", "POST", "OPTIONS"])
    async def catch_all(request: Request, path: str):
        full = f"/{path}"
        if request.method == "OPTIONS":
            return JSONResponse(status_code=405 if full in mounted else 404, content={})
        field = mounted.get(full)
        if field is None:
            # Unmounted surfaces and the control path answer with the same sentence, which is the agreeing
            # pair #197 reads as the origin's own word for "no such route" — and the reason a settled door
            # needs no control POST when the table has already corroborated its routes.
            return PlainTextResponse("no such route", status_code=404)
        return JSONResponse(status_code=422, content={"detail": [
            {"msg": f"'{field}' is a required type. Validation errors: - '{field}' required"}]})

    return app


def _battery_asks(battery: tuple[str, ...] | None) -> dict[str, int]:
    """The requests #197's battery owes an origin, as the dict the counting middleware should hold.

    A dialed route owes one `POST` and one `OPTIONS`; a settled route owes nothing at all, and a door whose
    every surface is settled owes no control `POST` either — the control exists only to corroborate a route's
    answer. `None` is the fully-settled case: the only battery-path traffic left is #64's capability probe,
    which is not the battery's to save.
    """
    asked: dict[str, int] = dict(CAPABILITY_PROBE)
    if battery is None:
        return asked
    doors: set[str] = set()
    for route in ROUTES:
        if route.name not in battery:
            continue
        path = route.path
        asked[f"POST {path}"] = asked.get(f"POST {path}", 0) + 1
        asked[f"OPTIONS {path}"] = asked.get(f"OPTIONS {path}", 0) + 1
        doors.add(route.door)
    # One control POST per door that still has something to corroborate, beside the one #64 sends.
    asked[f"POST {PROBE_CONTROL_PATH}"] += len(doors)
    return {key: value for key, value in asked.items() if value}


def _only_battery_traffic(calls: dict[str, int]) -> dict[str, int]:
    """The middleware's counters, narrowed to the paths #197's battery dials. The protocol probe asks
    `/v1/messages`, discovery GETs `/health` and `/openapi.json`, and none of that is this ticket's saving."""
    paths = {PATH_OF[name] for name in ROUTE_NAMES} | {PROBE_CONTROL_PATH}
    return {
        key: count for key, count in calls.items()
        if key.split(" ", 1)[1] in paths and (key.startswith("POST ") or key.startswith("OPTIONS "))
    }


def test_a_fingerprint_the_table_answers_spends_only_what_no_band_measured():
    """#329's acceptance case, narrowed by #913: registering an oMLX 0.7.2 server answers the nine surfaces its
    band measured with **zero** route requests — no `OPTIONS`, no route `POST` for them — and dials only the two
    decision doors no band has ever been asked. The log line therefore says nine settled without being asked and
    two answered by this origin."""
    async def _run():
        live, sid, calls = await rm._serve(_omlx_origin("0.7.2"))
        try:
            from buncha_ai.proxy.discovery import discover_server
            with capture_logs() as events:
                assert await discover_server(sid)
            document = json.loads(await rm._load(sid))
            assert document["verdicts"] == {**MEASURED_OMLX_0_7_2, **DOORS_FROM_ORIGIN}, document["verdicts"]
            assert _only_battery_traffic(calls) == _battery_asks(DECISION_DOORS), (
                f"the battery spent {calls}; #64's capability probe and the two doors no band settles should "
                "be the only traffic"
            )
            assert calls.get("POST /v1/chat/completions", 0) == 0

            matrix_log = next(event for event in events
                              if event["event"] == "discovery_route_matrix")
            assert sorted(matrix_log["settled_without_probe"]) == sorted(MEASURED_OMLX_0_7_2)
            assert matrix_log["verdicts"] == DOORS_FROM_ORIGIN, (
                "the log's `verdicts` is what the battery asked, so nine settled routes beside two answered "
                "ones is the honest record of a cycle that dialled only the doors (#310's field unchanged)"
            )

            factory = get_session_factory()
            async with factory() as session:
                rows = (await session.exec(
                    select(RouteVerdict).where(RouteVerdict.server_id == sid))).all()
                assert len(rows) == len(ROUTE_NAMES), "one row per surface, shipped and dialled alike"
                assert {row.source for row in rows} == {SOURCE_KNOWN_BY_VERSION, SOURCE_ORIGIN_ANSWER}
                assert all(row.probed_at is None for row in rows if row.route in MEASURED_OMLX_0_7_2), \
                    "no probe answered the nine this band carries, so those routes have no age to read (#254)"
                assert all(row.probed_at for row in rows if row.route in DECISION_DOORS), \
                    "the two doors were asked this cycle, so they carry the stamp the card prints"
                row = await session.get(Server, sid)
                assert row.engine_type == EngineType.omlx.value and row.engine_version == "0.7.2", \
                    "the band is keyed on what this very cycle fingerprinted"
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


def test_a_fingerprint_the_table_cannot_settle_still_asks_everything_it_has_left():
    """The fail-open half: an oMLX build the table has never measured keeps its full battery, so #329 can
    only ever *reduce* requests — it cannot substitute a guess for a question."""
    async def _run():
        live, sid, calls = await rm._serve(_omlx_origin("0.7.3"))
        try:
            from buncha_ai.proxy.discovery import discover_server
            with capture_logs() as events:
                assert await discover_server(sid)
            document = json.loads(await rm._load(sid))
            assert document["verdicts"] == {**MEASURED_OMLX_0_7_2, **DOORS_FROM_ORIGIN}, \
                "the origin answered, not the table"
            assert "sources" not in document, "an origin-answer-only matrix records no source (#332)"
            assert _only_battery_traffic(calls) == _battery_asks(ROUTE_NAMES), calls
            matrix_log = next(event for event in events if event["event"] == "discovery_route_matrix")
            assert matrix_log["settled_without_probe"] == []
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


def test_refresh_models_asks_the_engine_every_surface_the_table_assumed():
    """The operator's recovery action has to be the truth (#239's rule for a mis-probe): *Refresh models*
    ignores the shipped table, so a wrong shipped claim is one button away from an answer, and the rows it
    replaces stop being assumptions."""
    async def _run():
        live, sid, calls = await rm._serve(_omlx_origin("0.7.2"))
        try:
            from buncha_ai.proxy.discovery import discover_server
            with capture_logs() as events:
                assert await discover_server(sid, force_reprobe=True)
            assert _only_battery_traffic(calls) == _battery_asks(ROUTE_NAMES), calls
            document = json.loads(await rm._load(sid))
            assert document["verdicts"] == {**MEASURED_OMLX_0_7_2, **DOORS_FROM_ORIGIN}
            assert "sources" not in document, "every verdict is the engine's own word now"
            assert document["probed_at"], "a real battery ran, so the stamp is back (#254)"
            matrix_log = next(event for event in events if event["event"] == "discovery_route_matrix")
            assert matrix_log["settled_without_probe"] == []
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


def test_the_engine_s_own_earlier_answer_survives_a_cycle_the_table_settles():
    """Precedence at discovery level: an origin that answered `images` as mounted keeps that verdict through
    a fingerprint cycle whose band says the family routes nothing there, while the routes nobody has ever
    answered here are filled from the table. Without this, one wrong shipped claim would overwrite a real
    observation and *Refresh models* would be the only way back (#318's fill-only rule)."""
    async def _run():
        live, sid, calls = await rm._serve(_omlx_origin("0.7.2"))
        try:
            factory = get_session_factory()
            async with factory() as session:
                await store_matrix(session, sid, probed_rows(
                    {"images": SUPPORTED}, {"images": ["options_405", "post_422"]},
                    authenticated=False, probed_at=rm.PROBED,
                ))
                await session.commit()
            from buncha_ai.proxy.discovery import discover_server
            assert await discover_server(sid)
            document = json.loads(await rm._load(sid))
            assert document["verdicts"]["images"] == SUPPORTED, "the origin's word outranks the table"
            assert document["signals"]["images"] == ["options_405", "post_422"]
            assert document["sources"] == {
                name: SOURCE_KNOWN_BY_VERSION for name in MEASURED_OMLX_0_7_2 if name != "images"
            }, "the two doors this cycle dialled are the origin's word, so they carry no shipped source"
            assert document["verdicts"]["systemone"] == UNSUPPORTED, \
                "the battery asked the door and this origin refused it; the band says nothing either way"
            assert matrix_source_map(await rm._load(sid))["images"] == SOURCE_ORIGIN_ANSWER, \
                "the surviving row keeps the source it was written with, so #311 still reads it"
            assert _only_battery_traffic(calls) == _battery_asks(DECISION_DOORS), calls
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


def test_an_ordinary_health_cycle_writes_no_verdict_of_its_own():
    """#239's cadence is untouched by the table: a cycle that does not re-fingerprint neither asks the
    battery nor settles rows, so a shipped verdict cannot be refreshed into existence between two health
    probes — and cannot flicker out either."""
    async def _run():
        live, sid, calls = await rm._serve(_omlx_origin("0.7.2"))
        try:
            from buncha_ai.proxy.discovery import discover_server
            assert await discover_server(sid)
            first = await rm._load(sid)
            calls.clear()
            assert await discover_server(sid)
            assert await rm._load(sid) == first, "an ordinary cycle replaces nothing (#239)"
            assert _only_battery_traffic(calls) == {}, calls
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


# --------------------------------------------------------------------------- what a shipped verdict may do
def test_a_shipped_verdict_removes_its_host_from_candidacy():
    """#330, maintainer's answer of 2026-11-04: the compatibility matrix exists so requests go only to what
    can handle them, so a `known-by-version` `unsupported` rules its host out of candidacy for that surface
    beside an engine's own refusal (#327). The server here is keyed, which keeps #319's unkeyed rule out of
    the answer: what excludes this host is a claim nobody asked *this* engine to make, and the two things
    that make that safe are the band's exact version scope (#329) and *Refresh models* ignoring the table
    and asking. The origin still answers nothing for that route — the saving is the point."""
    images = PATH_OF["images"]

    async def _run():
        live, sid, calls = await rm._serve(
            _omlx_origin("0.7.2"), engine_key="sk-engine-secret")
        try:
            from buncha_ai.proxy.discovery import discover_server
            assert await discover_server(sid)
            raw = await rm._load(sid)
            assert stored_matrix(raw)["images"] == UNSUPPORTED
            assert matrix_source_map(raw)["images"] == SOURCE_KNOWN_BY_VERSION
            assert matrix_authenticated(raw) is True, \
                "the battery ran keyed, so #319 is not what makes this True"
            assert route_proven_absent(raw, images) is True, \
                "a shipped claim is a claim about routing now (#330)"
            assert route_absence_source(raw, images) == SOURCE_KNOWN_BY_VERSION, \
                "the refusal has to say who ruled the host out (#330's scope 7)"
            assert _only_battery_traffic(calls) == _battery_asks(DECISION_DOORS), \
                "routing acts on the table without ever dialling this origin for the nine it carries"
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


def test_a_shipped_verdict_is_read_as_shipped_by_every_downstream_reader():
    """The payload's second map, the card's suffix and the settings sentence are one fact told three ways.
    If any of them stops saying it, a shipped claim starts reading as an observation of the machine in front
    of the operator — which is the failure scope 6 exists to prevent."""
    async def _run():
        live, sid, calls = await rm._serve(_omlx_origin("0.7.2"))
        try:
            from buncha_ai.proxy.discovery import discover_server
            assert await discover_server(sid)
            raw = await rm._load(sid)
            shipped = dict.fromkeys(MEASURED_OMLX_0_7_2, SOURCE_KNOWN_BY_VERSION)
            assert json.loads(raw)["sources"] == shipped, \
                "only the nine the band carries read as shipped; the two doors this cycle asked do not (#329)"
            assert matrix_source_map(raw) == {
                **shipped, **dict.fromkeys(DECISION_DOORS, SOURCE_ORIGIN_ANSWER)
            }
            view = matrix_view(raw)
            assert len(view["badges"]) == len(ROUTE_NAMES), \
                "one badge per surface, the two the battery dialled included"
            assert sum(1 for badge in view["badges"] if badge["label"].endswith(" (known)")) \
                == len(MEASURED_OMLX_0_7_2), "nine shipped verdicts, nine badges marked as shipped"
            assert "Nothing was asked of this engine" in view["badges"][0]["title"]
            assert "support matrix shipped with this router" in view["note"]
            assert view["pending"] is None, "nine settled surfaces and two answered ones are not unmeasured (#239)"
            assert _only_battery_traffic(calls) == _battery_asks(DECISION_DOORS), \
                "the card says nine things from the table about an origin asked only the doors"
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


def test_the_battery_dials_only_the_routes_it_is_left():
    """The saving is the battery's own, not a discovery accident: `skip_routes` removes the `OPTIONS` and the
    `POST` of a settled route and reports **no verdict** for it, so the merge — not the battery — is what
    supplies the table's answer, and nothing can overwrite it with `unmeasured`."""
    async def _run():
        live = await rm._start(rm._validating_origin())
        port = live.port
        try:
            clients = {door: httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
                       for door in (OPENAI, ANTHROPIC)}
            try:
                verdicts, signals = await detect_routes(
                    clients, authenticated=False, skip_routes=tuple(ROUTE_NAMES))
                assert verdicts == {} and signals == {}, "nothing asked, nothing claimed"

                verdicts, signals = await detect_routes(
                    clients, authenticated=False, skip_routes=("images", "moderations"))
                assert set(verdicts) == set(ROUTE_NAMES) - {"images", "moderations"}
                assert set(signals) == set(verdicts)
                assert "images" not in verdicts, "a skipped route is not `unmeasured` either"
            finally:
                for client in clients.values():
                    await client.aclose()
        finally:
            await rm._shutdown(live)

    asyncio.run(_run())


def test_a_row_settled_from_the_table_carries_no_stamp_and_no_signal_names_it_never_saw():
    """A shipped verdict has no probe stamp, because no probe answered it — #254's question, "how old is
    this answer", has to be able to tell *measured long ago* from *never measured here* — and its evidence is
    its provenance rather than signal names a reader would take for observations."""
    band = routes_known_at("omlx", "0.7.2")
    claim = band.settled()["images"]
    assert claim.mounted is False
    factory = get_session_factory()

    async def _run():
        sid = await rm._bare_server()
        async with factory() as session:
            await store_matrix(session, sid, {
                name: rm.VerdictRow(
                    verdict=SUPPORTED if claim.mounted else UNSUPPORTED,
                    signals=(*band.evidence, claim.proof),
                    source=SOURCE_KNOWN_BY_VERSION, probed_at=None, authenticated=True,
                )
                for name in ROUTE_NAMES
            })
            await session.commit()
            row = (await session.exec(select(RouteVerdict).where(
                RouteVerdict.server_id == sid, RouteVerdict.route == "images"))).first()
            assert row.probed_at is None
            assert row.source == SOURCE_KNOWN_BY_VERSION
            assert "box-d-omlx" in row.signals_json and "2026-11-03" in row.signals_json
        async with factory() as session:
            document = json.loads(await load_matrix(session, sid))
            assert document["probed_at"] is None
            assert document["sources"]["images"] == SOURCE_KNOWN_BY_VERSION
            # #330: authority comes from the source, and an unstamped row is still that source's claim. The
            # absence of a probe stamp is what tells an operator *when* to distrust this, not whether
            # routing already does.
            assert route_proven_absent(json.dumps(document), "/v1/images/generations") is True

    asyncio.run(_run())


# --------------------------------------------------------------------------- the guides say who decided what
def _guide(name: str) -> str:
    return (rm.REPO / "docs" / name).read_text()


def _flat(name: str) -> str:
    """A guide's text with its line wrapping removed, so a sentence can be matched across a break."""
    return " ".join(_guide(name).split())


def test_the_guides_say_what_ships_where_it_came_from_and_what_it_decides():
    """Docs are part of this ticket: an operator reading a badge has to learn from the guide that the claim
    is shipped, where it was measured, and that it decides routing (#330) — the last of those is the whole
    reason the first two matter."""
    assert "`route_matrix_sources`" in _guide("admin-api.md")
    assert "known-by-version" in _flat("admin-api.md") and "origin-answer" in _flat("admin-api.md")
    assert "measured at" in _flat("admin-api.md"), "the guide does not say a band is scoped to its build"
    assert "Routing acts on a shipped verdict" in _guide("admin-api.md"), \
        "#330 answered this, and a guide that still promises the old boundary hides what moves traffic"
    # Named by its family and date, not by a hostname: #385's rule is that user docs speak in example
    # machine names, and this sentence quotes a measurement rather than pointing at somebody's box. What
    # the guard is for has not moved — an operator reading a badge has to learn the claim was answered on
    # a real machine, so a guide that drops the provenance entirely is what fails here.
    assert "one oMLX host, 2026-11-03" in _flat("admin-api.md"), \
        "the guide hides where the claim came from"
    assert "#359" in _flat("admin-api.md"), \
        "the band's open content question needs pointing at the ticket that holds it, not at #330"

    assert "known-by-version" in _flat("api.md"), "the client guide does not name the shipped source"
    assert "native-read" in _flat("api.md"), \
        "the one verdict routing ignores has to be named where the authority is written"
    assert "route_matrix_sources" in _flat("mcp.md"), "the agent-facing tool says nothing about sources"
    assert "#330" in _flat("mcp.md"), "the agent guide still says dispatch trusts only the origin's word"
    assert "route_knowledge" in _flat("extensibility.md"), "the adapter seam does not mention the new hook"
    assert "Refresh the shipped support matrix" in _guide("development.md"), \
        "the release steps cannot move the table, so nothing says how a band gets added"
    assert "#359" in _flat("development.md"), \
        "a release step that widens a band without saying it now moves traffic is a trap"
