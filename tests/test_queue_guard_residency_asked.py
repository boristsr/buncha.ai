"""The SPEC-H4 live guard check (#541): what each shape in the ledger has to read as.

SPEC-H4 — *the machine that serves is the machine the residency question is asked of* — is ruled and
built (#531, recorded by #532, residual closed by #572), and until #541's check it had a simulated
witness and no live one, which is how the original bug was found: by reading a ledger by hand.

A live check is only as good as the reading it encodes, so these tests are the reading. Every one of
them is a row shape the real ledger produces or has produced, and the one that matters most is not the
gap case — it is the row that **was** asked and owed nothing. `docs/routing-spec.md` named SPEC-H4's
live signal as "NULL `residency_wait_ms` on a row whose server is residency-enabled", and on `router.example`'s
2026-12-05 window that counted 1,992 rows where 1 of them was a rule broken: a gate that consulted
residency and declined also writes no wait. A check that collapsed the two would cry wolf 1,889 times
per genuine finding, and a check that cried wolf is not a check.

`scripts.queue_guard` is imported as a module, never run as a path: `python scripts/queue_guard.py`
shadows the stdlib `locale` with `scripts/locale` and dies (#527).
"""
import ast
import pathlib
from datetime import UTC, datetime

from scripts import queue_guard
from scripts.queue_guard import MATCH, NODATA, Row, check_residency_asked

RES_BOX = 1
OFF_BOX = 2
OTHER_BOX = 3

META = {
    RES_BOX: {"name": "res-box", "single_model_mode": False, "residency_enabled": True},
    OFF_BOX: {"name": "off-box", "single_model_mode": False, "residency_enabled": False},
    OTHER_BOX: {"name": "other-res-box", "single_model_mode": False, "residency_enabled": True},
}

_TS = datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)


def _row(**over) -> Row:
    """One served attempt on the residency box, conversation-bearing, nothing recorded about residency."""
    fields = {
        "id": 1,
        "ts": _TS,
        "server_id": RES_BOX,
        "server_name": "res-box",
        "model_resolved": "model-a",
        "status": 200,
        "error_class": None,
        "queue_wait_ms": 0,
        "residency_wait_ms": None,
        "residency_saved_ms": None,
        "warm_gate_ms": None,
        "latency_ms": 900,
        "backlog_verdict": None,
        "backlog_alt_startable": None,
        "admission_note": None,
        "pin_state": None,
        "conversation_id": "conv-1",
    }
    fields.update(over)
    return Row(**fields)


def test_a_served_row_on_a_residency_box_the_gate_never_answered_is_a_gap():
    """The rule's own contradiction, and the only shape this check calls a gap.

    The window carries an ordinary asked row beside it: with *no* residency answer anywhere the check
    reports `nodata` instead, because a build older than #532 is not distinguishable from a fleet that
    asked nothing. That ordering is the point of the next test.
    """
    rows = [
        _row(id=1, residency_declined_by="window-elapsed", residency_asked_server_id=RES_BOX),
        _row(id=2),
    ]
    check = check_residency_asked(rows, META)
    assert check.verdict == "gap", check.summary
    assert check.metrics["never_asked"] == 1
    assert check.metrics["never_asked_by_machine"] == {RES_BOX: 1}, (
        "the gap does not name which machine was served without being asked, so the finding cannot be "
        "followed up on the box that produced it"
    )


def test_a_row_the_gate_asked_and_declined_is_not_a_never_asked_row():
    """#541's 1,889x: the signal the spec named counts these as breaches, and they are compliance.

    `_residency_hold_for` writes an answer wherever the gate spoke, including the answers that owed no
    wait — a continuation of the resident, a chain below the floor, the grace already spent. A row that
    was asked and owed nothing is the mechanism working, and the check has to tell it apart from one the
    gate was never asked about at all.
    """
    rows = [
        _row(id=1, residency_declined_by="window-elapsed", residency_asked_server_id=RES_BOX),
        _row(id=2, residency_wait_ms=0, residency_declined_by="resident-below-floor",
             residency_asked_server_id=RES_BOX, residency_saved_ms=None),
        _row(id=3, residency_declined_by=None, residency_asked_server_id=RES_BOX,
             residency_pair_waiters=0),
    ]
    check = check_residency_asked(rows, META)
    assert check.verdict == MATCH, check.summary
    assert (check.metrics["never_asked"], check.metrics["asked_no_hold"]) == (0, 3), (
        "asked-and-declined rows fell into the never-asked bucket"
    )


def test_a_hold_paid_on_the_box_that_served_is_counted_as_asked():
    rows = [_row(residency_wait_ms=18_400, residency_asked_server_id=RES_BOX,
                 residency_wait_bound="turn", residency_pair_waiters=2, residency_saved_ms=6_000)]
    check = check_residency_asked(rows, META)
    assert check.verdict == MATCH, check.summary
    assert (check.metrics["asked_and_held"], check.metrics["hold_wait_ms_here"]) == (1, 18_400)


def test_a_row_with_no_conversation_identity_is_not_a_breach():
    """The gate's first guard is `conv is None`: with nothing warm to defend there is no question to ask.

    A router's own pre-warm turn (#334) and any keyless request without a conversation id land here by
    design, so they are counted in their own bucket and never in the gap.
    """
    rows = [
        _row(id=1, residency_declined_by="grace-elapsed", residency_asked_server_id=RES_BOX),
        _row(id=2, conversation_id=None),
    ]
    check = check_residency_asked(rows, META)
    assert check.metrics["never_asked"] == 0, check.summary
    assert check.metrics["no_conversation_identity"] == 1
    assert check.verdict == MATCH, check.summary


def test_a_router_that_writes_none_of_the_residency_columns_reports_nodata():
    """"Never asked" and "this reader cannot see the ask" are the same word on a pre-#532 build.

    The three columns are the whole evidence base, so a window where no row anywhere carries one is an
    unread fleet rather than an unasked one. Reporting it as a gap would make the guard cry about every
    deployment older than the columns it measures.
    """
    check = check_residency_asked([_row(), _row(id=2)], META)
    assert check.verdict == NODATA, check.summary
    assert check.metrics["residency_columns_written_in_window"] is False


def test_a_box_with_residency_switched_off_is_not_in_the_population():
    """A first hop onto a box with residency off is never asked, by rule (`_residency_hold_for`).

    Its rows carry no ids and no wait, and counting them would make every fleet with one residency box
    and several ordinary ones look like it breaches the rule constantly.
    """
    rows = [
        _row(id=1, residency_declined_by="pair-contended", residency_asked_server_id=RES_BOX),
        _row(id=2, server_id=OFF_BOX, server_name="off-box"),
    ]
    check = check_residency_asked(rows, META)
    assert check.metrics["served_on_residency_machines"] == 1
    assert check.metrics["never_asked"] == 0, check.summary
    assert check.metrics["residency_enabled_machines"] == 2


def test_the_second_ask_is_counted_and_a_move_without_one_is_named_not_verdicted():
    """#531's signature, and the ruled reason it is not by itself a breach.

    A row served on the residency box whose first ask was about another box, with no answer from the box
    that served, is the shape #531 was filed for. It is reported beside the re-ask count rather than as
    a gap because there is a ruled way to produce it: #439's hold ceiling is per request, not per ask, so
    a caller whose first ask consumed it is admitted without a second one, and the one hop with no re-ask
    left logs `fleet_award_residency_unasked` — a log line, which this ledger read cannot see.
    """
    rows = [
        _row(id=1, residency_wait_ms=12_000, residency_asked_server_id=OTHER_BOX,
             residency_reask_server_id=RES_BOX),
        _row(id=2, residency_wait_ms=30_000, residency_asked_server_id=OTHER_BOX,
             residency_reask_server_id=None),
    ]
    check = check_residency_asked(rows, META)
    assert (check.metrics["reask_rows"], check.metrics["moved_without_second_ask"]) == (1, 1)
    assert check.metrics["never_asked"] == 0
    assert any("fleet_award_residency_unasked" in h for h in check.hints), check.hints
    assert any("#439" in h for h in check.hints), (
        "the count is reported without its ruled explanation, which is how it becomes a false alarm"
    )


def test_a_window_with_no_residency_machine_says_so_rather_than_passing():
    """No machine switched on is not a fleet that met the rule, and the guard may not imply that it did."""
    meta = {OFF_BOX: {"name": "off-box", "single_model_mode": False, "residency_enabled": False}}
    check = check_residency_asked([_row(id=1, server_id=OFF_BOX, server_name="off-box",
                                        residency_declined_by=None,
                                        residency_asked_server_id=None)], meta)
    assert check.verdict == NODATA, check.summary
    assert check.metrics["residency_enabled_machines"] == 0


def test_no_row_field_is_declared_twice():
    """#532's review finding, turned into a check rather than a review habit.

    `Row` carried `residency_reask_wait_ms` twice, each declaration with its own comment, and only one
    of the two comments described the column as it now reads. Nothing broke: the later annotation wins,
    the type was identical, and every read was right — which is exactly why no test noticed. A column
    whose second comment tells the opposite story is the kind of thing the next reader trusts.

    So this reads the source, not `Row.__annotations__`: a repeated annotation has already collapsed by
    the time the class exists, and a guard that looks at the class cannot see the mistake it exists to
    prevent.
    """
    tree = ast.parse(pathlib.Path(queue_guard.__file__).read_text())
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        names = [stmt.target.id for stmt in node.body
                 if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)]
        repeated = sorted({n for n in names if names.count(n) > 1})
        assert not repeated, f"{node.name} declares {repeated} more than once"
