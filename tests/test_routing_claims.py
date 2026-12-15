"""#476: the bounded-claim primitive the router's affinity records share.

The maintainer ruled (comment 15147, 2026-11-28) that `previous_response_id`, the connection pin and a
residency hold stay **three records** — three tables, three TTLs, three invalidation rules — and that
what they share is the bounded-claim primitive, named there as *bounded duration, who may end it, what it
costs its holder*. This file is the unit proof of that primitive, on its own and at each of the call
sites that moved into it:

* `tightest` — the bound a claim acts on comes back **with its name**, and the ordering rule that decides
  which one wins when two agree (#446's finding, #478's lease half, #632's borrower allowance).
* `DeadlineClock` — a deadline expires or it is ended, and only the record that owns the claim knows
  which. Plus the ceiling, and the order entries leave it by (§5's discardability).
* `prefix_cost_ms` — one arithmetic for the price of rebuilding a prefix, which eight expressions in four
  modules used to write for themselves (#438's wrong fleet rate becomes one place to fix).

The tests are pure unit tests: no app, no fleet, no clock waiting. The behaviour they pin is arithmetic
and table discipline, and both were previously spread thin enough that each shadow only proved *its own*
half of a number.
"""
from __future__ import annotations

import re
from pathlib import Path

from buncha_ai.config import Settings
from buncha_ai.routing import claims, displacement, residency, warmth

SRC = Path(__file__).resolve().parent.parent / "packages" / "router" / "src" / "buncha_ai"


# ── bounded duration: which bound a claim acts on, and the name that says why ──────────────────


def test_the_earliest_bound_wins_and_its_name_travels_with_it():
    """A wait and the reason for it are one answer, not two that happen to agree.

    #446's finding was that `residency_wait_ms` of 300 000 could mean "one measured turn" or "the
    ceiling, because nothing shorter was known", and the row could not say which. A function that
    returned the number and left the caller to name it separately is where that split came from.
    """
    name, ms = claims.tightest(
        (("window", 4_000.0), ("turn", 1_200.0), ("grace", 9_000.0)), otherwise=("hold-cap", 300_000.0)
    )
    assert (name, ms) == ("turn", 1_200.0)


def test_the_bound_that_is_always_true_wins_a_tie():
    """A named bound must be *strictly* sooner to be worth naming.

    `otherwise` is the bound that always holds — the caller's own ceiling for a residency wait, the idle
    release for a model lease. When a speculative bound agrees with it exactly, naming the speculative one
    would have the row claim a reason the router never measured: the wait would have been the ceiling
    whatever that bound said.
    """
    name, ms = claims.tightest((("turn", 500.0),), otherwise=("hold-cap", 500.0))
    assert (name, ms) == ("hold-cap", 500.0)
    name, ms = claims.tightest((("turn", 499.99),), otherwise=("hold-cap", 500.0))
    assert (name, ms) == ("turn", 499.99)


def test_bounds_listed_in_the_order_they_would_be_blamed_win_among_themselves():
    """Among measured bounds, the caller's ordering is the tie-break, so it can choose what to report.

    The acting residency path lists the grace before the window on the one branch where both apply,
    because the grace is the boundary it is holding a claim against and the window is the news that a run
    already ended. Order is therefore part of the call, not an accident of it — and it must be stable, or
    two arrivals with equal bounds get different reasons.
    """
    name, _ms = claims.tightest(
        (("grace", 7_000.0), ("window", 7_000.0)), otherwise=("hold-cap", 300_000.0)
    )
    assert name == "grace"
    name, _ms = claims.tightest(
        (("window", 7_000.0), ("grace", 7_000.0)), otherwise=("hold-cap", 300_000.0)
    )
    assert name == "window"


def test_a_claim_with_nothing_measured_reports_only_its_ceiling():
    """An empty list of bounds is "nothing was known", which is the fallback with the fallback's name.

    #441 found a fleet pinned to its 300 s hold ceiling by a bound that was really the ceiling in
    disguise; the only way to see that is for the answer to say so when there is nothing else to say.
    """
    assert claims.tightest((), otherwise=("hold-cap", 300_000.0)) == ("hold-cap", 300_000.0)


def test_a_residency_wait_of_exactly_the_cap_says_which_reason_it_is():
    """The acting path's wrapper adds millisecond rounding and nothing else.

    `residency._tightest` is what every hold answer goes through, so the tie rule and the cap's own name
    have to survive the rounding: `cap-spent` rows and `hold-cap` waits are counted from the same column.
    """
    assert residency._tightest((("turn", 300_000.0),), 300_000.0) == (300_000, "hold-cap")
    assert residency._tightest((("turn", 1_234.5),), 300_000.0) == (1_234, "turn")
    assert residency._tightest((), 300_000.0) == (300_000, "hold-cap")


def test_the_lease_half_names_idle_when_the_lease_is_not_sooner():
    """#478's other call site, for the same reason: `bound_by` is read as the rule that ended the run.

    A resident always has the idle release; `model_lease_s` earns the name `"lease"` only by being the
    earlier of the two. When the lease stamp and the grace agree, the line must read `idle`.
    """
    settings = Settings(model_lease_s=180.0, model_lease_idle_release_s=60.0)
    warmth._lease_taken_at.clear()
    now = 1_000.0

    # No lease stamp at all: the grace alone, exactly as before #478.
    until, bound = warmth._claim_deadline(7, "m", now - 10.0, now, settings)
    assert bound == "idle"
    assert until == now - 10.0 + settings.model_lease_idle_release_s

    # The lease is strictly sooner.
    warmth._lease_taken_at[(7, "m")] = now - 1_000.0
    until, bound = warmth._claim_deadline(7, "m", now - 10.0, now, settings)
    assert bound == "lease"
    assert until == now - 1_000.0 + settings.model_lease_s

    # The lease is later: the grace still bounds the run, and the row must not blame the lease.
    warmth._lease_taken_at[(7, "m")] = now
    until, bound = warmth._claim_deadline(7, "m", now - 10.0, now, settings)
    assert bound == "idle"
    assert until == now - 10.0 + settings.model_lease_idle_release_s

    # And a tie is not "sooner".
    warmth._lease_taken_at[(7, "m")] = (now - 10.0 + settings.model_lease_idle_release_s) - settings.model_lease_s
    _until, bound = warmth._claim_deadline(7, "m", now - 10.0, now, settings)
    assert bound == "idle"
    warmth._lease_taken_at.clear()


# ── who may end it: a deadline that expires, and one that is ended ──────────────────────────────


def test_a_claim_can_be_ended_without_waiting_for_it():
    """The reason the clock exists instead of being a dict with a subtraction at each call site.

    #400's waiter that has already waited as long as the hold has left to run, #312's engine that answered
    again, #132's machine that went offline: each *ends* a window early, and the record that ended it is
    the one that knows why. A caller reading `remaining_s` cannot tell the two events apart and must not
    try to — but the owner has to be able to act on its own observation.
    """
    clock = claims.DeadlineClock(4_096)
    clock.arm(("key", "model"), 30.0, now=100.0)
    assert clock.remaining_s(("key", "model"), now=110.0) == 20.0
    assert clock.armed(("key", "model")) is True

    assert clock.end(("key", "model")) is True
    assert clock.remaining_s(("key", "model"), now=110.0) == 0.0
    assert clock.armed(("key", "model")) is False
    assert clock.end(("key", "model")) is False  # ending a claim that is not held is not an event


def test_a_deadline_that_ran_out_is_absent_and_swept():
    """Expiry is a fact about the past: a window with nothing left no longer holds anything.

    Reads drop expired entries the way `routing/pins.py`'s `get` does, so a table cannot be filled by keys
    that were only ever polled. `armed` is the question a caller asks when it wants to know whether it is
    holding something without consuming the answer.
    """
    clock = claims.DeadlineClock(4_096)
    clock.arm(("s", "m"), 10.0, now=100.0)
    assert clock.remaining_s(("s", "m"), now=109.999) > 0.0
    assert clock.remaining_s(("s", "m"), now=110.0) == 0.0
    assert clock.armed(("s", "m")) is False


def test_a_renewal_replaces_the_hold_rather_than_stacking_it():
    """The default is a *new* hold of the same length, not an extension.

    #478 was opened because #400's renewal pushed the idle-release deadline forward with every served turn
    and the resident never gave the machine up. A record that means to extend says so at its own call site;
    re-arming the same length must not accumulate.
    """
    clock = claims.DeadlineClock(4_096)
    clock.arm(("s", "m"), 10.0, now=100.0)
    clock.arm(("s", "m"), 10.0, now=105.0)
    assert clock.remaining_s(("s", "m"), now=105.0) == 10.0
    assert clock.remaining_s(("s", "m"), now=114.999) > 0.0
    assert clock.remaining_s(("s", "m"), now=115.0) == 0.0


def test_a_clock_keeps_its_ceiling_by_losing_the_soonest_deadlines_first():
    """Discardability (§5): bounded state, and the ones that leave are the ones that were ending anyway.

    The opposite ordering — dropping the *longest* claims to make room — would discard exactly the claims a
    caller is most likely to be waiting on, and a busy fleet with many keys would quietly shorten its
    windows under load. The pruning order is therefore part of the primitive, not an implementation detail.
    """
    clock = claims.DeadlineClock(2)
    for i in range(5):
        clock.arm(f"k{i}", 10.0 + i, now=0.0)
    assert [clock.remaining_s(k, now=0.0) > 0 for k in ("k0", "k1", "k2", "k3", "k4")] == [
        False, False, False, True, True
    ]
    assert clock.live(now=0.0) == 2


def test_expired_deadlines_leave_before_any_live_one():
    """Expired first, then soonest: the table spends its room on claims that still bind something.

    One pass that only ever trimmed the oldest-deadline entries would still be correct at steady state, and
    wrong on exactly the arrival that fills the clock with windows nobody has read yet.
    """
    clock = claims.DeadlineClock(2)
    clock.arm("live-a", 100.0, now=0.0)
    clock.arm("live-b", 100.0, now=0.0)
    clock.arm("expired", 0.0, now=0.0)  # a zero-length hold is no hold at all
    assert clock.armed("expired") is False
    assert clock.live(now=0.0) == 2
    # A third live entry now makes room by dropping the soonest live deadline, never the expired one's room.
    clock.arm("live-c", 100.0, now=0.0)
    assert clock.live(now=0.0) == 2


def test_a_whole_machine_is_dropped_by_the_record_that_knows_its_key():
    """The clock is keyed on its owner's identity, so invalidation is a predicate it cannot own.

    `(key_id, model)` for the pin's flip window, `(server_id, model)` for one keyed on a machine. This
    module has no idea what either tuple means — which is the point: `routing/pins.py` and
    `routing/warmth.py` both drop their memories when a machine goes offline (#132), and a clock left
    holding would outlive the fact.
    """
    clock = claims.DeadlineClock(4_096)
    clock.arm((1, "a"), 30.0, now=0.0)
    clock.arm((1, "b"), 30.0, now=0.0)
    clock.arm((2, "a"), 30.0, now=0.0)
    assert clock.forget_server(lambda key: key[0] == 1) == 2
    assert clock.live(now=0.0) == 1
    assert clock.armed((1, "a")) is False
    assert clock.armed((2, "a")) is True
    assert clock.forget_server(lambda key: key[0] == 99) == 0


def test_the_flip_window_and_the_load_failure_memory_are_the_same_clock():
    """The two in-process windows moved here without changing what they promise.

    #352's flip window refuses a second pin move for `pin_flip_cooldown_s`; #312's load-failure memory
    refuses to try a doomed load for `warm_cooldown_s`. Both are bounded, both are read as remaining
    seconds, and both are ended by an observation rather than only by their window. This is the half of
    #476 that is a refactor and nothing else.
    """
    displacement.reset()
    warmth.reset()
    now = 1_000.0

    window = displacement.note(displacement.VERDICT_DISPLACED, 11, "m", now=now)
    assert window > 0.0
    assert displacement.cooldown_remaining_s(11, "m", now=now) == window
    assert displacement.cooldown_remaining_s(11, "other", now=now) == 0.0
    assert displacement.cooldown_remaining_s(None, "m", now=now) == 0.0  # #208: no pin, no flip to hold
    assert displacement.note("cooldown", 11, "m", now=now) == 0.0  # a refusal must not lengthen the hold
    assert displacement.cooldown_remaining_s(11, "m", now=now) == window
    assert displacement.pin_writes_held() == 0
    displacement.note_pin_write_held()
    assert displacement.pin_writes_held() == 1  # #643's instrument counts beside the clock
    displacement.reset()

    warmth.record_load_failure(3, "m", cause="probe", latency_ms=1_000, probe=1)
    assert warmth.load_failed(3, "m") is True
    assert warmth.load_failure_retry_after(3, "m") >= 1
    # An observation that the engine's state has moved **ends** the window: this is the distinction the
    # clock keeps, and the one thing a dict with a subtraction could not express.
    warmth.forget_load_failure(3, "m")
    assert warmth.load_failed(3, "m") is False
    assert warmth.load_failure_retry_after(3, "m") == 1  # callers only ask when refused (#312)
    warmth.reset()


# ── what the claim costs: one arithmetic for one rebuild ────────────────────────────────────────


def test_the_settings_bound_price_and_the_rate_bound_price_are_one_arithmetic():
    """Two doors, one number.

    `chain_shadow` is handed the rate by its caller so its unit test can price a chain at a figure it
    chose (#355); everything else reads `conv_prefill_ms_per_kchar` from settings. Both forms go through
    the same multiplication, which is what lets four shadows and two acting paths quote one fleet rate
    *by rule* rather than by coincidence of having been written from the same line.
    """
    settings = Settings(conv_prefill_ms_per_kchar=250.0)
    assert claims.prefix_cost_ms(5_000, settings) == 1_250.0
    assert claims.prefix_cost(5_000, 250.0) == 1_250.0
    assert claims.prefix_cost_ms(5_000, settings, turns=2.5) == claims.prefix_cost(5_000, 250.0, turns=2.5)


def test_the_residency_credit_is_the_shared_price_with_its_turns_folded_in_early():
    """`_saved_ms` is the figure the enforce ratio weighs a wait against, and it must not shift.

    Folding `conv_residency_credit_turns` before the caller's truncation rather than after keeps the stored
    integer identical to the arithmetic that shipped before #476 — a price that changed by a rounding step
    in a refactor would move every enforce verdict in the fleet silently.
    """
    settings = Settings(conv_prefill_ms_per_kchar=250.0)

    class _R:  # the smallest resident shape `_saved_ms` reads
        chain_chars = 4_321

    assert residency._saved_ms(_R(), settings) == int(  # type: ignore[arg-type]
        4_321 / 1000.0 * 250.0 * settings.conv_residency_credit_turns
    )
    assert residency._saved_ms(_R(), settings) == int(
        claims.prefix_cost_ms(4_321, settings, turns=settings.conv_residency_credit_turns)
    )


def test_nothing_else_in_the_package_writes_the_rebuild_price_itself():
    """The primitive is only shared if nothing quietly keeps its own copy.

    Before #476, eight expressions in four modules — `residency` (five), `displacement`, `chain_shadow` and
    `proxy/router.py` — each divided a chain by 1000 and multiplied by the prefill rate. #438 measured that
    rate 4.7× too cheap for one box; when it becomes a per-engine rate (#610's currency), the fix is one
    function, and that is only true while nothing else does the arithmetic.
    """
    patterns = [
        re.compile(r"/\s*1000(?:\.0)?\s*\*\s*[A-Za-z0-9_.]*prefill_ms_per_kchar"),
        re.compile(r"prefill_ms_per_kchar\s*\*\s*[A-Za-z0-9_.]+\s*/\s*1000"),
    ]
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        if path == SRC / "routing" / "claims.py":
            continue
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if any(p.search(line) for p in patterns):
                offenders.append(f"{path.relative_to(SRC)}:{lineno}: {line.strip()}")
    assert offenders == [], "the prefix price is computed outside routing/claims.py:\n" + "\n".join(offenders)
