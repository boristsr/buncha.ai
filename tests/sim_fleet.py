"""The simulated-fleet harness for the queueing **design** corpus (#467, #386 comment 14113).

`docs/routing.md` is the current-state contract and most of `tests/` photographs it: a green suite
says the router still does what it did, not that it does what the maintainer asked. #467 added the
intent contract — `docs/routing-spec.md`, ruled entries `SPEC-Q1`, `SPEC-P1`, `SPEC-C1`, `SPEC-M1`,
`SPEC-S1`, `SPEC-R1` — and the corpus in `tests/test_design_*.py` measures *that*. This module is the
shared rig those tests stand on, so a design claim is written once and both halves of the
measurement read the same simulated fleet.

Two levels, because the rulings live at two depths:

* **Scheduler level** (`bare_server` + `park_waiter`, real `acquire_slot`): award order, queue shape
  and refusal posture are decided inside `routing/scheduler.py`. Running them through HTTP would add
  a client, a worker and a socket for no signal, and would make grant order unobservable. This is the
  level `test_client_cancel.py` already works at.
* **Request level** (`sim_fleet`: real router app under uvicorn + N fake engines): pinning, model
  residency and score persistence are routing decisions — eligibility, scoring, the single-model
  gate — so the request path has to be real for the answer to mean anything.

The fake engine is what makes thrash measurable rather than rhetorical. It keeps one resident model
and one resident conversation prefix, like a real box, and charges itself for changing its mind:
`swap_ms` when the model served differs from the one it last served (a real model load is seconds;
#400's guard exists because of it) and `cold_chain_ms` when the conversation differs from the last
one served (a real re-prefill). That is how "90 % of the time is spent prefill thrashing" — the
maintainer's direct-to-engine measurement — becomes an engine property a scheduler can be scored
against.

Nothing here asserts design behaviour: read the assertions in `tests/test_design_*.py`.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import retire_built_clients

if TYPE_CHECKING:
    # Only ever a name in an annotation here: `park_waiter` imports the scheduler lazily, and the
    # queue's machinery must not be pulled in by a test module that only wants an engine stub.
    from buncha_ai.routing.scheduler import ResidencyStand

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# A context window wide enough that #439's capacity gate never fires by accident; a test that wants
# the gate to fire sets its own `context_length` on the `EngineSpec`.
CTX_WINDOW = 128_000


# --------------------------------------------------------------------------- plumbing
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@contextlib.contextmanager
def patched_settings(**overrides) -> Any:
    """Override live settings on the cached instance, restored afterwards.

    The design tests run against seconds, not minutes: #386 ruled model slices of 2–3 minutes and a
    60-second residency window, and a suite that waited out either would never be run. Scaling a
    window down is legitimate here because the assertion is about the **shape** of the schedule — who
    is served, in what order, inside what bound — not the wall-clock constant, which
    `tests/test_docs_currency.py` pins from the field defaults.
    """
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    # #529: this helper is a door — it moves the same cached instance the Settings page moves — so it has
    # to honour the same funnel. A construction-time key (`upstream_read_timeout` and its two siblings)
    # is baked into a reused client, so a test that tightens one here and then asks for a request must get
    # a client built from the new value, exactly as it did while every attempt built its own. Bumped on
    # the way back too: the value restored is a different one again, and a client built from the patched
    # value would otherwise outlive the block that made it.
    retire_built_clients(*overrides)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)
        retire_built_clients(*overrides)


async def start(app: FastAPI, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=5)


async def wait_until(check: Callable[[], bool], *, timeout: float = 10.0,  # noqa: ASYNC109
                     message: str = "condition") -> None:
    """Poll a predicate on the running loop until true, or raise naming what it was waiting for."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out after {timeout}s waiting for {message}")


async def wait_scheduler(server_id: int, check: Callable[[Any], bool], **kw) -> None:
    """`wait_until` over a machine's live scheduler, tolerating one that does not exist yet."""
    from buncha_ai.routing.scheduler import scheduler_registry

    def _read() -> bool:
        sched = scheduler_registry.peek(server_id)
        return sched is not None and check(sched)

    await wait_until(_read, **kw)


# --------------------------------------------------------------------------- fake engine
def _first_text(body: dict) -> str:
    """The text an engine is asked to continue, exactly as the engine receives it.

    The harness sends each turn's first message as `"<chain>|<turn>"`, which is all an engine has:
    a real box does not know the conversation id either, only the prefix bytes it is prefilling, so
    a marker the engine can derive from the body is the honest instrument. The marker is what tells a
    turn of traffic apart from the router's own warm-up probe (`proxy/router.py::_warm_probe_body`,
    content `"warmup"`), which is why `FakeEngine` reads it before anything strips it.
    """
    for key in ("messages", "input"):
        value = body.get(key)
        if isinstance(value, list) and value:
            first = value[0]
            return first if isinstance(first, str) else str(first.get("content") or first.get("text") or "")
        if isinstance(value, str):
            return value
    return str(body.get("previous_response_id") or "")


@dataclass
class EngineSpec:
    """One simulated inference box.

    `swap_ms` and `cold_chain_ms` are the two thrash costs the rulings are about: the price of
    changing the resident **model** (SPEC-M1) and the price of losing the resident **prefix**
    (SPEC-C1, and the residency entries from #439/#446). A spec with both at zero is a box where
    interleaving is free — the right control for "the guard, not the traffic, cost us the
    throughput" claims.

    `unloadable_models` names models this box can never bring up, and it is the rig `SPEC-R2` needs:
    every ask for one — the warm-up probe included, since on an opaque engine the probe *is* the load
    (#103 Tier 2) — spends `load_fail_ms` and then answers 5xx, and nothing becomes resident, because
    a load that failed loaded nothing. `load_fail_ms` sits above `warm_instant_failure_ms` (150 ms
    shipped) deliberately: an *instant* 5xx is the swap-window signature (#181), which earns a 3 s
    busy cooldown and no load-failure memory, so a rig that refused instantly would be measuring a
    different rule. The names are the rig's short ones, as in `fleet.model("m2")`; `FakeEngine`
    resolves them to the ids it actually serves.

    `no_routes` and `probe_blind_routes` are the two shapes `SPEC-E3` needs, because the authority
    ladder is about *how the router came to know* a surface is missing, and that difference only
    exists if a box can be missing one. Both are spelled with the router's own route names
    (`proxy/route_matrix.ROUTES`), which is the vocabulary the verdict rows store.
    `no_routes` is a surface the box does not mount at all: the probe's `POST` and the origin's own
    control path both answer `404`, which is the pair #310 accepts as a proven negative, so the
    battery stores `unsupported` from `origin-answer` and #327 takes the box out of candidacy for
    that surface. `probe_blind_routes` is the shape the ladder's *precedence* rules are written
    against: the box does mount the surface and answers a real request, but it refuses the battery's
    generation-free probe — a body carrying none of that surface's own fields — with a `404`. The
    battery therefore records the same `unsupported` word from the same source, and the rule being
    tested is what outranks it: a live answer from this engine (#233's memory, which
    `proxy/eligibility.route_absent_servers` reads) reopens candidacy while the stored row keeps
    saying absent.

    `reports` and `denies` are what a box says about itself on its own `/v1/models` entry — the
    capability flags it answers `true` to, and the ones it answers `false` to, spelled with the
    router's own normalized names (`tools`, `vision`, `audio`, `embedding`, `reasoning`,
    `structured_output`). Discovery reads them through `normalize_capabilities`, the same path an
    oMLX or llama.cpp box really answers on, so the verdict is the engine's and not the test's. A
    flag named in neither list is a flag nobody answered, which is the third state and the whole of
    `SPEC-E2`: an answered `false` takes the box out of candidacy for that request (#64 comment
    5206), while silence only ranks it last — and the difference is invisible unless a box can be
    silent on purpose. Omit both lists for a box that reports nothing at all.

    `loaded` is the model this box **already holds when the fleet boots**, spelled with the rig's short
    name. A box does not have to be served a turn to be warm: an operator who left a model resident is the
    state #366 recorded the hard way (a machine nobody routed to has no served turn, and a router that only
    learns residency from admissions cannot see it). Nothing router-side is written by this field — it moves
    the box's own residency, so a native box answers `loaded` for that id on `/api/v0/models`, the router
    reaches `ModelStatus.ready` by reading that answer, and the first ask for it is warm rather than a swap.
    A box with the field unset holds nothing at boot, which is what every other rig in this corpus assumes.

    `native_load_state` makes this box one that publishes what it holds, which is the split the
    warm gate is built on (#103 Tier 1 vs Tier 2) and the whole of `SPEC-E4`: it answers an
    LM Studio-shaped `GET /api/v0/models` with a per-model `state` its OpenAI `/v1/models` list
    does not carry, and the state is truthful about residency — `loaded` for the model this box is
    currently holding, `not-loaded` for every other one it advertises. Pair it with
    `ServerSpec(engine_type="lmstudio")`: the router only asks a family the adapter registry says
    publishes state (`state_adapter_for`), and it never infers a family from a reply it chose not
    to open. A box with the flag off is the opaque case — it answers nothing, `load_state_map`
    yields None, and the router must fall back to the probe. That box is what `SPEC-E4` calls
    `unknown`, and it is deliberately a different box from one that answers `not-loaded`.
    """

    name: str
    models: tuple[str, ...] = ("m1",)
    turn_ms: int = 120
    swap_ms: int = 0
    cold_chain_ms: int = 0
    context_length: int | None = CTX_WINDOW
    unloadable_models: tuple[str, ...] = ()
    load_fail_ms: int = 300
    native_load_state: bool = False
    loaded: str | None = None
    no_routes: tuple[str, ...] = ()
    probe_blind_routes: tuple[str, ...] = ()
    reports: tuple[str, ...] = ()
    denies: tuple[str, ...] = ()


class FakeEngine:
    """A box with one resident model and one resident prefix, that charges itself for both.

    The resident bookkeeping is deliberately sequential — last model, last conversation, updated as
    a turn starts — which is the single-model-mode shape the model-slice ruling is written against.
    A box serving several models concurrently has no single resident prefix, and pretending it does
    would make the thrash numbers meaningless: leave `swap_ms`/`cold_chain_ms` at 0 for engines that
    are not standing in for a one-resident-model machine.
    """

    def __init__(self, spec: EngineSpec, *, model_names: Sequence[str], uid: str = "") -> None:
        self.spec = spec
        self.model_names = tuple(model_names)
        # Same reason `sim_fleet` namespaces model names: the test database outlives a fleet, and an
        # id that repeats across fleets is a primary key that points at a dead router's state. A
        # `previous_response_id` collision resolves against the old `ResponseState`, whose key is not
        # this fleet's, so the follow-up turn answers 400 "does not belong to this key" (#355).
        self.tag = f"{uid}-{spec.name}" if uid else spec.name
        # `unloadable_models` is written with the rig's short names, which is how every other model
        # reference in a design test is written (`fleet.model("m2")`), but the router asks this box
        # for the namespaced id it publishes. Resolved once here so the comparison in `_complete`
        # is against names the box actually serves — a short name compared to a served one silently
        # matches nothing, and the rig's "this load cannot happen" turns into a healthy 200.
        self.unloadable = {m if m in self.model_names else f"{uid}-{m}"
                           for m in spec.unloadable_models}
        self.app = self._build()
        self.timeline: list[dict[str, Any]] = []
        # `EngineSpec.loaded`: the box holds this model before anyone asks it for anything. Set after
        # `_build` is impossible (the handlers close over `self`), so it is set here, and the native
        # publish reads `_last_model` on every call — a box that booted warm answers `loaded` for it
        # with no router-side write and no served turn.
        self._last_model: str | None = (
            None if spec.loaded is None
            else (spec.loaded if spec.loaded in self.model_names else f"{uid}-{spec.loaded}")
        )
        self._last_chain: str | None = None
        # Models this box is bringing up right now. `_last_model` is set as a turn *starts*, which is
        # right for the swap cost but wrong for a load-state publish: a box mid-load is `loading`, not
        # `loaded`, and `ensure_warm` treats those two answers differently (#103 Tier 1, and #312's
        # loading-timeout memory). Kept apart so the native answer is true during the window too.
        self._loading: set[str] = set()
        self._seq = 0

    # -- the cost model -----------------------------------------------------------
    def _cost_s(self, model: str, chain: str) -> tuple[float, bool, bool]:
        spec = self.spec
        swapped = self._last_model is not None and model != self._last_model
        re_prefilled = self._last_chain is not None and chain != self._last_chain
        cost = spec.turn_ms / 1000.0
        if swapped and spec.swap_ms:
            cost += spec.swap_ms / 1000.0
        if re_prefilled and spec.cold_chain_ms:
            cost += spec.cold_chain_ms / 1000.0
        return cost, swapped, re_prefilled

    def _gap(self, body: dict, path: str) -> JSONResponse:
        """Answer "no such route" in the engine's own words, and record that this box was asked.

        Two things this has to do that FastAPI's default `404` cannot. It records the ask, because
        `SPEC-E3`'s claims are about a machine the router *never reaches*, and the only evidence of
        that is this box's own log: a design test asserts `asked_on(path)` is empty, which would read
        empty for a box that never had a handler either. And it answers in a sentence that names
        neither the path nor a model, which is the shape #310's rule accepts as a proven negative when
        the origin's control path says the same thing — a reply blaming a model would leave the route
        `unmeasured`, and `unmeasured` is the other entry of this pair (`SPEC-E2`), not this one.
        """
        now = time.monotonic()
        self._seq += 1
        self.timeline.append({
            "seq": self._seq, "model": str(body.get("model") or ""), "chain": "",
            "asked_at": now, "cost_s": 0.0, "model_swap": False, "re_prefill": False,
            "end": now, "agent_turn": False, "load_failed": False, "path": path, "gap": True,
        })
        return JSONResponse(status_code=404, content={
            "error": {"message": "no such route", "type": "invalid_request_error"}})

    def _probe_only(self, route_name: str, body: dict) -> bool:
        """True when this box refuses the battery's probe on `route_name`, and would answer a real ask.

        The battery's body names a model and carries nothing that could generate (#310), so the one
        thing missing from it is the field that surface's own schema demands. A box that answers `404`
        to *that* body while answering a request that carries `input` is a mis-read route rather than an
        absent one — which is the shape #233's live-answer rule and #327's pinned-caller exception
        exist for, and the shape `SPEC-E3`'s precedence half cannot be tested without.
        """
        return route_name in self.spec.probe_blind_routes and not any(
            key in body for key in ("input", "messages")
        )

    async def _complete(self, body: dict, path: str) -> tuple[int, dict]:
        """Answer one request: `(status, payload)`.

        A model named in `EngineSpec.unloadable_models` is the #312 case — the box spends
        `load_fail_ms` trying to bring it up and then refuses. It does not become resident, because
        a load that failed loaded nothing, and the refusal is deliberate rather than instant so the
        router classifies it as a failed load instead of the mid-swap signature (#181).
        """
        model = str(body.get("model") or "")
        text = _first_text(body)
        # The turn marker is cut off here and only here: turns 1..N of one conversation must share a
        # chain identity (`_cost_s` charges a re-prefill for a *change* of chain), while the marker has
        # to survive into the timeline entry for the agent-only counters below to see anything.
        chain = text.split("|", 1)[0]
        cost, swapped, re_prefilled = self._cost_s(model, chain)
        self._seq += 1
        entry = {
            "seq": self._seq, "model": model, "chain": chain,
            "asked_at": time.monotonic(), "cost_s": cost,
            "model_swap": swapped, "re_prefill": re_prefilled, "end": None,
            "agent_turn": "|" in text, "load_failed": False, "path": path,
        }
        self.timeline.append(entry)
        if model in self.unloadable:
            # No `resident` check: a load that failed loaded nothing, so an unloadable model is
            # never the resident one and every ask for it reaches the same refusal.
            entry["load_failed"] = True
            entry["cost_s"] = self.spec.load_fail_ms / 1000.0
            self._loading.add(model)
            await asyncio.sleep(self.spec.load_fail_ms / 1000.0)
            self._loading.discard(model)
            entry["end"] = time.monotonic()
            return 503, {"error": {"message": f"cannot load {model}", "type": "server_error"}}
        self._last_model, self._last_chain = model, chain
        self._loading.add(model)
        await asyncio.sleep(cost)
        self._loading.discard(model)
        entry["end"] = time.monotonic()
        return 200, {"model": model, "chain": chain, "cost": cost, "n": self._seq}

    def _build(self) -> FastAPI:
        app = FastAPI(openapi_url=None)

        @app.get("/v1/models")
        async def _models():
            data = []
            for name in self.model_names:
                row: dict[str, Any] = {"id": name, "object": "model", "owned_by": "sim"}
                if self.spec.context_length:
                    row["context_length"] = self.spec.context_length
                # #518: an engine's own capability answer, in the shape `normalize_capabilities`
                # reads off a real `/v1/models` entry. A box that names neither list carries no
                # `capabilities` key at all, which is the oMLX shape #64 wrote the silence rule for.
                reported = dict.fromkeys(self.spec.reports, True)
                reported.update(dict.fromkeys(self.spec.denies, False))
                if reported:
                    row["capabilities"] = reported
                data.append(row)
            return {"object": "list", "data": data}

        @app.get("/health")
        async def _health():
            return {"status": "ok"}

        if self.spec.native_load_state:
            # The native surface, and only for a box declared as one that has it. LM Studio's
            # `/api/v0/models` is the family's load-state publish: the same model list, in rich
            # objects, with the one field `SPEC-E4` reads — `state` — that the OpenAI list omits.
            # The answer is derived from this box's own residency rather than from a fixed table,
            # so "the engine says it is loaded" is a fact about the engine here: it becomes true
            # when a turn is served and false for every model this box pushed out by loading
            # another. A rig that hard-coded the states would be asserting the conclusion.
            @app.get("/api/v0/models")
            async def _native_models():
                data = []
                for name in self.model_names:
                    data.append({
                        "id": name, "object": "model", "type": "llm",
                        "publisher": "sim", "arch": "llama",
                        "quantization": "q4", "compatibility_type": "llama.cpp",
                        "max_context_length": self.spec.context_length or CTX_WINDOW,
                        "state": ("loaded" if name == self._last_model
                                  else ("loading" if name in self._loading else "not-loaded")),
                    })
                return {"data": data, "object": "list"}

        @app.post("/v1/chat/completions")
        async def _chat(request: Request):
            body = await request.json()
            status, info = await self._complete(body, "/v1/chat/completions")
            if status != 200:
                return JSONResponse(status_code=status, content=info)
            return {
                "id": f"chatcmpl-{self.tag}-{info['n']}",
                "object": "chat.completion",
                "model": info["model"],
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": self.spec.name},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "served_by": self.spec.name,
            }

        # The surface `SPEC-E3` is tested on, because it is the one this rig already speaks and the one
        # that carries `previous_response_id`. Three shapes, and the difference between them is the whole
        # entry: this box answers `404` on it (`no_routes` — proven absent, which removes the box from
        # candidacy for that surface only), this box answers `404` to the battery and 200 to a real ask
        # (`probe_blind_routes` — a verdict outranked by a live answer), or this box answers it.
        if "responses" in self.spec.no_routes:
            @app.post("/v1/responses")
            async def _responses_gap(request: Request):
                return self._gap(await request.json(), "/v1/responses")
        else:
            @app.post("/v1/responses")
            async def _responses(request: Request):
                body = await request.json()
                if self._probe_only("responses", body):
                    return self._gap(body, "/v1/responses")
                status, info = await self._complete(body, "/v1/responses")
                if status != 200:
                    return JSONResponse(status_code=status, content=info)
                return {
                    "id": f"resp-{self.tag}-{info['n']}",
                    "object": "response",
                    "model": info["model"],
                    "output": [{"type": "message", "content": self.spec.name}],
                    "served_by": self.spec.name,
                }

        return app

    # -- reader helpers -----------------------------------------------------------
    @staticmethod
    def _is_agent_turn(entry: dict) -> bool:
        """A turn the fleet's own traffic asked for, as opposed to a router warm-up probe.

        The harness always sends `"<chain>|<turn>"`; a probe body carries no marker. Counting probes
        as served turns is how a thrash measurement hides itself: a machine that loads its model for
        every probe *and* every request looks like one serving two turns per load.

        The flag is read off the entry, not off `entry["chain"]`: `_complete` cuts the marker off the
        chain so a conversation's turns share one identity, which left nothing for a `"|" in chain`
        test to find. That version of this line silently made every agent-only count below read zero —
        and a `turns / loads` assertion with both sides zero fails for the wrong reason.
        """
        return entry["agent_turn"]

    def agent_entries(self) -> list[dict[str, Any]]:
        """The timeline with the router's warm-up probes taken out, in service order."""
        return [e for e in self.timeline if self._is_agent_turn(e)]

    def agent_turn_count(self) -> int:
        """Traffic turns this box answered, probes excluded."""
        return len(self.agent_entries())

    def load_count(self) -> int:
        """Every model change this box paid for, whoever triggered it.

        Loads are counted box-wide and turns are counted agent-only, because that is where the router
        pays them: on a warm-gated single-model engine (#103's gate) the resident model changes through
        the warm-up probe, so the charge lands on a probe entry and the request that needed the load
        reads `cost_s == turn_ms` with `model_swap: False`. A load the router ran *for* a caller is that
        caller's cost — the number `SPEC-M1` exists to bound — and filtering the probes out hides every
        one of them.
        """
        return sum(1 for e in self.timeline if e["model_swap"])

    def turns_per_load(self) -> float:
        """Traffic turns served per model load: `SPEC-M1`'s amortisation read.

        Infinite when the box never changed model. A slice is what makes this bigger than 1, and 1.0 is
        the shape the ruling is written against: one load bought per answer.
        """
        loads = self.load_count()
        return len(self.agent_entries()) / loads if loads else float("inf")

    def served_models(self) -> list[str]:
        return [e["model"] for e in self.timeline]

    def unload_all(self) -> None:
        """The box pushes out what it holds, and says so on every surface it publishes.

        `SPEC-E5`'s edge case: an LM Studio worker restarts, or an operator unloads the resident
        model, and the native publish answers `not-loaded` for every advertised id. The residency the
        flag was inferred from is gone, and nothing router-side is touched here — so a proof that the
        flag survives this is measuring the router's own one-way rule, not a value the rig left in a
        column. The resident prefix goes with the model, as it does on a restart.
        """
        self._last_model = None
        self._last_chain = None
        self._loading.clear()

    def asked_on(self, path: str) -> list[dict[str, Any]]:
        """What this box was actually asked on one upstream surface, in the order it was asked.

        The route-authority rulings (#327, #233, #330) are claims about a *surface*, so the proof has to
        read the engine's own record of that surface instead of inferring it from a status code the
        caller saw. A router that excludes a host for a surface never reaches it, and "never reached" is
        invisible in a ledger row — the row describes the caller's refusal, not the machine that was
        spared. The battery's own probe appears here too when the box answers it, which is why the
        assertions below count entries and read `agent_turn` rather than testing for emptiness alone.
        """
        return [e for e in self.timeline if e.get("path") == path]

    def reprefill_count(self) -> int:
        return sum(1 for e in self.timeline if e["re_prefill"])

    def failed_loads(self, model: str | None = None) -> int:
        """Times this box tried to bring a model up and refused, `model` optional.

        `SPEC-R2`'s instrument. The ruling is that a line of waiters pays a doomed load **once**,
        and no router-side number can show that: the refusals all look identical whether the engine
        was asked once or seven times, so the measurement has to be the engine's own count. Only
        loads that spent `load_fail_ms` failing are counted — a refusal that never reached the engine
        (a cooldown skip, a pre-slot skip) is the ruling working, and has no entry here at all.
        """
        return sum(1 for e in self.timeline
                    if e["load_failed"] and (model is None or e["model"] == model))

    def avoidable_time_s(self) -> float:
        """Time this box spent on cost a different admission order would have avoided.

        The baseline is `turn_ms` per timeline entry: the work the box had to do anyway. Everything above
        it is model loading and cold re-prefill, which is exactly what `SPEC-M1` and `SPEC-C1` exist to
        stop a scheduler from paying. Counted over the whole box, because a warm-up probe that changes
        the resident model is a load, not overhead (see `load_count`).
        """
        return (sum(e["cost_s"] for e in self.timeline)
                - len(self.timeline) * self.spec.turn_ms / 1000.0)

    def gaps_by_model(self, model: str) -> list[float]:
        """Seconds between successive services of `model` — the starvation read for SPEC-M1."""
        marks = [e["asked_at"] for e in self.timeline if e["model"] == model]
        return [later - earlier for earlier, later in itertools.pairwise(marks)]


# --------------------------------------------------------------------------- fleet spec
@dataclass
class ServerSpec:
    """One machine in the simulated fleet, bound to one engine.

    `engine_type` is what the machine is *recorded* as, written after discovery has fingerprinted the
    FakeEngine (which speaks plain OpenAI, so left alone it stores `openai`). A rig sets it when the box
    it stands for is a family with a stated family position: the thrash rigs model a one-resident-model
    engine that cannot be asked what it holds, which is oMLX's shape and the family #375's residency
    inference is ruled for. Setting it is stating what the rig is, not steering the router: nothing else
    in the harness reads the field.
    """

    name: str
    engine: str
    max_concurrent: int = 1
    single_model_mode: bool = False
    residency_enabled: bool = False
    owner: str = "admin"
    share: ShareScope = ShareScope.all
    engine_type: str | None = None


@dataclass
class KeySpec:
    """A client key. `label` is what a test sends traffic with; `priority` is the entitlement.

    `privacy_mode` is #141's confinement: a key on it never dispatches outside its owner's servers,
    whatever a shared virtual model lists (#712).
    """

    label: str
    user: str = "admin"
    priority: KeyPriority = KeyPriority.medium
    privacy_mode: bool = False


# --------------------------------------------------------------------------- the fleet
class SimFleet:
    """A real router process, N simulated engines, and the ledger rows they wrote.

    Useful only inside the `async with` that started it. Model names are namespaced by a per-fleet
    `uid` so `rows()` reads back exactly this fleet's slice of a database the rest of the suite
    shares.
    """

    def __init__(self, *, uid: str, port: int, keys: dict[str, str], users: dict[str, int],
                 admin_id: int, engines: dict[str, FakeEngine], server_ids: dict[str, int],
                 server_engine: dict[str, str], engine_pairs: dict[str, tuple]) -> None:
        self.uid = uid
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.keys = keys
        self.users = users
        self.admin_id = admin_id
        self.engines = engines
        self.server_ids = server_ids
        self.server_engine = server_engine
        self._engine_pairs = engine_pairs

    def model(self, short: str) -> str:
        """The ledger-visible name of a fleet model: `uid`-namespaced so `rows()` is exact."""
        return f"{self.uid}-{short}"

    def direct_model(self, server_name: str, short: str) -> str:
        """The `<server>/<model>` spelling, which §4 resolves to **one** candidate.

        `proxy/eligibility.py` reads a leading `<server-name>/` as the caller naming a machine. The
        servers a rig names are the short `ServerSpec` names while the rows are `uid`-namespaced — the
        same split `server_ids` keys by. A test that wants to ask for a box, rather than for whatever can
        answer, spells the model this way; `tests/test_residency_profile_rehome.py` is the contrast that
        needs both spellings side by side.
        """
        return f"{self.uid}-{server_name}/{self.model(short)}"

    def engine(self, server_name: str) -> FakeEngine:
        return self.engines[self.server_engine[server_name]]

    def server_name_of(self, server_id: int) -> str:
        for name, sid in self.server_ids.items():
            if sid == server_id:
                return name
        return f"server-{server_id}"

    # -- traffic ------------------------------------------------------------------
    async def chat(self, key_label: str, short_model: str, *, chain: str = "c", turn: int = 1,
                   history: bool = False, extra: dict | None = None, headers: dict | None = None,
                   client: httpx.AsyncClient | None = None) -> httpx.Response:
        """One `/v1/chat/completions` turn on conversation `chain`.

        `chain` is both the marker the fake engine keys its resident prefix on and the string the
        router hashes into `conversation_id`, so one argument drives both halves of a thrash
        measurement.

        `history` sends the conversation as a client actually sends it — the whole exchange, growing
        every turn. Without it each turn is one new message, which the router's prefix tree cannot
        resume (`routing/conversation.py` identifies a continuation by the chain hash the body
        *reproduces*), so every turn becomes a new conversation and residency has nothing to hold.
        A test that wants a conversation rather than a sequence of unrelated requests sets it.
        """
        messages = ([{"role": "user", "content": f"{chain}|{k}"} for k in range(1, turn + 1)]
                    if history else [{"role": "user", "content": f"{chain}|{turn}"}])
        payload: dict[str, Any] = {"model": self.model(short_model), "messages": messages}
        if extra:
            payload.update(extra)
        hdrs = {"Authorization": f"Bearer {self.keys[key_label]}"}
        if headers:
            hdrs.update(headers)
        if client is not None:
            return await client.post("/v1/chat/completions", json=payload, headers=hdrs)
        async with httpx.AsyncClient(base_url=self.base, timeout=60.0) as own:
            return await own.post("/v1/chat/completions", json=payload, headers=hdrs)

    async def response(self, key_label: str, short_model: str, *, chain: str = "c",
                       turn: int = 1, previous_response_id: str | None = None,
                       history: bool = False, extra: dict | None = None) -> httpx.Response:
        """One `/v1/responses` turn, the surface that carries `previous_response_id`.

        SPEC-C1 is about that id, so this endpoint is the one the pinning rulings are tested
        through; `tests/test_routing_integration.py` uses the same surface for the same reason.

        `history` decides which of the two body shapes #355's ruling splits chains by. Off sends the
        turn as a bare string `input`, which is what a Responses client that trusts the id sends, and
        which `routing/chain_shadow` classifies as `turn-only`: the conversation lives only on the
        machine holding it, so nothing could be replayed elsewhere. On sends the whole exchange as a
        list of message items, the shape that carries its own history and is therefore replayable by a
        stranger machine. A test about whether a chain may move has to say which of the two it is
        asking about, because the ruling answers them differently.
        """
        payload: dict[str, Any] = {
            "model": self.model(short_model),
            "input": (
                [{"role": "user", "content": f"{chain}|{k}"} for k in range(1, turn + 1)]
                if history else f"{chain}|{turn}"
            ),
        }
        if previous_response_id:
            payload["previous_response_id"] = previous_response_id
        if extra:
            payload.update(extra)
        async with httpx.AsyncClient(base_url=self.base, timeout=60.0) as client:
            return await client.post("/v1/responses", json=payload,
                                     headers={"Authorization": f"Bearer {self.keys[key_label]}"})

    async def burst(self, key_label: str, short_model: str, *, turns: int, chain: str,
                    history: bool = False, extra: dict | None = None, headers: dict | None = None,
                    stagger_s: float = 0.0) -> list[asyncio.Task]:
        """Fire N turns of one conversation without awaiting them, in order of issue.

        Used by the slice and saturation tests, where the point is the schedule the router builds
        while requests are in flight, not the result of each request.
        """
        out = []
        for n in range(1, turns + 1):
            out.append(asyncio.create_task(
                self.chat(key_label, short_model, chain=chain, turn=n, history=history,
                          extra=extra, headers=headers)
            ))
            if stagger_s:
                await asyncio.sleep(stagger_s)
        return out

    # -- observation --------------------------------------------------------------
    async def rows(self, *, models: Sequence[str] | None = None) -> list[RequestLog]:
        """Every ledger row this fleet can have written, oldest first.

        `flush_logs()` is not optional: the background writer batches, so a design assertion that
        reads the ledger before the flush is reading the past.
        """
        await flush_logs()
        factory = get_session_factory()
        async with factory() as session:
            found = list((await session.exec(select(RequestLog))).all())
        rows = [r for r in found if str(r.model_requested).startswith(f"{self.uid}-")]
        if models:
            wanted = {self.model(m) for m in models}
            rows = [r for r in rows if r.model_requested in wanted]
        return sorted(rows, key=lambda r: int(r.id or 0))

    async def wait_rows(self, n: int, *, timeout: float = 25.0,  # noqa: ASYNC109
                     **kw) -> list[RequestLog]:
        rows: list[RequestLog] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            rows = await self.rows(**kw)
            if len(rows) >= n:
                return rows
            await asyncio.sleep(0.05)
        raise AssertionError(f"only {len(rows)} of {n} expected ledger rows appeared")

    @staticmethod
    def service_order(rows: Sequence[RequestLog]) -> list[tuple[float, str, str]]:
        """(service-start-ms, conversation, model) — the order the fleet really served things in.

        `ts` is the **completion** stamp, so the start is `ts - latency_ms`; sorting on `ts` orders
        by who finished first, which is not the order admission decided.
        """
        out = []
        for r in rows:
            end = r.ts.timestamp() * 1000.0
            start = end - float(r.latency_ms or 0)
            out.append((start, str(r.conversation_id or ""),
                        str(r.model_resolved or r.model_requested)))
        return sorted(out)

    # -- changing the world -------------------------------------------------------
    async def bring_down(self, engine_name: str) -> None:
        """Stop one machine's engine, leaving the router's row for it standing.

        This is the failure SPEC-C1 is written against: the server a chain was built on is gone, and
        the question is whether the pin is a route or a hint. Name the engines and servers alike in
        a test that uses this, so the `served_by` an engine echoes is the name you take down.
        """
        await shutdown(self._engine_pairs[engine_name])

    async def mark_unlive(self, server_name: str) -> None:
        """Record one machine as degraded: what the router believes about it, not what it answers with.

        `bring_down` stops the engine, and §5's eligibility does not notice. A direct server stays
        live until a probe cycle marks it degraded (`monitor/health.py`, after
        `health_failure_threshold` failed probes at `health_check_interval_s`), so a rig that only
        shuts the process gets a connection failure on the old route instead of the routing decision
        it meant to measure. Use this beside `bring_down` when the test is about what the router
        *chooses* once it knows a box is gone — SPEC-C1's re-home is that decision.
        """
        from buncha_ai.models import ServerStatus
        from buncha_ai.proxy.discovery import set_server_status
        await set_server_status(self.server_ids[server_name], ServerStatus.degraded)

    async def restart_metrics(self) -> None:
        """Drop the process's routing memory the way a restart does.

        `metrics_registry`, `scheduler_registry`, `last_used_registry` and the conversation tree are
        all in-memory; the pin table and the EWMA scores are the two that a restart reads back from
        the database, so they are flushed and reloaded rather than cleared — a restart that forgot
        them too would be a different failure than the one SPEC-S1 is about.

        The flushes come first because that is what the process does: `main.py` writes one final
        metrics snapshot and one final pin flush during shutdown (#490 and #396). Skipping them makes
        the sim a crash, not a deploy — and a pin or a score that the process would have written is
        exactly the state the test is asking whether the router keeps.
        """
        from buncha_ai.routing.conversation import conversation_registry
        from buncha_ai.routing.last_used import last_used_registry
        from buncha_ai.routing.log_writer import flush_pins
        from buncha_ai.routing.metrics import (
            load_scores_from_db,
            metrics_registry,
            snapshot_to_db,
        )
        from buncha_ai.routing.pins import pin_table
        from buncha_ai.routing.scheduler import scheduler_registry

        await snapshot_to_db()
        await flush_pins()
        scheduler_registry.clear()
        metrics_registry.clear()
        last_used_registry.clear()
        conversation_registry.clear()
        await pin_table.load()
        await load_scores_from_db()


@contextlib.asynccontextmanager
async def sim_fleet(*, engines: Sequence[EngineSpec], servers: Sequence[ServerSpec],
                    keys: Sequence[KeySpec] = (), settings: dict | None = None,
                    ) -> AsyncIterator[SimFleet]:
    """Start a router plus an engine farm against the test database and hand back the fleet handle.

    Engines boot, servers are created and discovered, and models are confirmed present **before**
    the router answers a request, so a test body never races model discovery.
    """
    uid = uuid.uuid4().hex[:8]
    router_port = free_port()
    overrides = dict(settings or {})
    engine_pairs: dict[str, tuple] = {}
    router: tuple | None = None
    patch = patched_settings(**overrides) if overrides else contextlib.nullcontext()
    patch.__enter__()
    try:
        await ensure_admin()
        users = {"admin": await admin_id()}
        for spec in keys:
            if spec.user not in users:
                users[spec.user] = await create_user(spec.user)

        engine_handles: dict[str, FakeEngine] = {}
        engine_ports: dict[str, int] = {}
        for spec in engines:
            port = free_port()
            engine = FakeEngine(spec, model_names=[f"{uid}-{m}" for m in spec.models], uid=uid)
            # Stamped after the boot so a test can ask a box something the *router* never asks it.
            # `SPEC-E4` needs this: proving "the engine said loaded" means reading the engine's own
            # native surface, and a rig that only asserted it from `EngineSpec` would be testing its
            # own claim rather than the router's reading of a real answer.
            engine.port, engine.base = port, f"http://127.0.0.1:{port}"
            pair = await start(engine.app, port)
            engine_pairs[spec.name] = pair
            engine_handles[spec.name] = engine
            engine_ports[spec.name] = port

        server_ids: dict[str, int] = {}
        server_engine: dict[str, str] = {}
        for spec in servers:
            server_ids[spec.name] = await _create_server(
                owner_id=users[spec.owner], name=f"{uid}-{spec.name}",
                engine_port=engine_ports[spec.engine], max_concurrent=spec.max_concurrent,
                single_model_mode=spec.single_model_mode,
                residency_enabled=spec.residency_enabled, share=spec.share,
                engine_type=spec.engine_type,
            )
            server_engine[spec.name] = spec.engine
            assert await _wait_models(server_ids[spec.name]), f"{spec.name}: no models discovered"

        router = await start(router_app, router_port)
        key_strings = {spec.label: await _create_key(users[spec.user], spec.priority, spec.label,
                                                     spec.privacy_mode)
                       for spec in keys}
        yield SimFleet(uid=uid, port=router_port, keys=key_strings, users=users,
                       admin_id=users["admin"], engines=engine_handles, server_ids=server_ids,
                       server_engine=server_engine, engine_pairs=engine_pairs)
    finally:
        await shutdown(router)
        await shutdown(*engine_pairs.values())
        patch.__exit__(None, None, None)


# --------------------------------------------------------------------------- seeding
async def ensure_admin() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(models.SQLModel.metadata.create_all)


async def admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is None:
            admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
            session.add(admin)
            await session.commit()
            await session.refresh(admin)
        return int(admin.id)


async def create_user(name: str) -> int:
    factory = get_session_factory()
    async with factory() as session:
        user = (await session.exec(select(User).where(User.username == name))).first()
        if user is None:
            user = User(username=name, password_hash=hash_password(f"pw-{name}-123"), is_admin=False)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        return int(user.id)


async def _create_key(user_id: int, priority: KeyPriority, name: str,
                      privacy_mode: bool = False) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name=name, key_hash=hash_token(raw),
            key_prefix="sk-lr-sim", priority=priority, privacy_mode=privacy_mode,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, name: str, *, engine_port: int, max_concurrent: int,
                         single_model_mode: bool, residency_enabled: bool,
                         share: ShareScope, engine_type: str | None = None) -> int:
    from buncha_ai.proxy.discovery import discover_server

    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=share,
            max_concurrent=max_concurrent, single_model_mode=single_model_mode,
            residency_enabled=residency_enabled,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = int(server.id)
    await discover_server(server_id)
    if engine_type is not None:
        # The rig states the family after discovery, because discovery can only ever report what the
        # FakeEngine answers with (plain OpenAI). #375's residency inference is keyed on the stored
        # family, so a box standing in for an oMLX machine has to be recorded as one.
        async with factory() as session:
            row = await session.get(Server, server_id)
            row.engine_type = engine_type
            session.add(row)
            await session.commit()
    return server_id


async def _wait_models(server_id: int, timeout_s: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    factory = get_session_factory()
    while loop.time() < deadline:
        async with factory() as session:
            rows = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).all()
        if rows:
            return True
        await asyncio.sleep(0.05)
    return False


# --------------------------------------------------------------------------- scheduler level
async def bare_server(owner_id: int, name: str, *, max_concurrent: int = 1,
                      single_model_mode: bool = False) -> Server:
    """A server row for scheduler-level tests: no engine, no discovery.

    `acquire_slot` reads only this row and the scheduler built from it, so the queue mechanics under
    test are the production ones with no socket in the way. Same shape as `test_client_cancel.py`'s
    `_bare_server`.
    """
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:9/", share_scope=ShareScope.all,
            max_concurrent=max_concurrent, single_model_mode=single_model_mode,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server


@dataclass
class Waiter:
    """A parked request, and the outcome it reached.

    The task never raises into the test: a refusal is captured as `(status, code)` so an assertion
    can name the refusal the design says should not have happened.
    """

    tag: str
    outcome: asyncio.Future
    _release: asyncio.Event
    _returned: asyncio.Future
    _task: asyncio.Task

    def outcome_settled(self) -> bool:
        return self.outcome.done()

    def granted(self) -> bool:
        return self.outcome.done() and self.outcome.result() == "granted"

    async def result(self, *, timeout: float = 10.0) -> Any:  # noqa: ASYNC109
        """What the waiter got: `"granted"`, or `(status, code)` for a refusal."""
        return await asyncio.wait_for(asyncio.shield(self.outcome), timeout=timeout)

    async def hold_slot(self) -> None:
        """Block until this waiter has actually been granted its slot (or refused)."""
        value = await self.result()
        if value != "granted":
            raise AssertionError(f"waiter {self.tag} was refused: {value}")

    async def release(self) -> None:
        """Give the slot back and wait until the scheduler has taken it.

        Awaiting the return matters: `Slot.release()` is what re-runs the dispatcher, so a test that
        reads the next grant without waiting for it races the choice it is trying to observe.
        """
        if not self.granted():
            raise AssertionError(f"waiter {self.tag} holds no slot (outcome={self.outcome.result()})")
        self._release.set()
        await asyncio.wait_for(asyncio.shield(self._returned), timeout=5.0)


async def park_waiter(server: Server, *, user_id: int | None, rank: int, model: str = "",
                      tag: str = "w", allowed: frozenset[int] = frozenset(),
                      key_id: int | None = None,
                      waiting_bound: int | None = None,
                      stand: ResidencyStand | None = None,
                      conv_id: str | None = None,
                      must_queue: bool = False,
                      patience: float | None = None) -> Waiter:
    """Enqueue one request against `server` and hand back a handle to its outcome.

    A granted waiter keeps its slot until the test calls `release()`, so a test controls the exact
    moment a slot frees and can name who the dispatcher chose with it.

    `allowed` is the waiter's fleet rule (#315), and since #497 it is also what decides which machines
    may award it: pass the ids a test wants eligible, and leave it empty for a waiter that recorded no
    rule, which stays bound to `server` exactly as a realtime turn does (#66).

    `key_id` and `waiting_bound` (#342) make the waiter a credential's: the fleet queue records the key
    so a test can ask how much of the line one caller occupies, and `waiting_bound` is the exception that
    key's row names. Leave both out for a keyless waiter (#208), which is not bounded.

    `stand` (#473 item 1) puts the waiter in the line while it still owes a residency hold, which is a
    different state from waiting: it is in the queue, ranked, and may not be given the slot yet. A test
    that needs that state — SPEC-F2's order, or #513's exclusion of a stand-owed waiter from being
    displaced — asks for it here rather than hand-building the entry, so the waiter is still a real
    `acquire_slot` call with a real future behind it.

    `conv_id` (#446) is whose conversation the waiter belongs to, which is the only thing
    `ServerScheduler.pair_waiters` can discriminate on. A test that leaves it out is asking whether a
    waiter with no conversation identity counts as contention — the ruling says it does, since it is a
    live request for this model on this machine — so the two shapes are worth parking in the same test.

    `must_queue` (#624 step 2) is the residency expiry's lever: this caller may not take a free slot out of
    order, so it joins the line even when the machine has one going. A test that needs the state a claim
    expiry produces — the former resident arriving while another conversation stands for the pair — asks for
    it here rather than arranging a saturated box, because the fact under test is the caller's, not the
    machine's.

    `patience` (#616, SPEC-Q5) is this waiter's whole-life ceiling in **seconds**, started now, which is
    what a real request's is: the clock begins when the request reaches the door, before the walk and
    before the park. Pass it as a number rather than a `RequestPatience` so a design test reads as
    "this caller had 0.3 s of patience" and the object stays an implementation detail. `None` is the
    shape every waiter had before #616: no per-request ceiling, so only the queue's own window applies.
    """
    from buncha_ai.proxy.errors import OpenAIAPIError
    from buncha_ai.routing.patience import RequestPatience
    from buncha_ai.routing.scheduler import acquire_slot, scheduler_registry

    loop = asyncio.get_running_loop()
    outcome: asyncio.Future = loop.create_future()
    returned: asyncio.Future = loop.create_future()
    release = asyncio.Event()

    async def _run() -> None:
        try:
            slot = await acquire_slot(server, user_id, rank, model=model, allowed=allowed,
                                      key_id=key_id, waiting_bound=waiting_bound, stand=stand,
                                      conv_id=conv_id, must_queue=must_queue,
                                      patience=(None if patience is None
                                              else RequestPatience.started_now(patience)))
        except OpenAIAPIError as exc:
            if not outcome.done():
                outcome.set_result((exc.status, exc.code))
            if not returned.done():
                returned.set_result(None)
            return
        except ConnectionError as exc:
            if not outcome.done():
                outcome.set_result((503, f"server_unavailable:{type(exc).__name__}"))
            if not returned.done():
                returned.set_result(None)
            return
        if not outcome.done():
            outcome.set_result("granted")
        await release.wait()
        slot.release()
        if not returned.done():
            returned.set_result(None)

    task = asyncio.create_task(_run())
    # A task that was created has not necessarily reached the queue yet: `acquire_slot` fails its
    # non-blocking grab and enqueues before its first suspension, but that is one loop turn away.
    # Waiting here means a test's `queued` assertion describes a waiter that exists.
    sched = scheduler_registry.get(server)
    before = sched.queued
    await wait_until(lambda: sched.queued > before or outcome.done(), timeout=5.0,
                     message=f"waiter {tag} to reach the queue")
    return Waiter(tag=tag, outcome=outcome, _release=release, _returned=returned, _task=task)


async def drop_waiters(*waiters: Waiter) -> list[Any]:
    """Reap every waiter's outcome without leaving a task behind.

    A waiter still queued when the test ends must be cancelled rather than held to its grant: the
    fleet queue outlives the test, and a parked waiter the next test does not know about is a source
    of flake nobody can read.
    """
    results = []
    for w in waiters:
        if not w.outcome.done():
            w._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await w._task
            results.append((w.tag, "cancelled"))
            continue
        results.append((w.tag, w.outcome.result()))
        if w.granted():
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(_return_slot(w), timeout=5.0)
    return results


async def _return_slot(w: Waiter) -> None:
    w._release.set()
    await asyncio.shield(w._returned)


async def granted_in_order(waiters: Sequence[Waiter], *, timeout: float = 10.0) -> list[str]:  # noqa: ASYNC109
    """The tags of `waiters` in the order they were granted their slots.

    Each granted waiter must return its slot before the next can be chosen, so the caller drives the
    release: `release_grants` below does one step of it.
    """
    order: list[str] = []
    for _ in range(len(waiters)):
        settled = [w for w in waiters if w.granted() and w.tag not in order]
        if not settled:
            await wait_until(lambda: any(w.granted() and w.tag not in order for w in waiters),
                             timeout=timeout, message=f"the next grant of {[w.tag for w in waiters]}")
        for w in [x for x in waiters if x.granted() and x.tag not in order]:
            order.append(w.tag)
            await w.release()
    return order
