"""#864: the flip report's headline is the two-way split of `no_alt`, not the rate.

`GET /admin/api/v1/analytics/flips` and `/analytics/cooldowns` both reported one number as the thing an
operator chooses `pin_flip_cooldown_s` from: `suppressed_rate` — cooldown over displaced-plus-cooldown.
On a fleet where each model lives on exactly one authorized machine the denominator is empty by
construction, so that number is `None` forever, and `None` sat closest to the documented near-0 reading
("the limit is never used") when the truth is the opposite: the limit was never *asked*. #673's
`flip_outranking` makes a population that exists on exactly those fleets — `no_alt` — readable, so the
ruling made the split the headline and left the rate for the fleets that can produce it.

What this suite pins, in the order a reader could be misled:

* the split lands and adds up: `no_alt` is partitioned by #673's count into outranked-with-nowhere-to-
  move, merely-late, and count-never-taken, and a `NULL` count joins neither answer (#66 — folding it
  into "late" understates the callers the rule exists for);
* the rate survives, with its denominator printed and a measured floor below which it is flagged rather
  than quoted — so `None` stops being the only signal that a fleet cannot produce this population;
* the two readings never collapse: nowhere may the settings text, the cooldown report's own note, or
  either route's documentation send an operator to `suppressed_rate` alone, or let a `None` be read as
  "the limit is never used";
* the fix is a reading of `no_alt`, not a new verdict name — the #352 vocabulary is ruled stable, and a
  split invented there would orphan every `no_alt` row already written;
* the report's vocabulary is the same words `scripts/queue_guard`'s census uses, so the admin UI and the
  guard do not name one finding two ways;
* on the page, the starved card sits ahead of the window-utilisation card, because that ordering is the
  headline.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import SQLModel

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.models import ConnectMode, RequestLog, Server, User, utcnow
from buncha_ai.monitor.analytics import SUPPRESSED_RATE_MIN_POPULATION, flip_report
from buncha_ai.monitor.cooldowns import KNOBS, cooldown_report
from buncha_ai.routing.displacement import VERDICTS
from test_queue_guard_pin_flip import _row

DEAD_ENGINE = "http://127.0.0.1:59999"
REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "packages" / "router" / "src" / "buncha_ai" / "templates" / "analytics.html"

# #673's stable verdict vocabulary. If this changes, the "split" was built in the wrong place and every
# `no_alt` row already written carries the conflated meaning for as long as it stays in a window.
FIVE_VERDICTS = ("displaced", "cooldown", "load", "no_alt", "chain")


async def _seed(model: str, *, outrankings: list[int | None], moved: int, held: int) -> int:
    """One owner's window with a chosen `no_alt` split and a chosen `displaced`/`cooldown` population.

    A fresh model name per call is what makes each test's figures its own: every other suite writes into
    this same ledger, and a report scoped to a model only this helper inserted can be asserted exactly.
    Returns the owner's id, which is the scope the reports are read at.
    """
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    tag = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        owner = User(username=f"flip-headline-{tag}", password_hash="not-a-real-hash",
                     is_admin=False, is_active=True)
        s.add(owner)
        await s.commit()
        await s.refresh(owner)
        box = Server(owner_id=owner.id, name=f"flip-box-{tag}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE)
        s.add(box)
        await s.commit()
        await s.refresh(box)

        def row(verdict: str, outranking: int | None) -> RequestLog:
            return RequestLog(user_id=owner.id, server_id=box.id, model_requested=model,
                              status=200, flip_verdict=verdict, flip_pinned_server_id=box.id,
                              flip_outranking=outranking)

        s.add_all([row("no_alt", o) for o in outrankings])
        s.add_all([row("displaced", 1) for _ in range(moved)])
        s.add_all([row("cooldown", 2) for _ in range(held)])
        await s.commit()
        return owner.id


def _flips(user_id: int) -> dict:
    async def _go() -> dict:
        async with get_session_factory()() as s:
            return await flip_report(s, since=utcnow() - timedelta(hours=24), user_id=user_id)

    return asyncio.run(_go())


def _cooldowns(user_id: int) -> dict:
    async def _go() -> dict:
        async with get_session_factory()() as s:
            return await cooldown_report(s, since=utcnow() - timedelta(hours=24), user_id=user_id)

    return asyncio.run(_go())


# --------------------------------------------------------------------- the split, measured
def test_no_alt_is_partitioned_by_the_count_it_was_written_for():
    """The whole point of #673's count, as a fleet figure rather than a row listing.

    Two callers with nowhere to move and nobody ahead of them are merely late. One had five waiters
    outranking it on the pinned machine with nowhere else the model could run: that is the case the flip
    rule exists for, and the two used to be one number. The third `no_alt` row carries no count at all —
    written before #673 — and belongs to neither answer.
    """
    model = f"flip-split-{uuid.uuid4().hex[:8]}"
    owner = asyncio.run(_seed(model, outrankings=[0, 0, 5, None], moved=2, held=1))

    body = _flips(owner)
    assert body["verdicts"]["no_alt"] == 4
    assert body["no_alt"] == 4
    assert body["no_alt_late"] == 2, "two rows with a count of 0 — nobody outranked them"
    assert body["no_alt_starved_nowhere_to_move"] == 1, (
        "the row with five waiters ahead and no peer is the finding, not a rounding case")
    assert body["no_alt_uncounted"] == 1, (
        "a `NULL` count means the count was never taken; naming it is what keeps it out of both answers")
    assert body["no_alt_late"] + body["no_alt_starved_nowhere_to_move"] + body["no_alt_uncounted"] \
        == body["no_alt"], "the three slices must partition `no_alt`, not sample it"
    assert body["no_alt_starved_share"] == 0.333, (
        "the share is over the rows the count answers for (2 late + 1 starved), so the uncounted row "
        "cannot pull it toward 'this fleet has no starved callers'")


def test_a_count_of_zero_is_never_read_as_a_count_that_was_never_taken():
    """#66's shape on the headline figure: `NULL` is not 0 and 0 is not nothing.

    A window of only pre-#673 rows has a split with no signal in it, and a report that counted those rows
    as "merely late" would say the fleet produces no starved callers — which is the misreading #864 was
    filed against, rebuilt inside the fix.
    """
    model = f"flip-uncounted-{uuid.uuid4().hex[:8]}"
    owner = asyncio.run(_seed(model, outrankings=[None, None], moved=0, held=0))

    body = _flips(owner)
    assert body["no_alt"] == 2 and body["no_alt_uncounted"] == 2
    assert body["no_alt_late"] == 0 and body["no_alt_starved_nowhere_to_move"] == 0
    assert body["no_alt_starved_share"] is None, (
        "nothing counted means no share, not a 0 % that reads as a fleet with no starved callers")


@pytest.mark.parametrize(
    ("moved", "held", "want_rate", "want_quotable"),
    [
        (0, 0, None, False),   # the permanent state on a one-machine-per-model fleet
        (2, 1, 0.333, False),  # a real rate, too thin to carry either reading
        (SUPPRESSED_RATE_MIN_POPULATION, 0, 0.0, True),
    ],
)
def test_the_rate_is_quoted_only_where_its_denominator_can_carry_the_reading(
    moved: int, held: int, want_rate: float | None, want_quotable: bool,
):
    """The rate stays, and says when it is not worth reading.

    `suppressed_rate: None` used to be the only signal that a fleet cannot produce `displaced` and
    `cooldown` at all, and it sat next to two documented readings that both mean something else. Now the
    denominator is printed beside it and a measured floor flags a population too small for the two
    readings to be distinguishable — with n rows in the denominator one verdict is worth 1/n, so below 20
    a single row moves the number by five points or more.
    """
    model = f"flip-rate-{uuid.uuid4().hex[:8]}"
    owner = asyncio.run(_seed(model, outrankings=[0], moved=moved, held=held))

    body = _flips(owner)
    assert body["suppressed_rate"] == want_rate
    assert body["suppressed_rate_population"] == moved + held
    assert body["suppressed_rate_quotable"] is want_quotable


# --------------------------------------------------------------------- the two readings, kept apart
def test_the_cooldown_report_prints_the_same_split_as_the_flip_report():
    """#718's report is the one the settings text points at, so it has to carry the headline too.

    The two reports are read by different people — the flip card by whoever is looking at a window, the
    cooldown report by whoever is choosing a value — and #864's ruling is that neither may send them to a
    number their fleet cannot produce. Same names, same figures, same floor.
    """
    model = f"flip-cooldown-{uuid.uuid4().hex[:8]}"
    owner = asyncio.run(_seed(model, outrankings=[0, 3, None], moved=1, held=1))

    section = _cooldowns(owner)["pin_flip"]
    flips = _flips(owner)
    assert section["no_alt"] == flips["no_alt"] == 3
    assert section["no_alt_late"] == flips["no_alt_late"] == 1
    assert section["no_alt_starved_nowhere_to_move"] == flips["no_alt_starved_nowhere_to_move"] == 1
    assert section["no_alt_uncounted"] == flips["no_alt_uncounted"] == 1
    assert section["no_alt_starved_share"] == 0.5
    assert section["suppressed_rate_population"] == 2
    assert section["suppressed_rate_quotable"] is False


def test_the_guard_and_the_reports_name_the_split_with_the_same_words():
    """One finding, one vocabulary: `scripts/queue_guard` and the admin reports are read side by side.

    The census (#865's guard half) got this split first. A second naming of the same two cases —
    `no_alt_starved` here, `starved_with_waiters` there — is how a fleet figure becomes an argument.
    """
    from scripts.queue_guard import check_pin_flip

    rows = [
        _row(id=1, flip_verdict="no_alt", flip_outranking=0),
        _row(id=2, flip_verdict="no_alt", flip_outranking=4),
        _row(id=3, flip_verdict="no_alt", flip_outranking=None),
    ]
    metrics = check_pin_flip(rows, {"pin_flip_shadow_enabled": True}).metrics
    for key in ("no_alt_late", "no_alt_starved_nowhere_to_move"):
        assert key in metrics, f"the guard does not use the report's name for {key}"
        assert key in _flips(asyncio.run(_seed(
            f"flip-vocab-{uuid.uuid4().hex[:8]}", outrankings=[0, 4, None], moved=0, held=0)))


def test_the_guard_and_the_reports_divide_the_share_by_the_same_thing():
    """The alignment that makes the shared vocabulary worth having: same numerator, same denominator.

    A window with one late row, one starved row and one pre-#673 row must give the same share from the
    guard's census and from `/analytics/flips`. If either side re-includes the uncounted row, the share
    drops to 0.333 — the two readings disagree, and a fleet figure becomes an argument about the
    denominator instead of a fact about the queue.
    """
    from scripts.queue_guard import check_pin_flip

    rows = [
        _row(id=1, flip_verdict="no_alt", flip_outranking=0),
        _row(id=2, flip_verdict="no_alt", flip_outranking=4),
        _row(id=3, flip_verdict="no_alt", flip_outranking=None),
    ]
    model = f"flip-share-{uuid.uuid4().hex[:8]}"
    owner = asyncio.run(_seed(model, outrankings=[0, 4, None], moved=0, held=0))

    guard_share = check_pin_flip(rows, {"pin_flip_shadow_enabled": True}).metrics[
        "no_alt_starved_share"]
    report_share = _flips(owner)["no_alt_starved_share"]
    assert guard_share == report_share == 0.5, (
        f"guard {guard_share} vs report {report_share}: one of them counts the uncounted row")


def test_the_split_is_a_reading_of_no_alt_and_not_a_new_verdict():
    """#673's ruled constraint: the verdict vocabulary is stable, so no fix may be a new verdict name.

    A `no_alt_starved` verdict would have been the tempting implementation, and would have left every
    `no_alt` row already written — 396 in the hour #673 measured — meaning the old conflated thing. The
    split here is derived from the count on the rows the router already writes.
    """
    assert VERDICTS == FIVE_VERDICTS, (
        "the flip verdict vocabulary moved; #864's fix is a reading of `no_alt`, not a new verdict")


# --------------------------------------------------------------------------- the copy that points
def _setting_help() -> str:
    from buncha_ai import settings_catalog

    return settings_catalog.SETTING_MEANINGS["pin_flip_cooldown_s"]


def test_the_settings_help_sends_the_operator_to_the_split_and_says_what_none_means():
    """The line that made this a defect: help text routing a choice to an unreachable number.

    It used to end *"meant to be re-chosen from the verdicts this shadow collects, which
    `GET /admin/api/v1/analytics/cooldowns` prints as `suppressed_rate`"*. The operator following it onto
    a single-model fleet lands on `None`, and `None` is not the near-0 reading they were told to act on.
    """
    help_text = _setting_help()
    assert "no_alt_starved_nowhere_to_move" in help_text
    assert "no_alt_late" in help_text
    assert "asked" in help_text, (
        "a `None` rate must be named as the window never being asked, not read as never used")
    assert "suppressed_rate_quotable" in help_text, "thin is a different state from none, and both are said"


def test_the_cooldown_report_note_points_at_the_split_it_prints():
    """Same rule on the other surface: the report's own `evidence`/`note` for this knob."""
    knob = {k["id"]: k for k in KNOBS}["pin_flip_cooldown_s"]
    note = knob["evidence"] + knob["note"]
    assert "no_alt_starved_nowhere_to_move" in note
    assert "asked" in note
    assert "quotable" in note


def test_neither_route_docstring_offers_only_the_rate_as_the_thing_to_choose_from():
    """The OpenAPI prose is what an agent reads before it calls, so it has to carry the same warning."""
    from buncha_ai.admin import analytics as routes

    for fn in (routes.get_flips, routes.get_cooldowns):
        doc = fn.__doc__ or ""
        assert "no_alt_starved_nowhere_to_move" in doc, fn.__name__
        assert "asked" in doc, f"{fn.__name__} leaves a `None` rate to be read as never used"
        assert "suppressed_rate_population" in doc or "suppressed_rate_quotable" in doc, fn.__name__


def test_the_page_puts_the_starved_card_before_the_window_utilisation_card():
    """The headline is an ordering claim: the figure with signal leads the one a fleet cannot produce."""
    html = TEMPLATE.read_text(encoding="utf-8")
    starved = html.find("Starved, nowhere to move")
    late = html.find("Merely late")
    used = html.find("Flip window used")
    assert 0 <= starved < used, "the rate card still leads the figure the ruling made the headline"
    assert 0 <= late < used
    card = html[max(0, html.rfind('<div class="stat"', 0, used)):used]
    assert "asked" in card, "the dash on this card must say the window was never asked"
