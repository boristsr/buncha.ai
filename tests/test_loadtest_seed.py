"""#250: `--seed` on the load-test modes, so a report can be re-run and compared.

Every mode that picks a model at random built its generator with `random.Random()` and gave the caller no
way to seed it, so two runs of one command over one surface drew different sequences. That is what made a
soak report impossible to reproduce — and it is why #225's shared-pool assertion needed a floor of 2.5
against a distribution measured from 1.83 to 9.57: the run's shape was not an input.

What is pinned here:

* `--seed` exists on the four modes that draw (`random`, `stress`, `soak`, `batchsoak`) and on none that
  does not: `realtime` asks the same question in the same order, so a seed there would be a knob that
  silently does nothing;
* the default is still no seed — an absent flag keeps today's unseeded draw, so nobody's soak quietly
  starts measuring one fixed sequence;
* a given seed makes the request sequence identical, and it covers **every** draw a mode makes: model
  picks, the sticky-phase lengths, the jitter gaps, the `--stream-pct` and `--bare-pct` coin flips — one
  generator, so reproducing the picks means reproducing the run. Burst targets come from that generator
  too, but a burst fires at a point fixed in real seconds, so these fixtures leave the burst loop off
  rather than compare a scheduling detail;
* no seed still varies between two runs;
* the header says which of the two happened, including when it is the unseeded case, because a report
  that is silent about its seed reads like a reproducible one and is not.

`cmd_batchsoak` bounds itself by wall time, so its seeded runs need a clock as well as a seed: the clock
makes the number of requests a property of the fixture, and the seed makes the sequence one. `random` and
`stress` take a request count, so they need neither. No router, no sockets — the stub-client technique of
`test_loadtest_stream_mix.py`.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest.batchsoak import cmd_batchsoak  # noqa: E402
from scripts.loadtest.client import ModelSpec, Outcome  # noqa: E402
from scripts.loadtest.commands import _seed_note, cmd_random, cmd_soak, cmd_stress  # noqa: E402
from scripts.loadtest.run import _build_parser  # noqa: E402

MODELS = [ModelSpec(id=f"srv{i % 2}/m{i}-0.8b", owned_by=f"srv{i % 2}") for i in range(6)]
SEED = 4242

# The modes that draw, and therefore can be seeded. `soak` is here as well as the four the ticket names:
# it picks exactly the way `stress` does, and an unseeded soak is exactly as unreproducible.
SEEDABLE = ("random", "stress", "soak", "batchsoak")
# The modes that draw nothing; a `--seed` on these would be a lie.
UNSEEDABLE = ("list", "probe", "features", "reasoning", "realtime", "secprobe")


class _Stub:
    """A router that answers instantly and remembers what it was asked, in order."""

    def __init__(self, clock: _SlotClock | None = None) -> None:
        self.ids: list[str] = []
        self.clock = clock

    async def list_models(self) -> list[ModelSpec]:
        return list(MODELS)

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        return await self.send_feature(spec, feature="chat", body={}, stream=stream)

    async def send_feature(self, spec: ModelSpec, *, feature: str, body: dict, stream: bool,
                           capture: bool = False) -> Outcome:
        if self.clock is not None:
            self.clock.tick()
            await asyncio.sleep(0)  # yield the loop without costing the run any real time
        else:
            await asyncio.sleep(0)
        self.ids.append(spec.id)
        return Outcome(spec.id, "/v1/chat/completions", True, 200, 5)


class _SlotClock:
    """A `time` module that advances only when a request is answered (#225's technique).

    `batchsoak` ends its timed phase on wall time, so a run's request count — and therefore how much of
    the pick sequence it consumed — would otherwise depend on how loaded the machine running the test is.
    One fixed cost per request makes the run's shape a property of the fixture instead.
    """

    def __init__(self, step: float = 0.01) -> None:
        self.step = step
        self.now = 0.0

    def tick(self) -> None:
        self.now += self.step

    def monotonic(self) -> float:
        return self.now

    def perf_counter(self) -> float:
        return time.perf_counter()  # only the warm-up sweep reads this, and these runs skip the sweep


def _batch_kwargs(**over) -> dict:
    base = {
        "duration": 0.6, "concurrency": 2, "prompt": "p", "stream": False, "report_interval": 0.3,
        "delay": 0.0, "jitter": 0.0, "sticky_min": 2, "sticky_max": 4, "max_tokens": 24,
        "warm_up": False,
        # Bursts are off in these fixtures on purpose: a burst fires at a point fixed in *real* seconds,
        # so where its requests land among the steady workers' is a scheduling detail rather than a draw,
        # and comparing sequences would then be measuring the machine. Its targets are drawn from the same
        # seeded generator (`rng.sample`), which is the part this feature has to get right.
        "burst_every": 0.0, "burst_k": 2, "quiet": 0.05, "drain_grace": 0.5,
        "weighted": True, "model_filter": None, "cool_off": 0.0, "cool_off_after": 3,
        "lane_pin": "qualified",
    }
    base.update(over)
    return base


async def _run_batch(*, seed: int | None, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One batchsoak run over the stub surface, with a seeded or unseeded generator."""
    clock = _SlotClock()
    client = _Stub(clock=clock)
    monkeypatch.setattr("scripts.loadtest.batchsoak.time", clock)
    rc = await cmd_batchsoak(client, **_batch_kwargs(seed=seed))
    assert rc == 0
    assert len(client.ids) > 20, "the run was too short to compare sequences over"
    return client.ids


# --------------------------------------------------------------------------- the flag
def test_the_seed_flag_is_on_the_modes_that_draw_and_nowhere_else():
    """A mode that draws nothing gets no `--seed`, so the flag never promises what it cannot do."""
    parser = _build_parser()
    for command in SEEDABLE:
        args = parser.parse_args([command, "--seed", "17", "--base-url", "http://x", "--api-key", "k"])
        assert args.seed == 17, command
        assert args.seed is not None, command

    for command in UNSEEDABLE:
        with pytest.raises(SystemExit):
            parser.parse_args([command, "--seed", "17"])


def test_absent_seed_is_none_so_a_run_still_draws_freely():
    """The default is no seed, not a fixed one: a soak that always measured one sequence would not soak."""
    parser = _build_parser()
    for command in SEEDABLE:
        assert parser.parse_args([command]).seed is None, command


def test_the_header_line_names_the_seed_or_says_there_is_none():
    """`seed: none` is a fact a reader needs: a silent report looks comparable and is not."""
    assert "4242" in _seed_note(4242) and "--seed 4242" in _seed_note(4242)
    note = _seed_note(None)
    assert "none" in note and "--seed" in note and "will not repeat" in note


# --------------------------------------------------------------------------- a seed reproduces the run
@pytest.mark.slow  # long set (#354): >= 1 s measured
async def test_the_same_seed_issues_the_same_requests_in_the_same_order(capsys, monkeypatch):
    """The ticket's property, measured on the mode whose reports people compare: pick-by-pick identity.

    Passed as an argument rather than monkeypatched into the module — #225's test had to patch
    `batchsoak.random` because the mode took no seed; this is the tool-side half.
    """
    first = await _run_batch(seed=SEED, monkeypatch=monkeypatch)
    second = await _run_batch(seed=SEED, monkeypatch=monkeypatch)
    assert first == second, "the same seed drew a different sequence"
    assert len(set(first)) > 1, "the run never moved across the surface, so equality proves nothing"

    out = capsys.readouterr().out
    assert f"seed: {SEED}" in out
    assert "--seed" in out  # the header says how to re-run it, so a report is self-describing


@pytest.mark.slow  # long set (#354): >= 1 s measured
async def test_without_a_seed_two_runs_differ(capsys, monkeypatch):
    """The other half of the default: no flag still varies, so a soak keeps sampling the machine."""
    first = await _run_batch(seed=None, monkeypatch=monkeypatch)
    second = await _run_batch(seed=None, monkeypatch=monkeypatch)
    assert first != second, "an unseeded run repeated itself"
    assert "seed: none" in capsys.readouterr().out


@pytest.mark.slow  # long set (#354): >= 1 s measured
async def test_a_seed_fixes_the_sticky_phases_and_jitter_as_well_as_the_picks(monkeypatch):
    """One generator behind everything a mode draws, so "same seed" means the same *run*.

    The request ids alone would pass with a seeded picker and an unseeded phase length, so this pins the
    phase boundaries as well. One worker keeps the run strictly sequential: with two, the interleaving of
    two real `asyncio.sleep` gaps of different drawn lengths is a scheduling detail, not a drawn one, and
    comparing the order would then measure the machine.
    """
    runs = []
    for _ in range(2):
        clock = _SlotClock()
        client = _Stub(clock=clock)
        monkeypatch.setattr("scripts.loadtest.batchsoak.time", clock)
        await cmd_batchsoak(client, **_batch_kwargs(seed=SEED, concurrency=1, delay=0.001, jitter=0.002))
        runs.append(client.ids)
    assert runs[0] == runs[1]

    def phase_lengths(ids: list[str]) -> list[int]:
        lengths, count = [], 0
        previous = None
        for model_id in ids:
            if model_id == previous:
                count += 1
            else:
                if previous is not None:
                    lengths.append(count)
                previous, count = model_id, 1
        return lengths

    lengths = phase_lengths(runs[0])
    assert lengths and lengths == phase_lengths(runs[1]), "the sticky-phase draw was not seeded"
    assert set(lengths) <= {2, 3, 4}


# --------------------------------------------------------------------------- the other two modes
async def test_stress_repeats_with_a_seed_and_says_so(capsys):
    client = _Stub()
    rc = await cmd_stress(client, requests=40, concurrency=4, prompt="p", stream=False,
                          model_filter=None, seed=SEED)
    assert rc == 0
    first = client.ids
    assert len(first) == 40 and len(set(first)) > 1

    again = _Stub()
    assert await cmd_stress(again, requests=40, concurrency=4, prompt="p", stream=False,
                            model_filter=None, seed=SEED) == 0
    assert again.ids == first, "--seed did not repeat the stress picks"

    varies = _Stub()
    assert await cmd_stress(varies, requests=40, concurrency=4, prompt="p", stream=False,
                            model_filter=None) == 0
    assert varies.ids != first, "an unseeded stress run repeated a seeded one"
    out = capsys.readouterr().out
    assert f"seed: {SEED}" in out and "seed: none" in out


async def test_stress_seeds_its_transport_and_id_form_mixes_too():
    """#126 and #200 draw per-request coins from the same generator, so a seed fixes those as well."""
    first, second = _Stub(), _Stub()
    await cmd_stress(first, requests=60, concurrency=4, prompt="p", stream=False, model_filter=None,
                     stream_pct=50.0, bare_pct=50.0, seed=SEED)
    await cmd_stress(second, requests=60, concurrency=4, prompt="p", stream=False, model_filter=None,
                     stream_pct=50.0, bare_pct=50.0, seed=SEED)
    assert first.ids == second.ids
    # A bare id is the same string the qualified pick was rewritten to; the form mix has to be part of
    # the sequence, so comparing the recorded ids is what proves it was drawn from the seeded generator.
    assert any("/" in model_id for model_id in first.ids)
    unseeded = _Stub()
    await cmd_stress(unseeded, requests=60, concurrency=4, prompt="p", stream=False, model_filter=None,
                     stream_pct=50.0, bare_pct=50.0)
    assert unseeded.ids != first.ids


async def test_random_repeats_with_a_seed(capsys):
    client = _Stub()
    assert await cmd_random(client, iterations=30, prompt="p", stream=False, report_every=10,
                            model_filter=None, seed=SEED) == 0
    first = client.ids
    again = _Stub()
    assert await cmd_random(again, iterations=30, prompt="p", stream=False, report_every=10,
                            model_filter=None, seed=SEED) == 0
    assert again.ids == first and len(set(first)) > 1
    assert f"seed: {SEED}" in capsys.readouterr().out


async def test_soak_repeats_with_a_seed(monkeypatch):
    """`soak` is in here because it picks exactly like `stress` and its report is as hard to reproduce."""
    runs = []
    for _ in range(2):
        clock = _SlotClock()
        client = _Stub(clock=clock)
        # One clock for both the stub and the mode: `soak` bounds itself by `time.monotonic()`, so the
        # tick per answered request is what ends the run at a fixed request count.
        monkeypatch.setattr("scripts.loadtest.commands.time", clock)
        assert await cmd_soak(client, duration=0.4, concurrency=2, prompt="p", stream=False,
                              report_interval=0.2, delay=0.0, model_filter=None, seed=SEED) == 0
        runs.append(client.ids)
    assert runs[0] == runs[1] and len(runs[0]) > 5


def test_the_seed_is_an_argument_not_a_monkeypatch():
    """#225 patched the module to give the mode a seed; #250 is the mode accepting one.

    Pinned against the signatures rather than the behaviour: `random.Random()` inside a mode is exactly
    what made a seed un-givable, and a regression back to it would leave these tests passing only by
    accident of the machine.
    """
    import inspect

    for fn in (cmd_batchsoak, cmd_random, cmd_stress, cmd_soak):
        signature = inspect.signature(fn)
        assert "seed" in signature.parameters, fn.__name__
        assert signature.parameters["seed"].default is None, fn.__name__
