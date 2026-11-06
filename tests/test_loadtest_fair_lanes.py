"""Per-server fairness lanes (#200): one lane per server with an equal worker count.

`--per-server-concurrency N` replaces the shared worker pool with a lane per server, so offered load
tracks servers instead of how many ids each server happens to advertise — the skew that made a 10-id
host absorb five times the offered load of a 2-id host in runs B11/B12. Tests use the stub-client
technique of test_loadtest_stream_mix.py (no router, no sockets) and prove three things the mode must
get right: the lane split is balanced even on an id-skewed surface (and skewed without the flag), a
lane only ever offers its own server's ids (server B answers every request with a refusal, so a
cross-lane leak would show up in server A's stats), and the per-lane report/JSON appears exactly in
fairness mode. Plus the advertised `created: 0` profile sentinel against a mock engine, because lane
membership depends on distinguishing a server's ids from a virtual profile's.

Both ratio assertions below run against a clock and a seed the test owns (#225). The mode bounds its
run by wall time and builds its picker from an unseeded `random.Random()`, so how many requests a run
issued — and which slice of the pick sequence that consumed — depended on how loaded the machine was:
in a full-suite run the same fixture measured `srvA=52 srvB=30` (1.73 against a 2.5 floor) and
`srvA=46 srvB=31`, while the same file passed standalone every time.
"""
from __future__ import annotations

import asyncio
import io
import json
import pathlib
import random
import socket
import sys
import time

import pytest
import uvicorn
from fastapi import FastAPI

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest import batchsoak  # noqa: E402  patched, not imported for its names alone (#225)
from scripts.loadtest.batchsoak import Lane, _burst_targets, build_lanes, cmd_batchsoak  # noqa: E402
from scripts.loadtest.client import ModelSpec, Outcome, RouterClient  # noqa: E402
from scripts.loadtest.run import _build_parser  # noqa: E402

# Long set (#354): 7.3 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow

# The skew this mode exists to remove: 8 ids on one host, 2 on another.
A = [ModelSpec(id=f"srvA/m{i}-0.8b", owned_by="srvA") for i in range(8)]
B = [ModelSpec(id=f"srvB/n{i}-0.8b", owned_by="srvB") for i in range(2)]
PROFILE = ModelSpec(id="admin/fast", owned_by="admin", profile=True)
POOL = [*A, *B, PROFILE]

# The seed `cmd_batchsoak` has no way to be given: it builds `random.Random()` inside itself
# (`batchsoak.py:238`), so every run drew a different pick sequence. Chosen so the shared-pool ratio
# sits near the 8:2 surface's theoretical 4.0 rather than at the bottom of the draw's tail: this seed
# measures 61 requests on the 8-id host against 15 on the 2-id host (4.07), with the profile's 14.
# Measured by a seed sweep, not assumed; the other candidates ran 2.46 to 6.64.
PICK_SEED = 42

# What one answered request costs on the fake clock. The value is arbitrary; that it is *fixed* is
# the point — a run then ends after the same number of requests whatever else the machine is doing.
SLOT_S = 0.01


class _SlotClock:
    """A `time` module for `batchsoak` that advances only when a request is answered (#225).

    The mode's loop bound is wall time, so under a loaded suite the run issued fewer requests, and a
    different number of requests means a different slice of the picker's sequence — which is what made
    a per-server ratio drift between 1.73 and 9.57 on identical fixtures. Here every request costs the
    same amount of clock time, so the run's request count is a property of the fixture. It is also
    what the fairness mode is actually claiming: equal workers, so equal offered load.
    """

    def __init__(self, step: float = SLOT_S) -> None:
        self.step = step
        self.now = 0.0

    def tick(self) -> None:
        self.now += self.step

    def monotonic(self) -> float:
        return self.now

    def perf_counter(self) -> float:
        # Only the warm-up sweep reads this, and these fixtures turn the warm-up off.
        return time.perf_counter()


class _SeededRandom:
    """The `random` namespace `batchsoak` sees, with the seed the tool cannot be given (#225).

    Patching `batchsoak.random` rather than the stdlib module's attribute: the run asks for
    `random.Random()` with no argument, so this is what has to hold the seed, and no other code in the
    process gets a seeded generator through it.
    """

    def __init__(self, seed: int) -> None:
        self.seed = seed

    # `Random` keeps the stdlib's name and capitalisation: the run calls `random.Random()` and this is
    # the namespace it reads.
    def Random(self, seed: int | None = None) -> random.Random:
        return random.Random(self.seed if seed is None else seed)


class _LaneStub:
    """Answers instantly; server B refuses everything so a lane leak is visible in A's stats.

    With a clock attached the stub stops sleeping: the fixed cost the clock charges per request is
    what makes the run's shape, and `asyncio.sleep(0)` keeps two workers in strict alternation rather
    than letting one issue the whole run.
    """

    def __init__(self, models: list[ModelSpec], *, fail_prefix: str | None = "srvB/",
                 clock: _SlotClock | None = None) -> None:
        self._models = models
        self.fail_prefix = fail_prefix
        self.clock = clock
        self.ids: list[str] = []
        self.inflight = 0
        self.max_inflight = 0

    async def list_models(self) -> list[ModelSpec]:
        return list(self._models)

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        return await self.send_feature(spec, feature="warm", body={}, stream=stream)

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        self.ids.append(spec.id)
        if self.clock is None:
            await asyncio.sleep(0.01)  # a real request holds a slot; workers must interleave
        else:
            self.clock.tick()
            await asyncio.sleep(0)     # yield the loop, without costing real time
        self.inflight -= 1
        fails = self.fail_prefix is not None and spec.id.startswith(self.fail_prefix)
        return Outcome(spec.id, "/v1/chat/completions", not fails, 503 if fails else 200, 10,
                       error="queue_full" if fails else None)


def _deterministic(monkeypatch: pytest.MonkeyPatch, client: _LaneStub,
                   *, seed: int = PICK_SEED) -> _SlotClock:
    """Give the run the two inputs it cannot be given: a seed and a clock (#225).

    Test-only. `scripts/loadtest/` is untouched — making a real soak reproducible is #250's feature.
    """
    clock = _SlotClock()
    client.clock = clock
    monkeypatch.setattr(batchsoak, "time", clock)
    monkeypatch.setattr(batchsoak, "random", _SeededRandom(seed))
    return clock


def _kwargs(**over) -> dict:
    base = {
        "duration": 1.0, "concurrency": 2, "prompt": "p", "stream": False, "report_interval": 0.25,
        "delay": 0.01, "jitter": 0.0, "sticky_min": 2, "sticky_max": 3, "max_tokens": 24,
        "warm_up": False, "burst_every": 0.0, "burst_k": 2, "quiet": 0.1, "drain_grace": 1.0,
        "weighted": False, "model_filter": None, "cool_off": 0.0, "cool_off_after": 3,
        "lane_pin": "qualified",
    }
    base.update(over)
    return base


def _server_of(model_id: str) -> str:
    return model_id.split("/", 1)[0]


# --------------------------------------------------------------------------- lane building
def test_build_lanes_groups_by_server_and_spreads_profiles():
    lanes = build_lanes(POOL)
    assert [lane.server for lane in lanes] == ["srvA", "srvB"]
    assert {m.id for m in lanes[0].targets} == {m.id for m in A} | {PROFILE.id}
    assert {m.id for m in lanes[1].targets} == {m.id for m in B}
    # A profile belongs to no server lane: it is spread round-robin so lane counts stay equal, and
    # its offered load is attributed to the lane that issued it, not to a server it may not run on.
    assert PROFILE in lanes[0].targets and PROFILE not in lanes[1].targets
    assert build_lanes([*A, *B]) == [Lane(server="srvA", targets=A), Lane(server="srvB", targets=B)]
    assert build_lanes([PROFILE]) == []  # profiles only: there is no server to build a lane from


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port



async def test_list_models_reads_the_created_zero_profile_sentinel():
    """Lane membership depends on telling a server's ids from a virtual profile's (#200).

    `GET /v1/models` carries no capability flag for a profile, so the tool reads the router's
    `created: 0` sentinel. Pinned against a mock engine on both sides: a concrete model's epoch
    timestamp and an entry with no `created` key at all must not be mistaken for a profile.
    """
    app = FastAPI(openapi_version=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [
            {"id": "srvA/tiny-0.8b", "object": "model", "owned_by": "srvA", "created": 1793107008},
            {"id": "admin/fast", "object": "model", "owned_by": "admin", "created": 0},
            {"id": "srvB/bge-embed", "object": "model", "owned_by": "srvB"},  # no created key
        ]}

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    try:
        client = RouterClient(f"http://127.0.0.1:{port}", "k", timeout=15.0)
        try:
            specs = await client.list_models()
            by_id = {spec.id: spec for spec in specs}
            assert not by_id["srvA/tiny-0.8b"].profile  # a real epoch timestamp is a concrete model
            assert by_id["admin/fast"].profile  # created: 0 → a virtual profile
            assert not by_id["srvB/bge-embed"].profile  # an absent key is not the sentinel
        finally:
            await client.aclose()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)


# --------------------------------------------------------------------------- the fairness behaviour
async def test_fair_lanes_balance_offered_load_on_an_id_skewed_surface(capsys, monkeypatch):
    """The point of the mode: equal workers per server, whatever the id count (#200)."""
    client = _LaneStub(POOL)
    _deterministic(monkeypatch, client)
    json_io = io.StringIO()
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=1, json_file=json_io))
    assert rc == 0
    out = capsys.readouterr().out
    assert "fairness lanes: 2 server(s) x 1 worker(s) = 2 workers" in out
    assert "[srvA] requests=" in out and "[srvB] requests=" in out
    assert "offered_load per server" in out and "srvA=1/2" not in out  # no admin snapshot: unknown caps

    per_server: dict[str, int] = {}
    for model_id in client.ids:
        per_server[_server_of(model_id)] = per_server.get(_server_of(model_id), 0) + 1
    assert per_server.get("srvA", 0) >= 5 and per_server.get("srvB", 0) >= 5, per_server
    # The band is the mode's claim, and on the fixed clock it is arithmetic rather than timing: every
    # request costs the same amount of the run's time, so two equal workers can only divide the run's
    # 90 requests between them roughly evenly however the machine is loaded — this seed splits them
    # 43:45, a ratio of 0.96. Without the clock this band was missed in a full-suite run (recorded on
    # #225, comment 5440) while the file passed standalone every time.
    ratio = per_server["srvA"] / per_server["srvB"]
    assert 0.5 <= ratio <= 2.0, f"lanes did not equalize an 8:2 id skew: {per_server}"
    assert "admin/fast" in client.ids  # the profile is offered, from its assigned lane

    lines = [json.loads(line) for line in json_io.getvalue().splitlines() if line.strip()]
    assert lines and "lanes" in lines[-1]
    assert lines[-1]["lanes"]["srvA"]["sent"] >= 5 and lines[-1]["lanes"]["srvB"]["sent"] >= 5


async def test_shared_pool_without_the_flag_keeps_the_id_skew(capsys, monkeypatch):
    """The same surface with fairness off must still skew toward the host with more ids — this is the
    behaviour the flag replaces, and it is what makes the balance test above meaningful.

    One worker, deliberately. Two workers draw from one rng, and which worker wins which draw is
    decided by the event loop, so the *split* of a fixed total between the two hosts is not a fixed
    number even with the seed and the clock pinned; the skew this test exists to prove is the pool's
    pick distribution over an 8:2 surface, which one worker reproduces exactly.
    """
    client = _LaneStub(POOL)
    _deterministic(monkeypatch, client)
    rc = await cmd_batchsoak(client, **_kwargs(concurrency=1, delay=0.0))
    assert rc == 0
    out = capsys.readouterr().out
    assert "fairness lanes:" not in out and "[srvA] requests=" not in out
    per_server: dict[str, int] = {}
    for model_id in client.ids:
        per_server[_server_of(model_id)] = per_server.get(_server_of(model_id), 0) + 1
    # The 8:2 surface implies 4.0, and the floor is 2.5 rather than 4 because the pick happens once
    # per sticky phase (`sticky_min=2, sticky_max=3` here): the run's 90 requests are only around 36
    # independent draws, so the seed decides the ratio. On the pinned seed it measures 61:15 = 4.07.
    # The floor is what separates a shared pool from a fair one — `test_fair_lanes_balance…` above
    # pins the other end at 2.0 — and it is now a property of the seed, not of the machine (#225).
    assert per_server["srvA"] / per_server["srvB"] >= 2.5, per_server
    # The other half of the same claim: the host with more ids is offered *more of them*, not merely
    # more requests. Structural, so it holds for any seed.
    offered = {server: {i for i in client.ids if _server_of(i) == server} for server in per_server}
    assert len(offered["srvA"]) > len(offered["srvB"]), offered


async def test_a_lane_never_offers_another_servers_ids(capsys):
    """Server B answers every request with a refusal, so any cross-lane leak shows up as a failure in
    server A's stats (#200): lane isolation is what makes the per-lane numbers mean anything."""
    client = _LaneStub(POOL, fail_prefix="srvB/")
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=1))
    assert rc == 0
    out = capsys.readouterr().out
    assert "[srvA] requests=" in out and "errors: none" in out.split("[srvA] requests=")[1].split("\n")[0]
    assert "[srvB]" in out and "queue_full" in out  # server B's refusals stay in its own lane


async def test_worker_count_is_lanes_times_per_server(capsys):
    """2 lanes x 2 workers = 4 steady workers, and the pool never exceeds that (#200)."""
    client = _LaneStub([*A, *B])
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=2, duration=0.6))
    assert rc == 0
    out = capsys.readouterr().out
    assert "fairness lanes: 2 server(s) x 2 worker(s) = 4 workers" in out
    assert "workers=4 (2 lane(s) x 2)" in out
    assert client.max_inflight <= 4, f"more in flight than the lanes allow: {client.max_inflight}"


async def test_fairness_mode_without_a_concrete_model_is_a_clean_error(capsys):
    client = _LaneStub([PROFILE])
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=1))
    assert rc == 1
    assert "virtual profiles only" in capsys.readouterr().out


async def test_bursts_are_spread_across_lanes(capsys):
    """A collision burst must hit every lane's queue at once, not pile onto the host with most ids."""
    client = _LaneStub([*A, *B])
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=1, duration=1.0, burst_every=0.2,
                                               burst_k=2, delay=0.05, sticky_min=5, sticky_max=8))
    assert rc == 0
    assert "burst of 2 concurrent requests" in capsys.readouterr().out
    assert client.ids  # the run issued traffic; the distribution is _burst_targets' contract


def test_burst_targets_round_robins_lanes_on_distinct_models():
    units: list[tuple[Lane | None, list[ModelSpec]]] = [
        (Lane(server="srvA", targets=A), A), (Lane(server="srvB", targets=B), B),
    ]
    targets = _burst_targets(units, 4, random.Random(3))
    servers = [_server_of(spec.id) for spec, _ in targets]
    assert servers.count("srvA") == 2 and servers.count("srvB") == 2, servers
    assert len(set(servers)) == 2
    assert len({spec.id for spec, _ in targets}) == len(targets)  # distinct models within one burst
    # A lane out of distinct models is skipped rather than shrinking the burst onto the other lane.
    thin = [(Lane(server="srvA", targets=A[:1]), A[:1]), (Lane(server="srvB", targets=B), B)]
    assert len(_burst_targets(thin, 4, random.Random(1))) == 3


class _CapSampler:
    """Admin analytics stand-in (#200): reports each server's capacity, like /analytics/live."""

    def __init__(self, caps: dict[str, int]) -> None:
        self.caps = caps
        self.snapshots = 0

    async def snapshot(self) -> list[dict]:
        self.snapshots += 1
        return [{"name": name, "max_concurrent": cap, "active": 0, "queued": 0,
                 "serving_model": None, "single_model_mode": False}
                for name, cap in self.caps.items()]

    async def aclose(self) -> None:
        pass


async def test_offered_load_ratio_survives_a_run_with_no_checkpoint(capsys):
    """A short run whose `--report-interval` exceeds `--duration` samples no checkpoint at all, so the
    lane ratios used to print "capacity unknown" even with `--admin-token` (#200): the mode's whole
    point is saying which server that equal worker count actually saturates, so one final snapshot is
    taken rather than reporting nothing.
    """
    client = _LaneStub([*A, *B])
    sampler = _CapSampler({"srvA": 1, "srvB": 8})
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=1, duration=0.4,
                                               report_interval=30.0, sampler=sampler))
    assert rc == 0
    out = capsys.readouterr().out
    assert sampler.snapshots >= 1
    assert "srvA=1/1=1.00x" in out and "srvB=1/8=0.12x" in out, out
    assert "capacity unknown" not in out


# --------------------------------------------------------------------------- the lane pin
async def test_lanes_pin_the_qualified_id_and_say_why_bare_pct_was_dropped(capsys):
    """A lane holds its server only through the qualified id (#200, run B13).

    A bare id is scored across every authorized server hosting it, so rewriting a lane's ids would
    hand that lane's load to whichever server wins — and silently ignoring `--bare-pct` would let one
    report claim per-server fairness *and* a bare-id mix at the same time. Server B refuses
    everything here, so a bare leak would also show up as failures in server A's lane.
    """
    client = _LaneStub(POOL, fail_prefix="srvB/")
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=1, bare_pct=100.0))
    assert rc == 0
    out = capsys.readouterr().out
    assert "[lane-pin] --bare-pct 100% ignored" in out, out
    assert "lane-pin 'qualified'" in out
    assert "id form: every request uses the advertised namespaced id" in out  # no id-form split claimed
    assert all("/" in model_id for model_id in client.ids), client.ids  # nothing went on the wire bare
    assert "[srvA] requests=" in out and "errors: none" in out.split("[srvA] requests=")[1].split("\n")[0]


async def test_lane_pin_bare_mixes_forms_inside_lanes_and_says_placement_is_not_pinned(capsys):
    """`--lane-pin bare` is the other reading: mix forms inside lanes and measure the router's choice.

    Lane membership still holds (each worker offers only its lane's ids), so the skew is placement,
    not selection — which is why the report states it rather than leaving the lane columns to imply
    that every request landed on its own server.
    """
    client = _LaneStub(POOL)
    rc = await cmd_batchsoak(client, **_kwargs(per_server_concurrency=1, bare_pct=100.0,
                                               lane_pin="bare"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "[lane-pin]" not in out  # the flag was honoured, not dropped
    assert "lane-pin 'bare'" in out
    assert "id form: every request is sent bare (unqualified)" in out
    assert client.ids and all("/" not in model_id for model_id in client.ids), client.ids


async def test_lane_pin_without_a_lane_is_a_no_op(capsys):
    """Shared-pool runs keep honouring `--bare-pct`; the pin only exists with lanes (#200)."""
    client = _LaneStub(POOL)
    rc = await cmd_batchsoak(client, **_kwargs(concurrency=2, bare_pct=100.0, lane_pin="qualified"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "[lane-pin]" not in out and "lane-pin" not in out
    assert client.ids and all("/" not in model_id for model_id in client.ids), client.ids


# --------------------------------------------------------------------------- CLI wiring
def test_fairness_flags_parse_and_default_to_the_shared_pool():
    parser = _build_parser()
    args = parser.parse_args(["batchsoak", "--api-key", "k"])
    assert args.per_server_concurrency == 0  # every existing run script keeps the shared pool
    assert parser.parse_args(["batchsoak", "--api-key", "k", "--per-server-concurrency", "3"]) \
        .per_server_concurrency == 3
    assert parser.parse_args(["batchsoak", "--api-key", "k", "--fair-server"]) \
        .per_server_concurrency == 1  # the shorthand is N=1
    assert parser.parse_args(["batchsoak", "--api-key", "k"]).lane_pin == "qualified"
    assert parser.parse_args(["batchsoak", "--api-key", "k", "--lane-pin", "bare"]).lane_pin == "bare"
    with pytest.raises(SystemExit):  # an invalid pin
        parser.parse_args(["batchsoak", "--api-key", "k", "--lane-pin", "server"])
    with pytest.raises(SystemExit):  # not a fairness knob on soak/stress: those pools are shared
        parser.parse_args(["soak", "--api-key", "k", "--fair-server"])
    with pytest.raises(SystemExit):
        parser.parse_args(["soak", "--api-key", "k", "--lane-pin", "bare"])
    with pytest.raises(SystemExit):
        parser.parse_args(["stress", "--api-key", "k", "--per-server-concurrency", "2"])
