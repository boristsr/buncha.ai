"""#411: reading measured swap, generation and prefill timings out of a live router's ledger.

``sim_engine`` (#370) answers a routing question with numbers we wrote down — a fixed latency, a
prefill factor, a constant swap cost. Reproducible, yes, but it cannot answer a *tuning* question
(#381's lease ceiling, #355's chain hand-over price) because the number that decides the answer is
the invented one. The maintainer's rule for both is the same sentence: the simulated fleet should
start taking prefill speed, generation speed and swap timing from a real fleet.

This module is the reader half, and what this suite pins is that the numbers it reads mean what the
router's own analytics means by them:

* the quantile is the router's exact nearest-rank rule (`round(q * (n - 1))`,
  `monitor/analytics._distribution`), not an interpolation — a calibrated simulation that reported a
  number no real row ever paid would be calibrated to nothing;
* a swap is `warm_gate_ms` **non-zero**: NULL is "no gate ran" and 0 is "already resident", so a
  median over both would report a free swap for a box that has never loaded anything (#211, #334);
* a decode rate needs a completion long enough to measure (#216's floor), and that floor is the
  speed board's own constant, not a copy that may drift;
* a prefill rate divides by **uncached** tokens, because the cost being priced is rebuilding what a
  discarded cache held;
* router-side estimate rows (`router_work`) and refusals carry no engine time and are dropped;
* **a quantity nothing measured is None, never 0** (#66) — a zero swap would make an unobserved
  machine look like the fastest box in the fleet;
* the sidecar is versioned, and a reader that does not know the version refuses it rather than
  reading different numbers under the same names;
* the API reader pages the route and halves a truncated slice, because the route answers newest-first
  with a 500-row cap and a quantile of the newest 500 rows is not a quantile of the window;
* the three cost tiers (#898) scale **what the profile carries and nothing else**: `plausible` moves
  load, prefill and generation together, `impossible` takes them away, and neither hands a cost the
  engine never modelled a value of its own. That zero rule is what keeps "nobody has ever watched this
  box load" from becoming "this box loads instantly" — the same confusion #66 and #411 are about, one
  layer up.

No router runs here except a stub of the admin route: the point is the reading, not the deployment.
"""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from scripts.loadtest import calibration as cal
from scripts.loadtest import sim_engine as sim

from buncha_ai.models import EngineType
from buncha_ai.monitor.analytics import SPEED_MIN_TEXT_TOKENS, parse_period_bound


def _row(**kw) -> dict:
    """A ledger row as the admin route returns it, with the minimum a reader must not assume."""
    base = {
        "id": 1, "status": 200, "router_work": False,
        "server_name": "box-a", "model_resolved": "model-x",
        "warm_gate_ms": None, "decode_ms": None, "completion_tokens": None,
        "prefill_ms": None, "uncached_tokens": None, "prompt_tokens": None,
    }
    base.update(kw)
    return base


def _one(rows: list[dict], machine: str = "box-a", model: str = "model-x", *,
         gate: bool | None = True) -> cal.MeasuredModel:
    """One pair's figures, read with the gate fact #928 D asks for.

    `gate=True` by default because most fixtures here are about load and generation, which the gate does
    not decide. A test that wants the refusal says `gate=False`, and one that wants the unknown state says
    `gate=None` — a machine the servers read could not answer for, which is not "off" (#66).
    """
    return cal.summarise(rows, facts={machine: cal.ServerFact(single_model_mode=gate)})[machine][model]


# --------------------------------------------------------------------------- the quantile rule
def test_the_quantile_is_the_routers_nearest_rank_row_not_an_interpolation() -> None:
    """Exactly the index `monitor/analytics._distribution` reads by OFFSET: `round(q * (n - 1))`.

    With ten values 1..10 the p50 is the value at index `round(0.5 * 9)` → 4 → 5, and the p90 at
    `round(0.9 * 9)` = 8 → 9. Python rounds a .5 to even, and the router's `int(round(...))` does the
    same, so the tie lands on the lower of the two middle rows in both readers. An interpolated p50
    would say 5.5 — a latency no request ever paid — and a simulation priced from it would be
    calibrated to the average of two rows rather than to the fleet.
    """
    values = [float(v) for v in range(1, 11)]
    assert cal.percentile(values, 0.5) == 5.0
    assert cal.percentile(values, 0.9) == 9.0
    assert cal.percentile(values, 0.99) == 10.0
    assert cal.percentile(values, 0.0) == 1.0
    # The rule is positional, so an unsorted input and a sorted one are the same measurement.
    assert cal.percentile(list(reversed(values)), 0.5) == 5.0


def test_a_quantity_with_no_rows_reports_nothing_rather_than_zero() -> None:
    """#66 in the reader's own hands: `percentile([])` is None.

    This is the one function whose wrong answer silently damages every figure downstream: a 0 here
    becomes a free swap in the sidecar, and a lease ceiling priced from a free swap holds a model in
    place for no reason.
    """
    assert cal.percentile([], 0.5) is None
    assert cal.percentile([], 0.9) is None


def test_the_decode_floor_is_the_speed_boards_own_constant() -> None:
    """#216's `SPEED_MIN_TEXT_TOKENS` is restated locally for a script that must not import the
    router, so the restatement is pinned here: the day the board moves its floor, this reader moves
    with it or the two disagree about what a machine's generation speed is."""
    assert cal._MIN_TEXT_TOKENS == SPEED_MIN_TEXT_TOKENS


# --------------------------------------------------------------------------- what counts as a swap
def test_a_swap_is_a_non_zero_load_window_neither_a_null_nor_a_resident_hit() -> None:
    """NULL is "no gate ran", 0 is "the model was already resident" (#211).

    Both would pollute a swap median the same way and differently at once: the NULLs would say the
    machine does not have a load window, and the zeros would say its load window is free. The same
    filter `median_warm_gate_ms` (#334) applies, so the sidecar and the admin page cannot price one
    fact two ways.
    """
    measured = _one([
        _row(id=1, warm_gate_ms=None),      # no gate ran — not a load
        _row(id=2, warm_gate_ms=0),         # resident — not a load either
        _row(id=3, warm_gate_ms=4000),
        _row(id=4, warm_gate_ms=8000),
    ])
    assert measured.swap_samples == 2
    # Nearest rank of two: `round(0.5 * 1)` rounds a .5 to even → index 0 → the faster load, the same
    # row `median_warm_gate_ms` would read. A mean here would invent 6 000 ms, which no request paid.
    assert measured.swap_ms_p50 == 4000.0
    assert measured.swap_ms_p90 == 8000.0
    assert measured.samples == 4            # the non-load rows are still traffic


def test_a_machine_that_has_never_loaded_anything_reports_no_swap() -> None:
    """The live fleet reads this way today: a busy box whose window holds no non-zero `warm_gate_ms`
    has no measured swap, and must not be handed a 0. This is the shape that keeps #381's ceiling
    honest — an unpriced pair is visibly unpriced."""
    measured = _one([_row(id=1, warm_gate_ms=0), _row(id=2, warm_gate_ms=None)])
    assert measured.swap_ms_p50 is None
    assert measured.swap_ms_p90 is None
    assert measured.swap_samples == 0
    assert "swap=UNMEASURED" in measured.report()


# --------------------------------------------------------------------------- generation and prefill
def test_a_decode_rate_needs_a_completion_long_enough_to_be_a_rate() -> None:
    """#216: a one-token reply measures scheduling, not a model's throughput.

    A 1-token row at 3 000 ms is 3 000 ms/token; letting it into the median would make a warm box
    look like a cold one. The floor is the speed board's, so the two views rank a model the same way.
    """
    measured = _one([
        _row(id=1, decode_ms=3000, completion_tokens=1),    # a probe reply — not a rate
        _row(id=2, decode_ms=200, completion_tokens=0),     # no denominator
        _row(id=3, decode_ms=None, completion_tokens=500),  # no numerator
        _row(id=4, decode_ms=1500, completion_tokens=100),  # 15 ms/token
    ])
    assert measured.decode_samples == 1
    assert measured.decode_ms_per_token_p50 == 15.0
    assert measured.decode_ms_per_token_p90 == 15.0


def test_a_prefill_rate_divides_by_what_the_engine_actually_processed() -> None:
    """The denominator is `uncached_tokens`, because the cost being priced is rebuilding a discarded
    cache. A warm row where 900 of 1 000 tokens were hit costs 100 tokens of work, and dividing by
    the prompt would report the box as ten times slower at prefill than it is."""
    measured = _one([
        _row(id=1, prefill_ms=2000, uncached_tokens=2000),      # 1000 ms/1k
        _row(id=2, prefill_ms=100, uncached_tokens=0),          # nothing to divide by
        _row(id=3, prefill_ms=None, uncached_tokens=500),
    ])
    assert measured.prefill_samples == 1
    assert measured.prefill_ms_per_1k_p50 == pytest.approx(1000.0)
    assert measured.prefill_prompt_token_samples == 0
    assert "uncached tokens" in measured.prefill_report()


def test_a_row_on_a_machine_with_no_warm_gate_is_refused_and_counted() -> None:
    """#928 D: on a gate-less machine a model load has no column of its own, so time-to-first-token is a
    load wearing a prefill unit and the sample is refused rather than priced.

    This is `box-anon`'s measured shape (#910 comment 28040): the same weight, the same ~10.6 s wait before
    the first token, 179.5 ms/1k while the gate ran and 66 921.6 ms/1k once it stopped being stamped. A
    reader of the second window was pricing a 4 000-token prompt as a 4½-minute prefill.

    The refusal is counted, because "no rows" and "no rows this ledger is allowed to produce" ask for
    different remedies — a longer window versus a different machine.
    """
    measured = _one(
        [_row(id=1, server_name="box-anon", prefill_ms=10_600, uncached_tokens=400)],
        machine="box-anon", gate=False,
    )
    assert measured.prefill_ms_per_1k_p50 is None
    assert measured.prefill_samples == 0
    assert measured.prefill_gateless_rows == 1
    assert "1 row(s) refused" in measured.prefill_report() and "#928 D" in measured.prefill_report()


def test_an_unknown_gate_state_refuses_a_prefill_rather_than_assuming_one() -> None:
    """#66 on the new rule: `None` means the servers read could not answer for the machine, and an
    unverified gate is not a gate that runs. Assuming "on" here would let a narrower admin token silently
    price loads as prefill."""
    measured = _one([_row(id=1, server_name="unknown", prefill_ms=10_600, uncached_tokens=400)],
                    machine="unknown", gate=None)
    assert measured.prefill_ms_per_1k_p50 is None
    assert measured.prefill_gateless_rows == 1


def test_a_gate_on_row_is_priced_on_its_own_first_token_wait_never_minus_the_load() -> None:
    """The amendment (#928 comment 30515): `warm_gate_ms` is never subtracted from the numerator.

    #211 stamps the gate and then restarts the attempt clock (`proxy/router.py:5046`), so a row that paid
    a load reports a first-token wait that never contained it — subtracting anyway under-reported every
    row the gate proves: gate 500 ms, prefill 1 000 ms priced as 500. The row's own wait is the numerator
    whole, whichever way the two columns compare.
    """
    paid_then_prefilled = _one([_row(id=1, prefill_ms=1_000, warm_gate_ms=500, uncached_tokens=400)])
    assert paid_then_prefilled.prefill_ms_per_1k_p50 == pytest.approx(2_500.0)  # 1 000 ms over 400 tokens
    assert paid_then_prefilled.prefill_samples == 1

    wait_shorter_than_load = _one([_row(id=1, prefill_ms=400, warm_gate_ms=4_000, uncached_tokens=400)])
    assert wait_shorter_than_load.prefill_ms_per_1k_p50 == pytest.approx(1_000.0)


def test_a_missing_cache_count_divides_by_the_prompt_and_says_so() -> None:
    """#928 E: no cached count means zero cached, which is the rule the router already applies to every
    rate it shows (`monitor/analytics._uncached_prompt`, #486). #931's `box-anon` is this machine — 5 142
    rows with a prefill clock and no cache column on any of them.

    The estimate has a fixed error direction, and the pair says it: an engine that served part of the
    prompt from its prefix cache and reported nothing has that work charged to it, so the rate reads slow.
    """
    measured = _one([
        _row(id=1, prefill_ms=1_200, uncached_tokens=None, prompt_tokens=1_000),
        _row(id=2, prefill_ms=1_000, uncached_tokens=None, prompt_tokens=1_000),
        _row(id=3, prefill_ms=800, uncached_tokens=None, prompt_tokens=1_000),
    ])
    assert measured.prefill_samples == 3
    assert measured.prefill_prompt_token_samples == 3
    # Three turns of the same 1 000-token prompt at 1.2 s, 1.0 s and 0.8 s: the median rate is 1 000 ms/1k.
    assert measured.prefill_ms_per_1k_p50 == pytest.approx(1000.0)
    assert "whole-prompt denominator" in measured.prefill_report() and "#928 E" in measured.prefill_report()


def test_a_row_with_both_columns_still_divides_by_the_uncached_count() -> None:
    """E is the fallback, not a replacement: an engine that reports a cache count keeps its measured
    denominator, and a prompt-token sample is only taken where no cached count arrived at all."""
    measured = _one([_row(id=1, prefill_ms=1_200, uncached_tokens=200, prompt_tokens=1_000)])
    assert measured.prefill_ms_per_1k_p50 == pytest.approx(6000.0)
    assert measured.prefill_prompt_token_samples == 0


def test_a_mixed_window_names_how_many_rows_used_the_prompt() -> None:
    """Rows from one engine that started reporting cache counts mid-window: the median blends two
    denominators, and the pair has to say how much of it is an estimate."""
    measured = _one([
        _row(id=1, prefill_ms=1_000, uncached_tokens=1_000, prompt_tokens=1_000),   # 1000 ms/1k
        _row(id=2, prefill_ms=1_000, uncached_tokens=None, prompt_tokens=1_000),    # 1000 ms/1k
    ])
    assert measured.prefill_samples == 2
    assert measured.prefill_prompt_token_samples == 1
    assert "1 of them on the whole prompt" in measured.prefill_report()


def test_a_fully_cached_row_still_prices_nothing() -> None:
    """A `0` uncached count is an answer — the prompt came from cache and nothing was computed — and E
    does not turn it into a prompt-token sample. That row measured a cache lookup, not a prefill."""
    measured = _one([_row(id=1, prefill_ms=12, uncached_tokens=0, prompt_tokens=1_000)])
    assert measured.prefill_samples == 0
    assert measured.prefill_prompt_token_samples == 0


# --------------------------------------------------------------------------- rows that are not traffic
def test_an_estimate_row_and_a_refusal_are_dropped_but_still_named() -> None:
    """`router_work` rows carry the router's arithmetic and no engine time; a refused request paid no
    load window. Neither may price an engine's behaviour.

    A row with no server or no resolved model is the same case in a different dress: there is no
    machine to attribute it to, so the pair does not exist.
    """
    measured = cal.summarise([
        _row(id=1, warm_gate_ms=5000),
        _row(id=2, router_work=True, warm_gate_ms=9000),   # an estimate, not a load
        _row(id=3, status=503, warm_gate_ms=9000),         # a refusal: it never reached an engine
        _row(id=4, server_name=None, warm_gate_ms=9000),   # nothing to attribute to
        _row(id=5, model_resolved=None, warm_gate_ms=9000),
    ])
    assert measured == {"box-a": {"model-x": cal.MeasuredModel(
        machine="box-a", model="model-x", samples=1, swap_ms_p50=5000.0, swap_ms_p90=5000.0,
        swap_samples=1, decode_samples=0, prefill_samples=0)}}


def test_two_machines_and_two_models_do_not_share_a_median() -> None:
    """Calibration is per (machine, model): #363's ceiling and #355's hand-over price are both
    questions about one box and one weight. Pooling them would let a fast box price a slow one."""
    machines = cal.summarise([
        _row(id=1, server_name="slow", model_resolved="m", warm_gate_ms=20000),
        _row(id=2, server_name="fast", model_resolved="m", warm_gate_ms=100),
        _row(id=3, server_name="fast", model_resolved="tiny", warm_gate_ms=10),
    ])
    assert machines["slow"]["m"].swap_ms_p50 == 20000.0
    assert machines["fast"]["m"].swap_ms_p50 == 100.0
    assert machines["fast"]["tiny"].swap_ms_p50 == 10.0


# --------------------------------------------------------------------------- the sidecar
def test_a_sidecar_round_trips_and_names_where_its_numbers_came_from(tmp_path: Path) -> None:
    """The file is the hand-over between a reader run days ago and a simulation run today: it must
    carry the window and the row count, so "calibrated" can be answered with a window, not a hope."""
    since = datetime(2026, 11, 20, tzinfo=UTC)
    until = since + timedelta(days=7)
    doc = cal.sidecar_doc([_row(id=1, warm_gate_ms=4200, decode_ms=1500, completion_tokens=100)],
                          base_url="https://router.example/", since=since, until=until)
    path = tmp_path / "calibration.json"
    cal.save(path, doc)

    back = cal.load(path)
    assert back["box-a"]["model-x"].swap_ms_p50 == 4200.0
    assert back["box-a"]["model-x"].decode_ms_per_token_p50 == 15.0
    source = doc["source"]
    assert source["base_url"] == "https://router.example"  # the trailing slash is trimmed once, here
    assert source["rows"] == 1
    assert source["window_start"] == "2026-11-20T00:00:00+00:00"
    assert (until - since) == timedelta(days=7)


def test_a_sidecar_of_an_unknown_version_is_refused_not_misread(tmp_path: Path) -> None:
    """Different numbers under the same names is the failure this file's version exists to prevent.

    The honest move is to stop and say which version the file claims, because a silently accepted schema
    would let a reader invent a figure the router never recorded. Schema 1 (#411's original) is refused with
    a reason and not just a number (#899): it lacks the one field that says whether its load window and
    prefill rate are a box bringing weights in or a remote API's turn timings, and "a machine with
    6.9 M ms/1k prefill" is not self-evidently the second. Schema 2 is refused the same way (#930): it
    names the kind but not whether that machine's ledger can show a model load at all, which is the field
    that says whether its prefill figure is a prefill. Schema 3 is refused for #928: its prefill rate is
    time-to-first-token whole on every machine, so the number under that name is a different quantity.
    """
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"schema": 0, "machines": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="calibration schema 0"):
        cal.load(path)

    before_kinds = tmp_path / "schema-1.json"
    before_kinds.write_text(json.dumps({"schema": 1, "machines": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="engine kind"):
        cal.load(before_kinds)

    before_gate = tmp_path / "schema-2.json"
    before_gate.write_text(json.dumps({"schema": 2, "machines": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="warm gate"):
        cal.load(before_gate)

    before_rules = tmp_path / "schema-3.json"
    before_rules.write_text(json.dumps({"schema": 3, "machines": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="prefill sample"):
        cal.load(before_rules)

    before_numerator = tmp_path / "schema-4.json"
    before_numerator.write_text(json.dumps({"schema": 4, "machines": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="never less"):
        cal.load(before_numerator)
    assert cal.CALIBRATION_SCHEMA == 5


def test_the_swap_accessor_takes_only_the_percentiles_the_sidecar_stores() -> None:
    """A typo'd percentile must not quietly answer with p50: #381's ceiling is the p90 on purpose, and
    reading the p50 there would hold a model through a load the box does not take."""
    measured = cal.MeasuredModel(machine="b", model="m", swap_ms_p50=1000.0, swap_ms_p90=4000.0)
    assert measured.swap_ms("p50") == 1000.0
    assert measured.swap_ms("p90") == 4000.0
    with pytest.raises(ValueError, match="unknown swap percentile"):
        measured.swap_ms("p95")


# --------------------------------------------------------------------------- the window and the pager
def test_the_window_vocabulary_is_the_admin_pages_one() -> None:
    assert cal.parse_window("7d") == timedelta(days=7)
    assert cal.parse_window("36h") == timedelta(hours=36)
    assert cal.parse_window("45m") == timedelta(minutes=45)
    for bad in ("", "d", "7x", "abc", "7", "7s"):
        with pytest.raises(ValueError, match="expected a number with d, h or m"):
            cal.parse_window(bad)


def test_an_absolute_period_is_the_two_ends_it_was_given() -> None:
    """#929: `read_rows` has walked an absolute period since #480; only the CLI could not name one.

    The reason this matters is not convenience. A lookback always ends at now, so two runs are one
    sample twice — and #910 comment 28040 read the fortnight before its own window and found #899's
    relay signature (6 855 091 ms/1k) sitting there, where the newer window holds one row of it.
    """
    since, until = cal.parse_period("7d", "2026-12-07T00:00:00+00:00", "2026-12-14T09:46:39+00:00")
    assert (since, until) == (datetime(2026, 12, 7, tzinfo=UTC),
                              datetime(2026, 12, 14, 9, 46, 39, tzinfo=UTC))


def test_one_end_alone_keeps_the_window_the_caller_asked_for() -> None:
    """`--to` alone is "the week before then"; `--from` alone is "since then, up to now"."""
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert cal.parse_period("7d", to="2026-12-14", now=now) == (
        datetime(2026, 12, 7, tzinfo=UTC), datetime(2026, 12, 14, tzinfo=UTC))
    assert cal.parse_period("24h", frm="2026-12-20", now=now) == (
        datetime(2026, 12, 20, tzinfo=UTC), now)


def test_no_endpoints_given_still_reads_the_window_back_from_now() -> None:
    """The default is the documented one, so every existing invocation keeps reading what it read."""
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert cal.parse_period("7d", None, None, now=now) == (
        datetime(2026, 12, 14, 12, 0, tzinfo=UTC), now)


def test_the_reader_and_the_route_agree_on_what_a_bare_date_means() -> None:
    """`parse_bound` is a restatement, so pin it to the route's own parser — #204's drift rule (#929).

    A stamp with no offset is UTC because that is the clock the ledger is written on. If the two ever
    disagree, a period typed into the admin page and a period typed into this CLI read different rows
    while both reporting the same dates.
    """
    for value in ("2026-12-14", "2026-12-14T09:46", "2026-12-14 09:46:39", "2026-12-14T09:46:39+00:00",
                  "2026-12-14T09:46:39Z", "2026-12-14T09:46:39+11:00"):
        assert cal.parse_bound(value) == parse_period_bound(value), value


def test_a_period_that_ends_before_it_started_is_refused_rather_than_reversed() -> None:
    """Silently swapping the ends would report a period nobody asked to read (#929)."""
    for bad in (("7d", "2026-12-14", "2026-12-07"), ("7d", "2026-12-14", "2026-12-14")):
        with pytest.raises(ValueError, match="ends before it starts"):
            cal.parse_period(*bad)


def test_the_cli_exposes_the_period_it_reads() -> None:
    """Flags that do not parse are one thing; flags that parse and are ignored are another (#929)."""
    parser = cal.build_parser()
    args = parser.parse_args(["--base-url", "https://r", "--from", "2026-12-07", "--to", "2026-12-14"])
    assert (args.frm, args.to, args.window) == ("2026-12-07", "2026-12-14", "7d")
    assert parser.parse_args(["--base-url", "https://r"]).frm is None


def test_the_period_the_cli_is_given_is_the_period_the_reader_walks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The wire from `--from`/`--to` to `read_rows`, so the flags cannot drift from the paging (#929)."""
    token = tmp_path / "token"
    token.write_text("an-admin-token", encoding="utf-8")
    seen: list[tuple[datetime, datetime]] = []

    async def _rows(base: str, tok: str, since: datetime, until: datetime) -> list[dict]:
        seen.append((since, until))
        return []

    async def _facts(base: str, tok: str) -> dict[str, cal.ServerFact]:
        return {}

    monkeypatch.setattr(cal, "read_rows", _rows)
    monkeypatch.setattr(cal, "read_server_facts", _facts)
    out = tmp_path / "calibration.json"
    monkeypatch.setattr(sys, "argv", ["calibration", "--base-url", "https://router.example",
                                      "--token-file", str(token), "--window", "45m",
                                      "--from", "2026-12-07", "--to", "2026-12-14", "--out", str(out)])
    cal.main()
    assert seen == [(datetime(2026, 12, 7, tzinfo=UTC), datetime(2026, 12, 14, tzinfo=UTC))]
    printed = capsys.readouterr().out
    # The header names the period that was read, not the duration that was asked for: the file the
    # next reader opens carries these two ends, and a header saying `45m` proves nothing about either.
    assert "2026-12-07T00:00Z .. 2026-12-14T00:00Z" in printed
    # Asserted as a pair, because the stamps alone passed while the duration still came from the flag:
    # `--window 45m` under a seven-day absolute period printed `over 45m` for all of #929.
    assert "over 7d (" in printed, f"header does not name the seven days it read: {printed.splitlines()[0]!r}"
    assert "45m" not in printed.splitlines()[0], "the header is quoting --window, not the period read"


def test_the_span_named_is_the_period_read_at_either_end_of_the_vocabulary() -> None:
    """The duration in the header is computed, so the cases where computation differs from the flag are
    the ones worth naming: a whole number, a fraction, and a period shorter than a day (#929)."""
    day = timedelta(days=1)
    start = datetime(2026, 12, 1, tzinfo=UTC)
    assert cal._span(start, start + 7 * day) == "7d"
    assert cal._span(start, start + 21 * day) == "21d"
    assert cal._span(start, start + 6 * day + timedelta(hours=12)) == "156h"
    assert cal._span(start, start + timedelta(hours=51)) == "51h"
    assert cal._span(start, start + timedelta(minutes=45)) == "45m"
    # A period that is not a whole number of any larger unit keeps the unit that is exact. `6.5d` would
    # round to `2.1d` for 51 hours, and this line is the guard against that returning.
    assert cal._span(start, start + timedelta(days=2, hours=3, minutes=30)) == "3090m"


def test_the_help_says_which_end_keeps_the_window_length() -> None:
    """The one-end rules are the whole design of `--to`, and the help had them reversed (#929): `--to`
    alone keeps `--window`'s length, and `--from` alone runs to now. The help said the opposite, so a
    caller who read the help instead of the code asked for a period the reader then walked differently.

    Checked on the two help strings rather than on `parse_period`, which has its own tests: a swap of the
    two clauses is exactly the regression being guarded, and it cannot be caught by behaviour.
    """
    help_for = {action.dest: action.help for action in cal.build_parser()._actions
                if action.dest in {"frm", "to", "window"}}
    assert help_for["frm"] and help_for["to"]
    assert "without --from" in help_for["to"] or "--to alone" in help_for["to"], (
        "the length-keeping rule is not attributed to --to being given alone"
    )
    assert "keeps --window's length" in help_for["to"]
    assert "--from alone" not in help_for["to"], "the --to help still credits --from with keeping the length"
    assert "now" in help_for["frm"], "the --from help no longer says the period runs to now when --to is omitted"


class _StubRoute:
    """A stand-in for `GET /admin/api/v1/analytics/requests`: newest-first, cut at `limit`.

    `by_window` is the whole dataset the reader is supposed to walk. The stub answers a slice with at
    most `limit` of its rows, so a slice that still holds more than `limit` rows truncates exactly
    the way the real route does — which is the failure this pager exists for.
    """

    def __init__(self, rows: list[dict]) -> None:
        self.rows = sorted(rows, key=lambda r: int(r["id"]), reverse=True)
        self.calls: list[tuple[str, str]] = []

    def answer(self, frm: str, to: str, limit: int) -> list[dict]:
        lo, hi = datetime.fromisoformat(frm), datetime.fromisoformat(to)
        in_window = [r for r in self.rows if lo <= datetime.fromisoformat(r["ts"]) < hi]
        self.calls.append((frm, to))
        return in_window[:limit]


def _install_stub(monkeypatch: pytest.MonkeyPatch, route: _StubRoute) -> None:
    """Put a fake `httpx` in `sys.modules` so `read_rows` imports the stub, not the library.

    The reader is used against a live router; the test wants its paging logic, so the HTTP layer is
    replaced wholesale rather than the reader being rewritten around an injectable client.
    """
    class _Response:
        def __init__(self, payload: list[dict]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> list[dict]:
            return self._payload

    class _Client:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

        async def get(self, _url: str, *, params: dict, **_kw) -> _Response:
            return _Response(route.answer(params["from"], params["to"], params["limit"]))

    class _Httpx:
        AsyncClient = _Client

    monkeypatch.setitem(sys.modules, "httpx", _Httpx)


def _timed(rows: list[dict], start: datetime, *, step_s: float = 1.0) -> list[dict]:
    """Stamp a batch `step_s` seconds apart, so a test can pack a lot of traffic into a short window.

    The default spaces rows one second apart: 600 of them then fill ten minutes, which is what makes
    a slice overflow the route's cap and force the pager to split it. Spacing them by minutes instead
    would spread the same batch over ten hours and quietly test nothing.
    """
    return [{**row, "ts": (start + timedelta(seconds=i * step_s)).isoformat()} for i, row in enumerate(rows)]


async def test_a_window_beyond_the_row_cap_is_paged_rather_than_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route answers newest-first and cuts at 500, so "read a day" returns the last 500 turns of
    it. Every figure written is a quantile, and the quantile of the newest 500 rows is not the
    quantile of the day — so a full batch means the slice was too big, and the reader splits it.

    Two hours of traffic with 600 rows in the second hour asks the coarse slice, sees the cap, and
    walks the halves; the p50 it reports is the median of all 1 200 rows, not of the newest 500.
    """
    start = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    rows = _timed([_row(id=i, warm_gate_ms=10) for i in range(600)], start)
    rows += _timed([_row(id=600 + i, warm_gate_ms=1000) for i in range(600)],
                   start + timedelta(hours=1))
    route = _StubRoute(rows)
    _install_stub(monkeypatch, route)

    read = await cal.read_rows("https://router.example", "token", start, start + timedelta(hours=2))
    assert len(read) == 1200, f"the pager lost {1200 - len(read)} rows to the row cap"
    measured = cal.summarise(read)["box-a"]["model-x"]
    assert measured.swap_ms_p50 == 1000.0, "the median must see both hours, not only the newest"
    assert route.calls[0][1] > route.calls[0][0]  # the coarse slice went out first


async def test_a_row_seen_in_two_slices_is_counted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The route's window bounds and the reader's slices overlap at their edges, so paging must
    de-duplicate by id: a double-counted load would tilt a median in a way no row supports."""
    start = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    rows = _timed([_row(id=i, warm_gate_ms=1000) for i in range(600)], start)
    route = _StubRoute(rows)
    _install_stub(monkeypatch, route)

    read = await cal.read_rows("https://router.example", "token", start, start + timedelta(hours=1))
    ids = [int(r["id"]) for r in read]
    assert len(ids) == len(set(ids)), "a paged window must not report one row twice"


# --------------------------------------------------------------------------- the consumer
def _measured(machine: str, model: str, **kw) -> cal.MeasuredModel:
    return cal.MeasuredModel(machine=machine, model=model, **kw)


BOX = {
    "box-a": {
        # `engine_type` is here because #899 makes it part of what a calibration says: this fixture is a
        # machine that loads weights, and a fixture that left the kind out would now be read as "unknown",
        # which is a different claim. The warm-gate flag (#930) rides with it for the same reason: it is
        # what says a load window here is visible at all.
        "model-x": _measured("box-a", "model-x", engine_type="llama.cpp", single_model_mode=True,
                             samples=20,
                             swap_ms_p50=9000.0, swap_ms_p90=21000.0, swap_samples=5,
                             decode_ms_per_token_p50=15.0, decode_samples=12,
                             prefill_ms_per_1k_p50=2963.0, prefill_samples=18),
        # A weight the box serves but has never been seen *loading*: the load window is unmeasured,
        # while its generation rate is. #411's live read produces exactly this shape.
        "model-y": _measured("box-a", "model-y", engine_type="llama.cpp", samples=30,
                             decode_ms_per_token_p50=26.0,
                             decode_samples=20, prefill_ms_per_1k_p50=548.0, prefill_samples=25),
    },
}


def _authored() -> sim.Profile:
    return sim.Profile(name="box-a", models={"model-x": 4000.0, "model-y": 1500.0},
                       latency_ms=50.0, prefill_ms_per_1k=120.0)


def test_a_measured_load_window_replaces_the_authored_constant() -> None:
    """The whole point of #411: the number that decides the answer stops being the one we invented."""
    calibrated, notes = sim.apply_calibration(_authored(), BOX)
    assert calibrated.models["model-x"] == 9000.0, "the measured median load must win"
    assert calibrated.prefill_ms_per_1k_by_model["model-x"] == 2963.0
    assert calibrated.decode_ms_per_token_by_model["model-x"] == 15.0
    assert calibrated.calibration_source == "box-a via p50"
    assert any("load 9000 ms from box-a p50" in n for n in notes), notes


def test_a_number_the_window_never_measured_stays_authored_and_says_so() -> None:
    """Half-calibrated is the normal case on a real fleet, and the dangerous one.

    `model-y` has plenty of rows and not one non-zero `warm_gate_ms`, so it has a measured generation
    rate and an *unmeasured* load. Keeping the authored constant is right; keeping it *quietly* is the
    failure #66 is about, so the note names the figure, the machine and the number it kept.
    """
    calibrated, notes = sim.apply_calibration(_authored(), BOX)
    assert calibrated.models["model-y"] == 1500.0, "an unmeasured load must not become a zero"
    assert calibrated.decode_ms_per_token_by_model["model-y"] == 26.0, "its rate was measured"
    assert any("model-y: UNMEASURED load on box-a — keeping authored 1500 ms" in n for n in notes), notes


def test_the_p90_window_is_what_a_lease_ceiling_needs() -> None:
    """#381's ceiling is a bound a lease has to survive, and the median load is not that bound.

    A simulation that priced the ceiling off the p50 would let a lease hold a model through a load
    the box does not actually take in the tail — the exact optimism the ticket is guarding.
    """
    calibrated, notes = sim.apply_calibration(_authored(), BOX, percentile="p90")
    assert calibrated.models["model-x"] == 21000.0
    assert "p90" in calibrated.calibration_source and "p90" in notes[0]
    with pytest.raises(ValueError, match="unknown swap percentile"):
        sim.apply_calibration(_authored(), BOX, percentile="p95")


def test_a_machine_the_sidecar_does_not_describe_is_an_error_not_a_quiet_fallback() -> None:
    """A typo'd `calibration_machine` would otherwise answer a tuning question with authored numbers
    while the run header claimed it was calibrated. The reader says which machines it does have."""
    with pytest.raises(ValueError, match="no machine 'box-z'"):
        sim.apply_calibration(_authored(), BOX, machine="box-z")


def test_a_calibrated_engine_pays_the_measured_load_not_the_authored_one() -> None:
    """The override has to reach the cost model, not just the Profile: `Engine.plan` is where a cold
    request's window is priced, and it reads the model's load time from the residency it keeps."""
    calibrated, _notes = sim.apply_calibration(_authored(), BOX)
    engine = sim.Engine(profile=calibrated)
    cost_ms, _warm = engine.plan("model-x", 0, now=0.0)
    assert cost_ms == 9000.0, f"the engine paid {cost_ms} ms for a load the ledger says is 9 000 ms"


def test_a_calibrated_engine_prefills_at_the_measured_rate_per_model() -> None:
    """Two weights on one box prefill at different speeds, and the price a hand-over pays is per
    model — an engine-level override would let a fast weight set the cost of moving a slow one."""
    calibrated, _notes = sim.apply_calibration(_authored(), BOX)
    engine = sim.Engine(profile=calibrated)
    cold_x, _ = engine.plan("model-x", 1000, now=0.0)   # load + 1 000 tokens of prefill
    cold_y, _ = engine.plan("model-y", 1000, now=0.0)
    assert cold_x == 9000.0 + 2963.0
    assert cold_y == 1500.0 + 548.0                     # authored load, measured prefill


def test_a_fleet_spec_can_ask_for_a_machine_and_get_its_numbers(tmp_path: Path) -> None:
    """End to end on the spec side: the reader's file, the fleet's key, and the figures the engines
    start with. This is the hand-over the ticket is about — nothing runs, only the spec is read."""
    since = datetime(2026, 11, 20, tzinfo=UTC)
    sidecar = tmp_path / "calibration.json"
    cal.save(sidecar, cal.sidecar_doc(
        [_row(id=1, warm_gate_ms=12345, decode_ms=1000, completion_tokens=50,
              prefill_ms=3000, uncached_tokens=1000)],
        base_url="https://router.example", since=since, until=since + timedelta(days=7),
        # #928 D asks the gate fact before a row can be a prefill sample, so the fleet read that produced
        # this file had to have seen the machine's own record. Without it the prefill is refused.
        facts={"box-a": cal.ServerFact(single_model_mode=True)}))
    spec = tmp_path / "fleet.toml"
    spec.write_text(
        f'[[engine]]\nname = "box-a"\nport = 8121\nmodels = "model-x"\n'
        f'calibration = "{sidecar}"\n',
        encoding="utf-8",
    )
    (profile, port), = sim.parse_fleet(spec)
    assert port == 8121
    assert profile.models == {"model-x": 12345.0}
    assert profile.calibration_source == "box-a via p50"
    assert profile.decode_ms_per_token_by_model["model-x"] == 20.0     # 1 000 ms over 50 tokens
    assert profile.prefill_ms_per_1k_by_model["model-x"] == 3000.0


# --------------------------------------------------------------------------- the cost tiers (#898)
# #411 gave the simulator one fleet: the measured one. The maintainer's 2026-12-11 feedback asked for
# three — "Real figures. Fake figures. Impossibly fast figures." — and the gap is not percentile
# granularity: calibration deliberately writes real seconds over the authored zeros, so "what if a swap
# cost nothing" and "what if this were somebody else's silicon" cannot be asked of a calibrated engine
# at all. These are the tests that the axis exists for. They are here rather than in `test_sim_engine.py`
# because the tiers only mean anything *on top of* measured figures.
def _sidecar_spec(tmp_path: Path, tier_line: str) -> Path:
    """A one-engine fleet spec calibrated from a one-row sidecar, with an optional `cost_tier` line."""
    since = datetime(2026, 11, 20, tzinfo=UTC)
    sidecar = tmp_path / "calibration.json"
    cal.save(sidecar, cal.sidecar_doc(
        [_row(id=1, warm_gate_ms=12345, decode_ms=1000, completion_tokens=50,
              prefill_ms=3000, uncached_tokens=1000)],
        base_url="https://router.example", since=since, until=since + timedelta(days=7),
        facts={"box-a": cal.ServerFact(single_model_mode=True)}))
    spec = tmp_path / "fleet.toml"
    spec.write_text(
        f'[[engine]]\nname = "box-a"\nport = 8121\nmodels = "model-x"\n'
        f'calibration = "{sidecar}"\n{tier_line}',
        encoding="utf-8",
    )
    return spec


def test_the_measured_tier_is_the_absence_of_the_axis() -> None:
    """The default must move nothing, or every fleet spec in the repo and every reading recorded against
    one stops meaning the same thing at this commit."""
    for asked in ("", None, "measured"):
        same, notes = sim.apply_cost_tier(_authored(), asked)
        assert same == _authored(), f"`{asked}` moved a figure it should not have touched"
        assert same.cost_tier == sim.COST_TIER_MEASURED
        assert notes == ()


def test_the_plausible_tier_moves_every_modelled_cost_together() -> None:
    """A different vendor's box is one axis, not three dials.

    If only the load window moved, a routing answer that survived would not have been tested at all:
    #381's ceiling and #355's hand-over price both weigh a swap *against* the prefill and generation a
    turn pays, so scaling one of the three is a different box with the same ranking by construction.
    """
    calibrated, _notes = sim.apply_calibration(_authored(), BOX)
    plausible, notes = sim.apply_cost_tier(calibrated, "plausible")
    assert plausible.models["model-x"] == 9000.0 * sim.PLAUSIBLE_FACTOR      # the measured load, moved
    assert plausible.prefill_ms_per_1k_by_model["model-x"] == 2963.0 * sim.PLAUSIBLE_FACTOR
    assert plausible.decode_ms_per_token_by_model["model-x"] == 15.0 * sim.PLAUSIBLE_FACTOR
    assert plausible.latency_ms == 50.0 * sim.PLAUSIBLE_FACTOR               # the fixed half of a turn
    assert plausible.max_concurrent == calibrated.max_concurrent, (
        "capacity is what the router is told about, not a cost — a tier that resized it would be "
        "answering a cost question on a machine the fleet spec never named"
    )
    assert any("plausible" in n and "load" in n for n in notes), notes


def test_the_floor_and_the_zero_rule_are_the_two_ends_of_the_same_idea() -> None:
    """`plausible` means a *seconds-scale* swap, and `impossible` must not invent a measurement.

    `small` was authored at 200 ms, so a bare ×4 would still be a box that changes its mind almost for
    free — not a plausible alternative to ours. `unmodelled` carries a 0 because this engine does not
    model a load at all, and the tiers leave it alone: `impossible`'s zero in particular would otherwise
    make "nobody has ever watched this box load" and "this box loads instantly" the same figure (#66).
    The warm-turn cost and the stream pacing belong to the same family as prefill and generation — a
    tier that scaled the cold costs and left the warm ones and the SSE pacing alone would describe a box
    that is slower to load and then answers at ours.
    """
    tiny = sim.Profile(name="box", models={"small": 200.0, "unmodelled": 0.0}, latency_ms=10.0,
                       cache_hit_ms=30.0, stream_chunk_ms=10.0)
    plausible, _notes = sim.apply_cost_tier(tiny, "plausible")
    assert plausible.models["small"] == sim.PLAUSIBLE_LOAD_FLOOR_MS
    assert plausible.models["unmodelled"] == 0.0
    assert plausible.cache_hit_ms == 30.0 * sim.PLAUSIBLE_FACTOR
    assert plausible.stream_chunk_ms == 10.0 * sim.PLAUSIBLE_FACTOR
    impossible, _notes = sim.apply_cost_tier(tiny, "impossible")
    assert impossible.models["small"] == 0.0
    assert impossible.latency_ms == 0.0
    assert impossible.cache_hit_ms == 0.0
    assert impossible.stream_chunk_ms == 0.0, (
        "chunk pacing occupies the slot like any other cost; leaving it authored would keep a "
        "cost-free box occupying time per token"
    )


def test_an_impossible_box_makes_a_cold_turn_indistinguishable_from_a_warm_one() -> None:
    """The boundary the cost-pricing rules are stated against.

    #466's hold price, #355's hand-over yield and #381's lease ceiling are all arguments about what a
    swap costs. On this tier a cold load pays exactly what a warm turn pays, which is how each of them
    gets answered as a boundary rather than as a tolerance: a rule that still holds here is about
    ordering, and one that dissolves here was never about the pair, only about the cost.
    """
    calibrated, _notes = sim.apply_calibration(_authored(), BOX)
    engine = sim.Engine(profile=sim.apply_cost_tier(calibrated, "impossible")[0])
    cold, _warm = engine.plan("model-x", 1000, now=0.0)
    assert cold == 0.0, f"a cold load cost {cold} ms on a box where loads are free"
    warm, _warm = engine.plan("model-x", 1000, now=1.0)
    assert warm == cold, "a free load is only meaningful if cold and warm really do cost the same"


def test_a_model_that_inherits_the_engine_level_rate_moves_with_it() -> None:
    """The per-model maps are overrides, not the whole story: a model absent from one pays the
    engine-level figure, so a tier that scaled only the maps would leave most of a fleet un-moved."""
    base = sim.Profile(name="box", models={"m-a": 1000.0, "m-b": 1000.0}, prefill_ms_per_1k=200.0,
                       prefill_ms_per_1k_by_model={"m-a": 4000.0})
    engine = sim.Engine(profile=sim.apply_cost_tier(base, "plausible")[0])
    slow, _warm = engine.plan("m-a", 1000, now=0.0)
    fast, _warm = engine.plan("m-b", 1000, now=0.0)
    assert slow == sim.PLAUSIBLE_LOAD_FLOOR_MS + 4000.0 * sim.PLAUSIBLE_FACTOR
    assert fast == sim.PLAUSIBLE_LOAD_FLOOR_MS + 200.0 * sim.PLAUSIBLE_FACTOR


def test_an_unknown_tier_is_an_error_naming_the_three() -> None:
    """A typo'd tier would otherwise run a whole tuning answer on the measured fleet while the operator
    believed they had moved it — the same class of silence #411 closes for a missing measurement."""
    with pytest.raises(ValueError, match="unknown cost tier 'hyper'"):
        sim.apply_cost_tier(_authored(), "hyper")


def test_a_fleet_spec_can_be_impossible_on_top_of_a_calibration(tmp_path: Path) -> None:
    """The hand-over this ticket exists for, in the order that makes it expressible at all.

    Calibration runs first and writes real seconds, then the tier takes them away; the reverse order
    would scale authored constants and the header would still say the figures were measured. Provenance
    survives the scaling, because a report that cannot name which real box a hypothetical one was moved
    from is not comparable with anything.
    """
    (profile, _port), = sim.parse_fleet(_sidecar_spec(tmp_path, 'cost_tier = "impossible"\n'))
    assert profile.cost_tier == "impossible"
    assert profile.models == {"model-x": 0.0}
    assert profile.decode_ms_per_token_by_model == {"model-x": 0.0}
    assert profile.calibration_source == "box-a via p50"
    assert any("impossible" in n for n in profile.calibration_notes), profile.calibration_notes


def test_the_command_line_tier_is_only_what_a_spec_engine_left_said(tmp_path: Path) -> None:
    """A fleet holding one measured box and one hypothetical one at once *is* the measurement, so a
    flag must set the default and never overwrite an engine that named its own tier."""
    spec = tmp_path / "fleet.toml"
    spec.write_text(
        '[[engine]]\nname = "kept"\nport = 8121\nmodels = "m"\ncost_tier = "measured"\n'
        '[[engine]]\nname = "inherited"\nport = 8122\nmodels = "m"\n',
        encoding="utf-8",
    )
    kept, inherited = sim.parse_fleet(spec, default_tier="impossible")
    assert kept[0].cost_tier == "measured", "the flag overwrote an engine that had answered for itself"
    assert all("impossible" not in n for n in kept[0].calibration_notes)
    assert inherited[0].cost_tier == "impossible"
    assert any("impossible" in n for n in inherited[0].calibration_notes)


def test_the_engine_says_which_tier_it_is_running() -> None:
    """`/engine/stats` is what a run reads back, so it is where "which fleet was this" stops being a
    thing the operator has to remember beside the command line."""
    calibrated, _notes = sim.apply_calibration(_authored(), BOX)
    stats = sim.Engine(profile=sim.apply_cost_tier(calibrated, "plausible")[0]).stats(0.0)
    assert stats["cost_tier"] == "plausible"
    assert stats["calibration_source"] == "box-a via p50"


# --------------------------------------------------------------------------- whose numbers these are (#899)
# A ledger row is honest and still can be the wrong kind of measurement. #899's read of the live fleet
# (2026-12-16, 135 027 rows) found `box-anon` — engine kind `openai` — reporting prefill at 6 855 091 ms/1k
# with decode at 0.9 ms/token on the same machine, and found a real weight-loading box reporting a 9 ms load
# beside its own 34 s ones. The reader
# cannot tell a plausible figure from an implausible one: legitimate prefill on real engines spans 42 ms/1k
# to 17 642 ms/1k on one machine, so any band wide enough to admit what is real excludes nothing. What it
# can do is say *whose* the figures are, and put a machine's own measured loads side by side. Those are the
# two instruments these tests guard. Whether the simulator may build an engine from a relay's figures at
# all is ruled (option A, 29355): it may — and these legs guard the flag that rides with it.


def test_the_sidecar_records_what_kind_of_engine_each_machine_is(tmp_path: Path) -> None:
    """The pair is the unit every consumer reads, so the kind rides on the pair (#899).

    A machine absent from `facts` is recorded as None rather than guessed a box: that is both the
    server this token cannot see and the one discovery never fingerprinted, and #899's whole point is that
    "we do not know what this machine is" is not the same as "it loads weights".
    """
    since = datetime(2026, 11, 20, tzinfo=UTC)
    doc = cal.sidecar_doc(
        [_row(id=1, server_name="box-a", warm_gate_ms=4200),
         _row(id=2, server_name="box-anon", warm_gate_ms=4200)],
        base_url="https://router.example", since=since, until=since + timedelta(days=7),
        facts={"box-a": cal.ServerFact(engine_type="llama.cpp", single_model_mode=True)})
    path = tmp_path / "calibration.json"
    cal.save(path, doc)

    back = cal.load(path)
    assert back["box-a"]["model-x"].engine_type == "llama.cpp"
    assert back["box-anon"]["model-x"].engine_type is None


def test_the_sidecar_records_which_machines_can_have_a_load_figure_at_all(tmp_path: Path) -> None:
    """#930: `warm_gate_ms` is stamped only inside `if ch.server.single_model_mode …`
    (`proxy/router.py:4963`), so the flag decides both whether a pair's load figure can exist and whether
    its prefill figure is a prefill rather than a load that reached `ttft_ms` instead (#928).

    The three states stay distinct. `False` is a fact about the machine — its ledger cannot see loads;
    `None` is a fact about the read — the server was not in this token's list. Merging them, which is what
    a plain boolean would, turns "I did not look" into "it does not load": #66's confusion, and #910
    measured `single_model_mode` flipping between two adjacent weeks, so a merged state would also make a
    machine's silence look like a property of it.
    """
    since = datetime(2026, 12, 14, tzinfo=UTC)
    doc = cal.sidecar_doc(
        [_row(id=1, server_name="on-by-word", warm_gate_ms=4200),
         _row(id=2, server_name="on-by-inference", warm_gate_ms=4200),
         _row(id=3, server_name="gate-off"),
         _row(id=4, server_name="never-seen")],
        base_url="https://router.example", since=since, until=since + timedelta(days=7),
        facts={"on-by-word": cal.ServerFact(engine_type="llama.cpp", single_model_mode=True,
                                            single_model_inferred=False),
               "on-by-inference": cal.ServerFact(engine_type="omlx", single_model_mode=True,
                                                 single_model_inferred=True),
               "gate-off": cal.ServerFact(engine_type="strata", single_model_mode=False)})
    path = tmp_path / "calibration.json"
    cal.save(path, doc)

    back = cal.load(path)
    assert (back["on-by-word"]["model-x"].single_model_mode,
            back["on-by-word"]["model-x"].single_model_inferred) == (True, False)
    assert (back["on-by-inference"]["model-x"].single_model_mode,
            back["on-by-inference"]["model-x"].single_model_inferred) == (True, True)
    assert back["gate-off"]["model-x"].single_model_mode is False
    # The machine nobody answered for is unknown, and not off.
    assert back["never-seen"]["model-x"].single_model_mode is None
    assert back["never-seen"]["model-x"].single_model_inferred is None
    assert cal.gate_sentence(back["on-by-word"]["model-x"]) == "warm gate on by operator"
    assert cal.gate_sentence(back["on-by-inference"]["model-x"]) == "warm gate on by inference"
    assert cal.gate_sentence(back["gate-off"]["model-x"]) == "warm gate off"
    assert cal.gate_sentence(back["never-seen"]["model-x"]) == "warm gate unknown"


def test_the_three_gate_states_come_back_as_three_lists_never_one_count() -> None:
    """Which machine lands in which list is the whole output, so the partition is asserted directly.

    A machine is listed only when all its pairs agree; they always do in a file this module wrote, because
    the flag is stamped per machine. Disagreement means a hand-edited sidecar, and naming nothing beats
    picking a pair at random.
    """
    machines = {
        "gate-off": {"m": _measured("gate-off", "m", engine_type="strata", single_model_mode=False,
                                    single_model_inferred=False)},
        "off-2": {"m": _measured("off-2", "m", engine_type="strata", single_model_mode=False)},
        "on": {"m": _measured("on", "m", engine_type="llama.cpp", single_model_mode=True)},
        "inferred": {"m": _measured("inferred", "m", engine_type="omlx", single_model_mode=True,
                                    single_model_inferred=True)},
        "unseen": {"m": _measured("unseen", "m")},
    }
    assert cal.gate_off_machines(machines) == ["gate-off", "off-2"]
    assert cal.gate_unknown_machines(machines) == ["unseen"]
    assert cal.gate_inferred_machines(machines) == ["inferred"]


def test_a_machine_that_never_loads_weights_is_named_and_so_is_one_that_is_unknown() -> None:
    """Two different absences, said two different ways.

    `openai` and `llm_router` are families the router's own wording calls what they are: the first is the
    OpenAI-compatible floor, the second (#139) "the endpoint is not an engine at all". A machine with no
    kind recorded is neither, and an empty relay list only means "every machine here is a box" if the
    reader also says how many machines said nothing at all.
    """
    machines = {
        "box-anon": {"m": _measured("box-anon", "m", engine_type="openai")},
        "other-router": {"m": _measured("other-router", "m", engine_type="llm_router")},
        "box-anon": {"m": _measured("box-anon", "m", engine_type="llama.cpp")},
        "mystery": {"m": _measured("mystery", "m")},
    }
    assert cal.relay_machines(machines) == [("other-router", "llm_router"), ("box-anon", "openai")]
    assert cal.unknown_kind_machines(machines) == ["mystery"]


def test_the_non_loading_kinds_are_names_the_router_actually_uses() -> None:
    """`EngineType` is spelled by the app, and this script restates two of its values rather than
    importing the app — the same reason the decode floor above is restated and pinned. A renamed family
    would leave the list naming a kind no server can have, and the warning would stop firing on exactly
    the machines it exists for, silently."""
    assert {"openai", "llm_router"} == cal.NON_LOADING_ENGINE_KINDS
    assert {kind.value for kind in EngineType} >= cal.NON_LOADING_ENGINE_KINDS


def test_a_machines_measured_loads_are_printed_against_each_other_not_against_a_constant() -> None:
    """The instrument that caught the 9 ms load, with no threshold in it.

    A machine's own other loads are the comparison that makes "9 ms model load" visible; an absolute band
    cannot do it, because a small weight beside a large one legitimately differs by an order of magnitude.
    So both extremes are named with their pair and their sample count, a machine with one measured load is
    left alone (there is nothing beside it), and the judgement stays with the person about to price a lease
    off the figure.
    """
    machines = {
        "box-anon": {
            "gemma-4-e4b": _measured("box-anon", "gemma-4-e4b", engine_type="llama.cpp",
                                     swap_ms_p50=9.0, swap_samples=75),
            "qwen3.5-9b": _measured("box-anon", "qwen3.5-9b", engine_type="llama.cpp",
                                    swap_ms_p50=34447.0, swap_samples=1),
            "embed": _measured("box-anon", "embed", engine_type="llama.cpp",
                               swap_ms_p50=5948.0, swap_samples=4),
        },
        "one-load": {"m": _measured("one-load", "m", engine_type="vllm",
                                    swap_ms_p50=1000.0, swap_samples=2)},
        "no-loads": {"m": _measured("no-loads", "m", engine_type="vllm")},
    }
    lines = cal.measured_load_spreads(machines)
    assert len(lines) == 1, "a machine with one or no measured load has nothing beside itself"
    assert lines[0].startswith("box-anon: loads 9.0 ms (gemma-4-e4b, n=75) .. 34447 ms (qwen3.5-9b, n=1)")
    assert "over 3 pair(s)" in lines[0]


async def test_the_facts_come_from_the_servers_record_and_the_live_row_wins_a_name(monkeypatch) -> None:
    """`GET /admin/api/v1/servers?deleted=all`, because the window can hold traffic for a server that was
    revoked since, and both the kind and the warm-gate flag of that traffic are the ones it went to.

    A name can appear twice when a tombstone and the live server that reused it (#677 keeps active names
    unique) are both in the answer, in either order: the live row is the one whose fingerprint and settings
    match what is routing now.
    """
    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> list[dict]:
            return servers

    class _Client:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

        async def get(self, url: str, *, params: dict, **_kw) -> _Response:
            assert url == "https://router.example/admin/api/v1/servers", url
            assert params == {"deleted": "all"}, params
            return _Response()

    class _Httpx:
        AsyncClient = _Client

    servers = [
        {"id": 1, "name": "box-anon", "engine_type": "llama.cpp", "deleted": False,
         "single_model_mode": True, "single_model_inferred": False},
        {"id": 2, "name": "box-anon", "engine_type": "openai", "deleted": False,
         "single_model_mode": False, "single_model_inferred": False},
        {"id": 3, "name": "revoked", "engine_type": "ollama", "deleted": True},
        {"id": 4, "name": "reused", "engine_type": "strata", "deleted": True,
         "single_model_mode": True, "single_model_inferred": True},
        {"id": 5, "name": "reused", "engine_type": "omlx", "deleted": False,
         "single_model_mode": True, "single_model_inferred": True},
        {"id": 6, "name": "reused-again", "engine_type": "vllm", "deleted": False},
        {"id": 7, "name": "reused-again", "engine_type": "lmstudio", "deleted": True},
    ]
    monkeypatch.setitem(sys.modules, "httpx", _Httpx)

    facts = await cal.read_server_facts("https://router.example", "token")
    assert {name: fact.engine_type for name, fact in facts.items()} == {
        "box-anon": "llama.cpp", "box-anon": "openai", "revoked": "ollama",
        "reused": "omlx", "reused-again": "vllm"}
    # #930: the flag rides with the kind, from the same row and the same read. `ServerOut` answers a bool
    # for both, so a machine with the gate off reads False here and `None` only for a server the token
    # cannot see at all — the two states the readers keep apart.
    assert facts["box-anon"].gate() == "warm gate on by operator"
    assert facts["box-anon"].gate() == "warm gate off"
    assert facts["reused"].gate() == "warm gate on by inference"
    assert facts["revoked"].gate() == "warm gate unknown"


def test_the_read_prints_the_relay_and_each_machines_own_load_spread(monkeypatch, tmp_path, capsys) -> None:
    """The summary is the instrument, so it is tested as output, not as a return value a caller ignores.

    Both sentences have to land in the same place a human reads them — beside the figures — because the
    failure they exist for is a number reaching a ticket with neither attached to it.
    """
    token_file = tmp_path / "token"
    token_file.write_text("admin-token", encoding="utf-8")
    out = tmp_path / "calibration.json"

    rows = [
        _row(id=1, server_name="box-anon", model_resolved="gemma-4-e4b", warm_gate_ms=9),
        _row(id=2, server_name="box-anon", model_resolved="gemma-4-e4b", warm_gate_ms=11),
        _row(id=3, server_name="box-anon", model_resolved="qwen3.5-9b", warm_gate_ms=34447),
        # 3 598 667 ms per 1 000 uncached tokens: the figure #899 measured on a relay, where `prefill_ms`
        # is the remote's time-to-first-token and none of it is a box rebuilding a prefix.
        _row(id=4, server_name="box-anon", model_resolved="gemma-3-4b", prefill_ms=35986670,
             uncached_tokens=10000),
    ]

    async def _rows(base: str, token: str, _since: datetime, _until: datetime) -> list[dict]:
        return rows

    async def _facts(base: str, token: str) -> dict[str, cal.ServerFact]:
        return {"box-anon": cal.ServerFact(engine_type="llama.cpp", single_model_mode=True),
                "box-anon": cal.ServerFact(engine_type="openai", single_model_mode=False)}

    monkeypatch.setattr(cal, "read_rows", _rows)
    monkeypatch.setattr(cal, "read_server_facts", _facts)
    monkeypatch.setattr(sys, "argv", ["calibration", "--base-url", "https://router.example",
                                      "--token-file", str(token_file), "--window", "7d",
                                      "--out", str(out)])
    cal.main()

    printed = capsys.readouterr().out
    assert "box-anon (openai)" in printed, printed
    assert "never load weights" in printed, printed
    assert "box-anon: loads 9.0 ms (gemma-4-e4b" in printed, printed
    assert "34447 ms (qwen3.5-9b" in printed, printed
    # and the kinds are not just printed — they are what the file now carries.
    assert cal.load(out)["box-anon"]["gemma-3-4b"].engine_type == "openai"
    # #930: `box-anon` carries no warm gate, and the read says what that means, because the alternative
    # reading of its empty load column — "its loads are fast" — is wrong and would price a lease.
    assert "1 machine(s) have no warm gate" in printed, printed
    assert "box-anon" in printed.split("1 machine(s) have no warm gate")[1].split("\n")[0], printed
    assert "#928 D is the ruling that refuses" in printed, printed


def test_a_calibration_from_a_machine_that_never_loads_weights_says_so() -> None:
    """The sentence an operator needs before the run, not after the report.

    The figures are still applied — #900 ruled warn, not refuse (option A, 29355) — and the notes that the
    sim prints at start-up carry the reason a load window or a prefill rate off a relay is not one.

    The wording says *"not a box the router watches loading weights"* rather than *"someone else's API"*
    because the live read found `box-anon` fingerprinted `openai` while advertising `kokoro`
    and `parakeet-tdt-0.6b-v3`. What is true of an upstream API and of an OpenAI-shaped shim alike is that no
    weights come in where the router is looking; that is the claim worth stating, and the remote-only version
    would have been an inference this repo has no evidence for — the fingerprint records the door, never what
    is behind it.
    """
    relay = {"box-anon": {"model-x": _measured("box-anon", "model-x", engine_type="openai", samples=4,
                                                swap_ms_p50=1200.0, swap_samples=3,
                                                decode_ms_per_token_p50=0.9, decode_samples=4,
                                                prefill_ms_per_1k_p50=6855091.0, prefill_samples=4)}}
    profile = sim.Profile(name="sim-box", models={"model-x": 4000.0}, latency_ms=50.0)
    calibrated, notes = sim.apply_calibration(profile, relay, machine="box-anon")

    assert calibrated.calibration_engine_type == "openai"
    assert any("engine kind openai on box-anon" in n and "not a box the router watches loading weights"
               in n for n in notes), notes
    assert calibrated.calibration_source == "box-anon via p50"


def test_a_named_box_gets_no_such_note_and_an_unfingerprinted_machine_gets_one() -> None:
    """The note is about not knowing, so a box that says it is a box must not collect it.

    `llama.cpp` is the ordinary case and gets none of the two sentences; a machine recorded with no kind
    gets the unknown one, which is a real state on the live fleet — `engine_type` stays None until
    discovery fingerprints the endpoint.
    """
    measured = {"swap_ms_p50": 9000.0, "swap_samples": 5}
    named, notes = sim.apply_calibration(sim.Profile(name="sim", models={"model-x": 1.0}),
                                         {"box-a": {"model-x": _measured("box-a", "model-x",
                                                                         engine_type="llama.cpp",
                                                                         **measured)}},
                                         machine="box-a")
    assert named.calibration_engine_type == "llama.cpp"
    assert not any("engine kind" in n for n in notes), notes

    quiet, notes = sim.apply_calibration(sim.Profile(name="sim", models={"model-x": 1.0}),
                                         {"mystery": {"model-x": _measured("mystery", "model-x",
                                                                           **measured)}},
                                         machine="mystery")
    assert quiet.calibration_engine_type is None
    assert any("engine kind unknown on mystery" in n for n in notes), notes


def test_the_engine_reports_the_kind_of_the_machine_its_figures_came_from() -> None:
    """`/engine/stats` alongside the tier (#898): a reader of a run has to be able to ask "what kind of
    thing was this machine" without going back to the sidecar."""
    calibrated, _notes = sim.apply_calibration(_authored(), BOX)
    stats = sim.Engine(profile=calibrated).stats(0.0)
    assert stats["calibration_engine_type"] == "llama.cpp"
    assert stats["calibration_source"] == "box-a via p50"


def test_the_start_up_line_names_the_machine_and_what_kind_of_thing_it_was() -> None:
    """The header is where most runs get to say any of this, so the sentence is a function rather than an
    expression inside a `print` nothing can reach without starting a server.

    Three shapes, all of them real: no calibration at all, where naming a kind would be naming nothing;
    a calibrated box; and a calibration that recorded no kind, which reads unknown and not box.
    """
    authored = sim.provenance_line(sim.Profile(name="sim", models={}))
    assert "authored constants throughout" in authored
    assert "engine kind" not in authored, authored

    box, _notes = sim.apply_calibration(_authored(), BOX)
    assert ("calibrated from box-a via p50 (engine kind llama.cpp, warm gate on by operator)"
            in sim.provenance_line(box))

    quiet, _notes = sim.apply_calibration(
        _authored(), {"mystery": {"model-x": _measured("mystery", "model-x", swap_ms_p50=9000.0,
                                                        swap_samples=5)}},
        machine="mystery")
    assert "(engine kind unknown, warm gate unknown)" in sim.provenance_line(quiet)


def test_a_machine_with_its_warm_gate_off_is_not_reported_as_loading_cheaply() -> None:
    """The second half of #930: the same warning-shaped sentence, said by the engine too.

    A calibration over a machine whose `single_model_mode` is off has no load figure by construction
    (`proxy/router.py:4963`), so every pair on it comes back UNMEASURED and the sim quietly keeps the
    authored constant. Without the note the run reads as "this box loads fast enough that the ledger never
    caught it", which is the opposite of the truth, and the prefill figure that *did* survive is not a
    prefill rate but a load inside `ttft_ms` divided by tokens (#928).

    Still a warning and not a refusal: whether such a calibration may be applied at all is #900's.
    """
    gateless = {"quiet-box": {"model-x": _measured(
        "quiet-box", "model-x", engine_type="strata", single_model_mode=False, samples=40,
        decode_ms_per_token_p50=18.0, decode_samples=30, prefill_gateless_rows=25)}}
    profile = sim.Profile(name="sim-box", models={"model-x": 4000.0}, latency_ms=50.0,
                          prefill_ms_per_1k=250.0)
    calibrated, notes = sim.apply_calibration(profile, gateless, machine="quiet-box")

    assert calibrated.calibration_gate == "warm gate off"
    assert any("warm gate off on quiet-box" in n and "not its loads being cheap" in n
               for n in notes), notes
    assert any("#928 D refuses its prefill rows" in n for n in notes), notes
    # #928 D applied: the sidecar for a gate-less box carries no prefill rate at all, so the sim keeps the
    # authored constant and says the rows were refused rather than missing.
    assert calibrated.prefill_ms_per_1k_by_model.get("model-x") is None
    assert calibrated.prefill_ms_per_1k == 250.0
    assert any("25 row(s) refused" in n and "UNMEASURED prefill" in n for n in notes), notes
    # The generation figure is still applied — that decision is #900's, and nothing here takes it.
    assert calibrated.decode_ms_per_token_by_model["model-x"] == 18.0


def test_a_prefill_rate_over_the_whole_prompt_is_said_on_the_run() -> None:
    """#928 E's cost, printed where the figure is used rather than only in the sidecar.

    A rate divided by the whole prompt is usable and it is an estimate: an engine that hit its prefix cache
    and said nothing has that work charged to it, so the number is a ceiling on the box's prefill speed. A
    run that prices a hand-over should know which of the two it is holding, which is why the note names the
    fraction of rows and not just the fact.
    """
    estimated = {"lmstudio": {"model-x": _measured(
        "lmstudio", "model-x", engine_type="lmstudio", single_model_mode=True, samples=12,
        swap_ms_p50=9000.0, swap_samples=4, prefill_ms_per_1k_p50=1200.0, prefill_samples=10,
        prefill_prompt_token_samples=10)}}
    calibrated, notes = sim.apply_calibration(_authored(), estimated, machine="lmstudio")
    assert calibrated.prefill_ms_per_1k_by_model["model-x"] == 1200.0
    assert any("over the **whole prompt** (10 of 10 rows)" in n and "#486" in n for n in notes), notes


def test_a_measured_uncached_rate_collects_no_estimate_note() -> None:
    """The ordinary box: a cached count arrived, so the denominator is measured and no sentence about an
    estimate is printed. Asserted because the E note is worded like a warning, and a fleet read where most
    machines report cache counts must not print it for all of them."""
    calibrated, notes = sim.apply_calibration(_authored(), BOX)
    assert calibrated.prefill_ms_per_1k_by_model["model-x"] == 2963.0
    assert not any("whole prompt" in n for n in notes), notes


def test_a_machine_the_read_could_not_answer_for_says_unknown_and_never_off() -> None:
    """#66's rule applied to the gate: absence is not a state of the machine.

    `ServerOut` answers a bool for `single_model_mode`, so `None` here only ever means the server row was
    not in the answer — invisible to this token, or deleted before the read asked about active servers.
    Calling that "off" would let a narrower token silently change what a calibration says a fleet can show.
    """
    unseen = {"nobody-answered": {"model-x": _measured("nobody-answered", "model-x",
                                                       swap_ms_p50=9000.0, swap_samples=5)}}
    calibrated, notes = sim.apply_calibration(sim.Profile(name="sim", models={"model-x": 1.0}),
                                              unseen, machine="nobody-answered")
    assert calibrated.calibration_gate == "warm gate unknown"
    assert any("warm gate state unknown on nobody-answered" in n for n in notes), notes
    assert not any("warm gate off" in n for n in notes), notes


def test_a_gate_on_by_inference_is_named_as_a_verdict_still_standing() -> None:
    """#255's provenance is load-bearing here, not decorative.

    Inference turns the flag on and never off, so `single_model_mode` true with `single_model_inferred`
    true is an earlier fingerprint's decision nobody has re-checked. It still lets `warm_gate_ms` be
    stamped — the figures are fine — but the operator never said this box is single-model, and a run priced
    from it should be able to see that without opening the Settings page.
    """
    inferred = {"omlx-box": {"model-x": _measured("omlx-box", "model-x", engine_type="omlx",
                                                  single_model_mode=True, single_model_inferred=True,
                                                  swap_ms_p50=9000.0, swap_samples=5)}}
    calibrated, notes = sim.apply_calibration(sim.Profile(name="sim", models={"model-x": 1.0}),
                                              inferred, machine="omlx-box")
    assert calibrated.calibration_gate == "warm gate on by inference"
    assert any("by inference rather than by anybody's word" in n and "(#255)" in n
               for n in notes), notes


def test_a_gate_the_operator_set_collects_no_note() -> None:
    """The ordinary case: the flag is the operator's, the gate runs, the ledger shows its loads.

    Asserted because the three notes above are close enough in wording that "no note for a healthy box" is
    the only thing separating a warning from noise, and the sim prints its notes to every run.
    """
    calibrated, notes = sim.apply_calibration(_authored(), BOX)
    assert calibrated.calibration_gate == "warm gate on by operator"
    assert not any("warm gate" in n for n in notes), notes
    assert "warm gate on by operator" in sim.provenance_line(calibrated)


def test_the_engine_reports_the_gate_of_the_machine_its_figures_came_from() -> None:
    """`/engine/stats` beside the kind and the tier (#898, #899): a reader of a run has to be able to ask
    "could this machine's ledger ever show a load" without going back to the sidecar."""
    calibrated, _notes = sim.apply_calibration(_authored(), BOX)
    stats = sim.Engine(profile=calibrated).stats(0.0)
    assert stats["calibration_gate"] == "warm gate on by operator"
    assert stats["calibration_engine_type"] == "llama.cpp"



# ------------------------------------------------------------------- what a figure cannot mean (#931)
def test_a_prefill_clock_with_no_denominator_is_named() -> None:
    """The case #910 measured on `box-anon`: a real time-to-first-token, and no token column to divide it
    by, on every row. The rate cannot be sampled there at any length of window, and nothing in the reader
    said so (#931)."""
    rows = [_row(server_name="blind", model_resolved="model-x", prefill_ms=1_200, uncached_tokens=None),
            _row(server_name="blind", model_resolved="model-x", prefill_ms=1_400, uncached_tokens=None)]
    assert cal.prefill_blind_machines(rows) == ["blind"]
    # And the figure really is unmeasurable, so the line is not describing a pair that reported a rate:
    assert _one(rows, machine="blind").prefill_ms_per_1k_p50 is None


def test_a_machine_that_reports_prompt_tokens_is_not_named() -> None:
    """One row with a denominator is enough to say the column is writable, which is the whole claim the
    line makes. Naming a machine whose rate exists would turn a diagnosis into noise.

    #928 E widened what counts as a denominator: `prompt_tokens` is one, because a missing cached count now
    means zero cached rather than unsamplable. This is `box-anon` after E — a real rate over the prompt,
    named as an estimate, and no longer blind.
    """
    rows = [_row(server_name="honest", model_resolved="model-x", prefill_ms=1_200, uncached_tokens=600),
            _row(server_name="estimate", model_resolved="model-x", prefill_ms=1_200, prompt_tokens=1_000)]
    assert cal.prefill_blind_machines(rows) == []


def test_a_machine_with_no_prefill_rows_at_all_is_not_named() -> None:
    """The sampling case, kept separate on purpose (#931).

    A window with no usable prefill clock is fixed by reading longer; a machine that never writes the
    denominator is not. Merging them would send a reader to a longer window for a fact no window holds,
    which is the confusion #930's split reason line was written to remove and this line continues.
    """
    rows = [_row(server_name="quiet", model_resolved="model-x", prefill_ms=None, uncached_tokens=None)]
    assert cal.prefill_blind_machines(rows) == []


def test_a_zero_denominator_is_a_full_cache_rather_than_a_missing_column() -> None:
    """`0` is an answer and NULL is the absence of one (#66).

    A fully cached prompt genuinely leaves the engine nothing to process, so dividing by it is undefined
    for a reason; calling that machine blind would tell the operator their engine is not reporting when it
    is reporting a cache hit.
    """
    rows = [_row(server_name="cached", model_resolved="model-x", prefill_ms=12, uncached_tokens=0)]
    assert cal.prefill_blind_machines(rows) == []


def test_rows_that_priced_nothing_cannot_make_a_machine_look_blind() -> None:
    """Refusals and router-side estimate rows are dropped from every quantity, so they get no vote here
    either. A storm of 503s against a machine with no token columns must not read as a column problem."""
    rows = [_row(server_name="liar", model_resolved="model-x", status=503, prefill_ms=900),
            _row(server_name="liar", model_resolved="model-x", router_work=True, prefill_ms=900),
            _row(server_name="liar", model_resolved="model-x", prefill_ms=900, uncached_tokens=400)]
    assert cal.prefill_blind_machines(rows) == []
    # And the machine is still not named when the only rows carrying a prefill clock are the ones that
    # priced nothing: a machine that spent the window refusing has an empty prefill column for a reason,
    # and "your engine reports no token counts" is the wrong thing to tell its operator.
    assert cal.prefill_blind_machines(rows[:2]) == []


def test_the_reader_names_the_machine_that_could_never_divide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A census nobody prints is a decoy (#411), so this is checked through `main` rather than only on the
    predicate, and against a healthy machine in the same read."""
    token = tmp_path / "token"
    token.write_text("an-admin-token", encoding="utf-8")
    rows = [_row(server_name="blind", model_resolved="model-x", prefill_ms=1_200, uncached_tokens=None),
            _row(server_name="honest", model_resolved="model-x", prefill_ms=1_200, uncached_tokens=600)]

    async def _rows(base: str, tok: str, since: datetime, until: datetime) -> list[dict]:
        return list(rows)

    async def _facts(base: str, tok: str) -> dict[str, cal.ServerFact]:
        return {}

    monkeypatch.setattr(cal, "read_rows", _rows)
    monkeypatch.setattr(cal, "read_server_facts", _facts)
    monkeypatch.setattr(sys, "argv", ["calibration", "--base-url", "https://router.example",
                                      "--token-file", str(token), "--window", "7d",
                                      "--out", str(tmp_path / "calibration.json")])
    cal.main()
    printed = capsys.readouterr().out
    assert "1 machine(s) write a prefill clock and no token count at all" in printed
    assert "blind" in printed.split("no token count at all")[1].splitlines()[0]
    assert "honest" not in printed.split("no token count at all")[1].splitlines()[0]
    assert "#216's denominator" in printed
    # The swap reason line (#930) is a separate sentence about a separate column, and both machines above
    # have no load window either. Asserted together because the first version of this ticket's line
    # risked replacing that one rather than sitting beside it.
    assert "report swap=UNMEASURED" in printed


def test_a_machine_that_only_lacks_a_cached_count_is_named_as_an_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#928 E moves which line a machine lands on: no cached count is no longer "cannot be sampled", it is
    "sampled over the prompt, and the figure is a ceiling". The two lines are printed in the same read, so
    the split is what a reader actually sees.

    `blind` reports no token count of either kind, so it stays on the first line. `lmstudio` reports prompt
    tokens, so it moves to the estimate line and its rate exists.
    """
    token = tmp_path / "token"
    token.write_text("an-admin-token", encoding="utf-8")
    rows = [_row(server_name="blind", model_resolved="model-x", prefill_ms=1_200),
            _row(server_name="lmstudio", model_resolved="model-x", prefill_ms=1_200, prompt_tokens=1_000)]

    async def _rows(base: str, tok: str, since: datetime, until: datetime) -> list[dict]:
        return list(rows)

    async def _facts(base: str, tok: str) -> dict[str, cal.ServerFact]:
        return {"blind": cal.ServerFact(single_model_mode=True),
                "lmstudio": cal.ServerFact(single_model_mode=True)}

    monkeypatch.setattr(cal, "read_rows", _rows)
    monkeypatch.setattr(cal, "read_server_facts", _facts)
    monkeypatch.setattr(sys, "argv", ["calibration", "--base-url", "https://router.example",
                                      "--token-file", str(token), "--window", "7d",
                                      "--out", str(tmp_path / "calibration.json")])
    cal.main()
    printed = capsys.readouterr().out
    assert "1 machine(s) report no cached count" in printed
    assert "lmstudio" in printed.split("report no cached count")[1].splitlines()[0]
    assert "blind" not in printed.split("report no cached count")[1].splitlines()[0]
    assert "silent cache hit" in printed
