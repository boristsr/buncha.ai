"""#93 batchsoak: warm-up sweep, sticky batch-affinity phases, cool-off eviction, quiet drain,
per-server attribution.

Same stub-client technique as test_loadtest_soak_hardening — no live router, no sockets. batchsoak
semantics are inherently about *time* (sticky windows, burst scheduling, drain), so these tests run
the real clock with short windows rather than mocking it away.

#113 adds the pool contract: embedding-flagged models are pool-eligible (warm-up covers them, the
sticky/burst phases drive them with a two-item batch `input`), and only an empty surface exits 1.

#182 adds the Retry-After deferral contract: a refusal hinting `Retry-After` within
`retry_after_max` is waited out and re-issued ONCE; only the final outcome books cool-off/stats, so
a deferral a compliant client honored never counts as a phase failure (hint above the cap, or
`retry_after_max=0`, keeps the pre-#182 book-immediately behavior).

#363 adds the phase-shape contract: `--pool-phase` makes the batch phase SHARED by a unit's workers
(one resident model per pool or lane, one switch per phase boundary rather than per worker),
`--phase-seconds` ends a phase on the clock so a slow engine still moves between models while the
request-count budget never fires (the request form stays the default, so seeded runs stay comparable),
and `engine_model_changes` counts `serving_model` changes read from the analytics snapshot so a report
saying `model_switches=0` cannot be read as "the machine was steady".
"""
from __future__ import annotations

import asyncio
import io
import json
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import pytest  # noqa: E402
from scripts.loadtest.batchsoak import cmd_batchsoak, size_weight  # noqa: E402
from scripts.loadtest.client import ModelSpec, Outcome  # noqa: E402
from scripts.loadtest.run import _build_parser  # noqa: E402

# Long set (#354): 12.8 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow

A = ModelSpec(id="srvA/tiny-0.8b")
B = ModelSpec(id="srvA/mid-9b")
C = ModelSpec(id="srvB/heavy-35b")
DEAD = ModelSpec(id="srvB/dead-model")
CHAT = [A, B, C]


class _StubClient:
    """Records every call tagged by phase (warm / steady / burst); optionally 502s chosen ids."""

    def __init__(self, models: list[ModelSpec], fail_ids: tuple[str, ...] = (), slow: float = 0.0) -> None:
        self._models = models
        self._fail_ids = fail_ids
        self._slow = slow
        self.calls: list[tuple[str, str]] = []  # (model_id, feature)

    async def list_models(self) -> list[ModelSpec]:
        return list(self._models)

    def _outcome(self, spec: ModelSpec, endpoint: str, latency: int) -> Outcome:
        if spec.id in self._fail_ids:
            return Outcome(spec.id, endpoint, False, 502, latency, error="upstream_error")
        return Outcome(spec.id, endpoint, True, 200, latency)

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        self.calls.append((spec.id, "warm"))
        if self._slow:
            await asyncio.sleep(self._slow)
        return self._outcome(spec, "/v1/chat/completions", 5)

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        self.calls.append((spec.id, feature))
        if self._slow:
            await asyncio.sleep(self._slow)
        return self._outcome(spec, "/v1/chat/completions", 7)


class _GatedClient(_StubClient):
    """One send_feature stays in-flight until `release` is set — the quiet-drain probe."""

    def __init__(self, models: list[ModelSpec]) -> None:
        super().__init__(models)
        self.release = asyncio.Event()

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        self.calls.append((spec.id, feature))
        await self.release.wait()
        return self._outcome(spec, "/v1/chat/completions", 7)


class _StubSampler:
    """Duck-typed LiveSampler: canned /admin/api/v1/analytics/live rows."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.snapshots = 0
        self.closed = False

    async def snapshot(self) -> list[dict]:
        self.snapshots += 1
        return [dict(row) for row in self._rows]

    async def aclose(self) -> None:
        self.closed = True


class _BlipSampler(_StubSampler):
    async def snapshot(self) -> list[dict]:
        self.snapshots += 1
        raise RuntimeError("admin api unreachable")


class _SwitchingSampler(_StubSampler):
    """Analytics rows whose `serving_model` rotates (#363): the machine swapped between checkpoints
    even though the client never switched — exactly the report/ledger mismatch that hid the
    2026-11-05 churn (99 transitions behind a report claiming `model_switches=0`)."""

    def __init__(self, rows: list[dict], models: list[str]) -> None:
        super().__init__(rows)
        self._models = models

    async def snapshot(self) -> list[dict]:
        rows = await super().snapshot()
        if rows:
            rows[0]["serving_model"] = self._models[(self.snapshots - 1) % len(self._models)]
        return rows


class _HintedClient(_StubClient):
    """Refusal-with-Retry-After stub (#182): models in `always` 503 with the hint on every call;
    on the other models only the FIRST call refuses — the re-issue answers 200."""

    def __init__(self, models: list[ModelSpec], hint_s: float, always: frozenset[str] = frozenset()) -> None:
        super().__init__(models)
        self.hint_s = hint_s
        self.always = always
        self.tries: dict[str, int] = {}

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        self.calls.append((spec.id, feature))
        self.tries[spec.id] = self.tries.get(spec.id, 0) + 1
        if spec.id in self.always or self.tries[spec.id] == 1:
            return Outcome(spec.id, "/v1/chat/completions", False, 503, 5,
                           error="model_warming", retry_after_s=self.hint_s)
        return Outcome(spec.id, "/v1/chat/completions", True, 200, 5)


def _kwargs(**over) -> dict:
    base = {
        "duration": 0.6, "concurrency": 1, "prompt": "p", "stream": False, "report_interval": 10.0,
        "delay": 0.01, "jitter": 0.0, "sticky_min": 3, "sticky_max": 4, "max_tokens": 24,
        "warm_up": False, "burst_every": 0.0, "burst_k": 2, "quiet": 0.1, "drain_grace": 1.0,
        "weighted": False, "model_filter": None, "cool_off": 0.0, "cool_off_after": 3,
    }
    base.update(over)
    return base


def _calls_of(client: _StubClient, feature: str) -> list[str]:
    return [mid for mid, f in client.calls if f == feature]


def _runs(ids: list[str]) -> list[list[str]]:
    """Run-length-encode a request sequence into consecutive same-model phases."""
    groups: list[list[str]] = []
    for mid in ids:
        if groups and groups[-1][-1] == mid:
            groups[-1].append(mid)
        else:
            groups.append([mid])
    return groups


def _final(out: str, key: str) -> int:
    m = re.findall(rf"{key}=\s*(\d+)", out)  # \s*: checkpoint lines pad the numeric fields
    assert m, f"{key} missing from:\n{out}"
    return int(m[-1])


# --------------------------------------------------------------------------- pure helpers
def test_size_weight_tiers():
    assert size_weight("2080ti/qwen3.5-0.8b") == 3
    assert size_weight("gemma-4-e2b") == 3  # "2b" hint → small tier
    assert size_weight("Qwen3.5-2B") == 3  # case-insensitive
    assert size_weight("2080ti/qwen/qwen3.5-9b") == 2
    assert size_weight("gemma-4-e4b") == 2
    assert size_weight("box-d-omlx/qwen3.6-35b-a3b-mtp@q6_k") == 1  # max hint wins
    assert size_weight("gpt-oss-120b") == 1
    assert size_weight("admin/fast") == 2  # profile id, no size hint → mid
    assert size_weight("phi-4-mini") == 2  # "4-" is not a size hint


def test_batchsoak_parser_flags():
    args = _build_parser().parse_args(["batchsoak", "--api-key", "sk-lr-x"])
    assert args.command == "batchsoak"
    assert args.warm_up is True and args.weighted is True
    assert args.concurrency == 2 and args.sticky_min == 15 and args.sticky_max == 28
    assert args.burst_every == 300.0 and args.burst_k == 4
    assert args.quiet == 30.0 and args.drain_grace == 120.0 and args.max_tokens == 24
    assert args.retry_after_max == 30.0  # #182: default cap for wait-and-retry-once on refusal hints

    args = _build_parser().parse_args(
        ["batchsoak", "--api-key", "k", "--no-warmup", "--no-weight", "--burst-every", "0",
         "--retry-after-max", "0", "--json-out", "/tmp/opencode/bs.jsonl"]
    )
    assert args.warm_up is False and args.weighted is False and args.burst_every == 0.0
    assert args.retry_after_max == 0.0  # #182: 0 restores the pre-#182 book-every-refusal client
    assert args.json_out == "/tmp/opencode/bs.jsonl"

    # #363: both default to today's shape, so an existing run script draws the same run it drew before.
    assert args.pool_phase is False and args.phase_seconds == 0.0
    args = _build_parser().parse_args(
        ["batchsoak", "--api-key", "k", "--pool-phase", "--phase-seconds", "120"]
    )
    assert args.pool_phase is True and args.phase_seconds == 120.0


# --------------------------------------------------------------------------- warm-up + sticky
async def test_batchsoak_warms_every_model_once_then_keeps_sticky_phases(capsys):
    client = _StubClient(CHAT, slow=0.005)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=0.5, quiet=0.1, delay=0.01, warm_up=True, sticky_min=3, sticky_max=4, weighted=True,
    ))
    assert rc == 0
    out = capsys.readouterr().out
    assert "warm-up done: 3/3 ok" in out

    warm = _calls_of(client, "warm")
    assert warm == [A.id, B.id, C.id]  # one sequential warm request per chat model, in order

    runs = _runs(_calls_of(client, "steady"))
    assert len(runs) >= 3, runs  # sticky phases: few switches, not per-request randomization
    assert all(len(run) >= 3 for run in runs[:-1]), runs  # every complete phase ≥ sticky_min
    assert all(set(run) <= {A.id, B.id, C.id} for run in runs)
    assert _final(out, "model_switches") == len(runs) - 1  # every run boundary was one counted switch


# --------------------------------------------------------------------------- outage hardening
async def test_batchsoak_cools_off_a_dead_model_and_switches_the_worker_off_it(capsys):
    client = _StubClient([*CHAT, DEAD], fail_ids=(DEAD.id,), slow=0.005)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=1.0, quiet=0.1, cool_off=0.3, cool_off_after=1,
    ))
    assert rc == 0
    out = capsys.readouterr().out
    assert f"[cool-off] {DEAD.id}" in out

    steady = _calls_of(client, "steady")
    dead = sum(1 for mid in steady if mid == DEAD.id)
    live = len(steady) - dead
    assert dead >= 1 and live >= 5  # the dead model is still measured…
    assert dead <= max(4, len(steady) // 4)  # …but cool-off + forced switch keep it a minority of the run
    assert _final(out, "cool_off_events") >= 1
    assert _final(out, "drain_abandoned") == 0


# --------------------------------------------------------------------------- quiet drain
async def test_batchsoak_quiet_drain_lands_an_inflight_request_instead_of_cancelling_it(capsys):
    """A request issued before the quiet window lands *after* the deadline and is still counted.

    A cancelled client request would never reach stats.record — seeing it as a *success* is the
    proof that the drain waits for in-flight work instead of severing it.
    """
    client = _GatedClient(CHAT)

    async def release_after(delay: float) -> None:
        await asyncio.sleep(delay)
        client.release.set()

    releaser = asyncio.create_task(release_after(0.6))  # in-flight across quiet (0.3) AND deadline (0.4)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=0.4, quiet=0.1, drain_grace=3.0, sticky_min=50, sticky_max=50, delay=0.0,
    ))
    await releaser
    assert rc == 0
    out = capsys.readouterr().out
    assert _calls_of(client, "steady")  # exactly the one in-flight request was issued
    assert "requests=1  success=1" in out  # it LANDED (a cancelled request never reaches stats.record)
    assert _final(out, "drain_abandoned") == 0


async def test_batchsoak_bursts_fire_on_schedule_not_back_to_back(capsys):
    client = _StubClient(CHAT, slow=0.005)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=1.0, quiet=0.25, burst_every=0.3, burst_k=2,
        sticky_min=100, sticky_max=100,  # steady worker stays on one model; bursts are the only switches
    ))
    assert rc == 0
    burst = _calls_of(client, "burst")
    # schedule: 0.3s and 0.6s fire; the third (0.9s) falls past the issue deadline (0.75s) and is skipped.
    assert len(burst) == 4, burst  # exactly two bursts of burst_k=2 — no schedule pile-up
    assert burst[0] != burst[1] and burst[2] != burst[3]  # each burst hits two DISTINCT models → collisions
    assert _calls_of(client, "steady")  # steady traffic kept flowing between bursts


# --------------------------------------------------------------------------- admin attribution
async def test_batchsoak_admin_attribution_prints_server_lines_and_counts_queue_episodes(capsys):
    sampler = _StubSampler([
        {"name": "srvA", "active": 2, "queued": 1, "serving_model": A.id, "single_model_mode": True, "deleted": False},
        {"name": "srvB", "active": 0, "queued": 0, "serving_model": None, "single_model_mode": True, "deleted": False},
        {"name": "gone-server", "active": 0, "queued": 0, "serving_model": None, "single_model_mode": False, "deleted": True},
    ])
    sink = io.StringIO()  # in-memory stand-in for the --json-out handle run.py main opens (ASYNC230)
    rc = await cmd_batchsoak(
        _StubClient(CHAT, slow=0.005), sampler=sampler, json_file=sink, **_kwargs(
            duration=0.6, quiet=0.1, report_interval=0.15,
        )
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "[servers]" in out
    assert "srvA: active=2 queued=1" in out
    assert f"serving={A.id}" in out and "single_model=true" in out
    assert "gone-server" not in out  # deleted rows are filtered out of attribution
    assert "[servers final]" in out
    assert _final(out, "queue_episodes") >= 1  # every snapshot had srvA queueing
    assert sampler.snapshots >= 2 and sampler.closed

    lines = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert lines and all("servers" in line for line in lines)
    servers = lines[-1]["servers"]
    assert set(servers) == {"srvA", "srvB"}
    assert servers["srvA"]["queued"] == 1 and servers["srvA"]["single_model"] is True


async def test_batchsoak_attribution_blip_does_not_stop_the_load_half(capsys):
    sampler = _BlipSampler([])
    client = _StubClient(CHAT, slow=0.005)
    rc = await cmd_batchsoak(client, sampler=sampler, **_kwargs(duration=0.6, quiet=0.1, report_interval=0.15))
    assert rc == 0
    out = capsys.readouterr().out
    assert "[attribution blip] RuntimeError" in out
    assert _calls_of(client, "steady")  # load kept running while the admin API was unreachable
    assert _final(out, "queue_episodes") == 0
    assert sampler.closed


# --------------------------------------------------------------------------- jsonl + failure modes
async def test_batchsoak_json_out_writes_parseable_checkpoint_lines():
    sink = io.StringIO()  # in-memory stand-in for the --json-out handle run.py main opens (ASYNC230)
    client = _StubClient(CHAT, slow=0.005)
    rc = await cmd_batchsoak(client, json_file=sink, **_kwargs(
        duration=0.5, quiet=0.1, report_interval=0.15, burst_every=0.3, burst_k=2,
    ))
    assert rc == 0
    lines = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert len(lines) >= 2  # at least one checkpoint + the final line
    final = lines[-1]
    for key in ("t", "sent", "ok", "by_status", "by_model", "lat_ms_p50", "model_switches",
                "queue_episodes", "cool_off_events", "stall_guard_trips", "by_fault", "servers"):
        assert key in final, key
    assert sum(final["by_model"].values()) == final["sent"]  # per-model attribution covers every request
    assert final["servers"] == {}  # no --admin-token → purely client-side run
    assert _calls_of(client, "burst")  # json mirrors a run that had both steady and burst phases


async def test_batchsoak_without_any_models_exits_1(capsys):
    client = _StubClient([])  # #113: embeddings models are now pool-eligible — only an empty surface fails
    assert await cmd_batchsoak(client, **_kwargs()) == 1
    assert "no models advertised" in capsys.readouterr().out


async def test_batchsoak_unreachable_router_reports_cleanly(capsys):
    class _Boom:
        async def list_models(self):
            raise ConnectionError("unreachable")

    assert await cmd_batchsoak(_Boom(), **_kwargs()) == 1
    assert "model enumeration failed" in capsys.readouterr().out


# --------------------------------------------------------------------------- #113: embeddings in the soak pool
EMBED = ModelSpec(id="srvA/bge-m3", owned_by="srvA", embedding=True)


class _BodyRecordingClient(_StubClient):
    """Records the request bodies send_feature dispatches, so route shapes can be asserted."""

    def __init__(self, models: list[ModelSpec]) -> None:
        super().__init__(models)
        self.bodies: list[tuple[str, dict]] = []

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        self.bodies.append((spec.id, dict(body)))
        return await super().send_feature(spec, feature=feature, body=body, stream=stream)


async def test_batchsoak_warms_and_soaks_embedding_models(capsys):
    """Embedding-flagged models enter the pool like any other: warmed, picked, reported."""
    client = _BodyRecordingClient([A, EMBED])
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=0.5, quiet=0.1, sticky_min=1, sticky_max=1, warm_up=True, weighted=False, delay=0.01,
    ))
    out = capsys.readouterr().out
    assert rc == 0
    assert "1 chat, 1 embedding" in out  # the header splits the pool by route
    assert EMBED.id in [mid for mid, f in client.calls if f == "warm"]  # warm-up sweep covers them too
    assert EMBED.id in _calls_of(client, "steady")  # sticky 1..1 forces alternation across the 2-model pool
    assert f"{EMBED.id}=" in out  # final by_model attribution counts the embedding model's requests


async def test_batchsoak_embedding_requests_carry_batch_list_input(capsys):
    """On the embeddings route the batch semantics live in the body: a two-item list `input`."""
    client = _BodyRecordingClient([A, EMBED])
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=0.4, quiet=0.1, sticky_min=1, sticky_max=1, weighted=False, delay=0.01,
    ))
    assert rc == 0
    embed_bodies = [b for sid, b in client.bodies if sid == EMBED.id]
    assert embed_bodies  # embeddings rode the sticky phases
    for body in embed_bodies:
        assert body == {"model": EMBED.id, "input": ["p", "p"]}  # no chat fields on the embeddings route
    chat_bodies = [b for sid, b in client.bodies if sid == A.id]
    assert chat_bodies and all("messages" in b and b["max_tokens"] == 24 for b in chat_bodies)


# --------------------------------------------------------------------------- #182 Retry-After deferral
def _jsonl_final(sink: io.StringIO) -> dict:
    return [json.loads(line) for line in sink.getvalue().splitlines()][-1]


async def test_batchsoak_waits_a_retry_after_hint_and_reissues_once_as_a_success():
    """A 503 refusal carrying a Retry-After within the cap is a scheduled deferral: batchsoak
    waits the hint and re-issues the SAME logical request once. The recovered request counts once
    as a success, and — because only the final outcome books cool-off/stats — the escalating ladder
    (armed here at cool_off_after=1) never advances."""
    sink = io.StringIO()  # in-memory stand-in for the --json-out handle run.py main opens (ASYNC230)
    client = _HintedClient([A], hint_s=0.05)
    rc = await cmd_batchsoak(client, json_file=sink, **_kwargs(
        duration=1.5, quiet=0.2, delay=0.05, warm_up=False,
        sticky_min=1, sticky_max=1, cool_off=10.0, cool_off_after=1,
    ))
    assert rc == 0
    final = _jsonl_final(sink)
    assert final["sent"] >= 2  # several logical requests ran; only the first met the refusal
    assert final["ok"] == final["sent"]  # the deferral recovered: nothing booked as a failure
    assert final["retry_after_waits"] == 1 and final["retry_after_recovered"] == 1
    assert final["cool_off_events"] == 0  # a honored deferral must not advance the outage ladder
    assert client.tries[A.id] == final["sent"] + 1  # exactly one extra wire attempt, nothing more


async def test_batchsoak_does_not_retry_a_hint_above_the_cap():
    """999 s is outside the 30 s cap: batchsoak keeps the pre-#182 accounting for it — the refusal
    books immediately (cool-off ladder advances) and no doubled attempt is issued."""
    sink = io.StringIO()
    client = _HintedClient([A], hint_s=999.0)
    rc = await cmd_batchsoak(client, json_file=sink, **_kwargs(
        duration=1.0, quiet=0.2, delay=0.05, warm_up=False,
        sticky_min=1, sticky_max=1, cool_off=10.0, cool_off_after=1,
    ))
    assert rc == 0
    final = _jsonl_final(sink)
    assert final["retry_after_waits"] == 0 and final["retry_after_recovered"] == 0
    assert client.tries[A.id] == final["sent"]  # every logical request issued exactly once
    assert final["ok"] == final["sent"] - 1  # the out-of-cap refusal booked, as before
    assert final["cool_off_events"] >= 1  # the outage ladder advanced on the booked failure


async def test_batchsoak_retry_after_max_zero_disables_the_deferral_path():
    """--retry-after-max 0 restores the worst-case client: an in-cap hint is ignored, the refusal
    books, and the ladder advances."""
    sink = io.StringIO()
    client = _HintedClient([A], hint_s=0.05)
    rc = await cmd_batchsoak(client, json_file=sink, **_kwargs(
        duration=1.0, quiet=0.2, delay=0.05, warm_up=False,
        sticky_min=1, sticky_max=1, cool_off=10.0, cool_off_after=1, retry_after_max=0.0,
    ))
    assert rc == 0
    final = _jsonl_final(sink)
    assert final["retry_after_waits"] == 0 and final["retry_after_recovered"] == 0
    assert client.tries[A.id] == final["sent"]  # no re-issues
    assert final["ok"] == final["sent"] - 1  # the refusal booked as a phase failure
    assert final["cool_off_events"] >= 1


# --------------------------------------------------------------------------- #363: shared batch phase
async def test_batchsoak_pool_phase_holds_one_model_for_every_worker(capsys):
    """`--pool-phase`: the unit's workers serve ONE model and move together (#363).

    Per-worker stickiness offers `concurrency` many models at once, which is what makes a
    single-model-mode server swap on nearly every admission. Here the request trace must group into
    phases at least the shared budget long, and one phase boundary must book exactly one switch —
    not one per worker.
    """
    client = _StubClient(CHAT, slow=0.005)
    sink = io.StringIO()
    rc = await cmd_batchsoak(client, json_file=sink, **_kwargs(
        duration=0.8, quiet=0.1, concurrency=3, pool_phase=True,
        sticky_min=3, sticky_max=4, delay=0.01,
    ))
    assert rc == 0
    out = capsys.readouterr().out
    runs = _runs(_calls_of(client, "steady"))
    assert len(runs) >= 2, runs  # the shared phase moved while the run was live
    assert all(len(run) >= 3 for run in runs[:-1]), runs  # no worker jumped ahead of the phase
    assert _final(out, "model_switches") == len(runs) - 1  # one switch per phase boundary
    # The shape is recorded in the report, because it decides what every other number means.
    assert _jsonl_final(sink)["phase"] == {"shared": True, "seconds": 0.0, "request_budget": [3, 4]}
    assert "--pool-phase" in out  # header + final summary both state which shape ran


async def test_batchsoak_pool_phase_moves_off_a_cooling_model_together(capsys):
    """Cool-off forces the shared phase off a dying model (#94 × #363), not just the one worker."""
    client = _StubClient([*CHAT, DEAD], fail_ids=(DEAD.id,), slow=0.005)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=1.0, quiet=0.1, concurrency=3, pool_phase=True,
        sticky_min=1, sticky_max=1, cool_off=0.3, cool_off_after=1, delay=0.01,
    ))
    assert rc == 0
    out = capsys.readouterr().out
    assert f"[cool-off] {DEAD.id}" in out
    steady = _calls_of(client, "steady")
    dead = sum(1 for mid in steady if mid == DEAD.id)
    assert dead <= 3, steady  # the whole unit leaves; it does not hammer on three budgets
    assert len(steady) - dead >= 5  # the live models kept being served
    assert _final(out, "model_switches") >= 1


async def test_batchsoak_phase_seconds_ends_a_phase_the_request_budget_never_reaches(capsys):
    """The clock form (#363) end phases a slow engine can never complete in request counts.

    The 2026-11-05 run asked for 30..60 requests per phase, served ~23 per worker in 1 200 s, and so
    reported `model_switches=0` over a ledger with 99 model transitions. `sticky=100` reproduces that
    "budget never fires" shape in miniature; `--phase-seconds` is what makes the phases end anyway.
    """
    client = _StubClient(CHAT, slow=0.05)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=0.9, quiet=0.1, concurrency=1, delay=0.0,
        sticky_min=100, sticky_max=100, phase_seconds=0.15,
    ))
    assert rc == 0
    out = capsys.readouterr().out
    steady = _calls_of(client, "steady")
    assert steady
    assert len(_runs(steady)) >= 2, steady
    assert _final(out, "model_switches") >= 1  # phases ended without reaching the request budget


async def test_batchsoak_request_budget_is_still_the_default_shape(capsys):
    """The regression guard for #363's "existing runs stay comparable": no flags, no clock phases.

    Same slow-engine shape as the test above with `--phase-seconds` absent: the 100-request budget is
    the only phase end, so nothing switches — the run a pre-#363 `--seed` script would have produced.
    """
    client = _StubClient(CHAT, slow=0.05)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=0.9, quiet=0.1, concurrency=1, delay=0.0, sticky_min=100, sticky_max=100,
    ))
    assert rc == 0
    steady = _calls_of(client, "steady")
    assert steady and _runs(steady) == [steady]  # one phase for the whole run
    assert _final(capsys.readouterr().out, "model_switches") == 0


async def test_batchsoak_pool_phase_on_the_clock_moves_the_whole_pool_together(capsys):
    """`--pool-phase --phase-seconds`: one resident model per phase, the pool moving on the clock."""
    client = _StubClient(CHAT, slow=0.02)
    rc = await cmd_batchsoak(client, **_kwargs(
        duration=0.8, quiet=0.1, concurrency=3, delay=0.0, pool_phase=True,
        sticky_min=100, sticky_max=100, phase_seconds=0.2,
    ))
    assert rc == 0
    out = capsys.readouterr().out
    runs = _runs(_calls_of(client, "steady"))
    assert len(runs) >= 2, runs  # the clock moved the pool although no worker reached 100 requests
    assert all(len(run) >= 3 for run in runs[:-1]), runs  # three workers, one model at a time
    assert _final(out, "model_switches") == len(runs) - 1


# --------------------------------------------------------------------------- #363: the machine's counter
async def test_batchsoak_counts_engine_model_changes_from_the_analytics_snapshot(capsys):
    """`engine_model_changes` (#363): the machine's transitions, so `switches=0` cannot read as "no churn"."""
    sampler = _SwitchingSampler(
        [{"name": "srvA", "active": 1, "queued": 0, "serving_model": A.id,
          "single_model_mode": True, "deleted": False}],
        [A.id, B.id, C.id],
    )
    sink = io.StringIO()
    rc = await cmd_batchsoak(_StubClient(CHAT, slow=0.005), sampler=sampler, json_file=sink,
                             **_kwargs(duration=0.9, quiet=0.1, report_interval=0.15,
                                       sticky_min=100, sticky_max=100))
    assert rc == 0
    out = capsys.readouterr().out
    assert _final(out, "engine_model_changes") >= 2  # A→B→C… across the checkpoints
    assert _final(out, "model_switches") == 0  # the client offered ONE model throughout: the 2026-11-05 reading
    assert "engine_model_changes=" in out  # rides the checkpoint line, not only the tail
    assert _jsonl_final(sink)["engine_model_changes"] >= 2


async def test_batchsoak_without_admin_token_does_not_report_an_unmeasured_zero(capsys):
    """No `--admin-token` → no server-side counter printed: absence of a measurement is not a zero."""
    sink = io.StringIO()
    rc = await cmd_batchsoak(_StubClient(CHAT, slow=0.005), json_file=sink,
                             **_kwargs(duration=0.5, quiet=0.1, report_interval=0.15))
    assert rc == 0
    assert "engine_model_changes=" not in capsys.readouterr().out
    assert _jsonl_final(sink)["engine_model_changes"] == 0  # present for schema stability, and 0 like `servers`
