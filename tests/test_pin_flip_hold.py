"""#643 — the pin write honours `pin_flip_cooldown_s`.

The setting's copy has always said a pair is "left where they are" inside the window. Until this ticket
the only thing that honoured the clock was #352's shadow: `displacement.decide` refused to say
`displaced` twice, while `proxy/router.py`'s two completion handlers wrote
`pin_table.set(key, model, served_server, pin_ttl_s)` on every served response. So the pair's pin
followed the traffic anyway, and the knob bounded the *report* rather than the churn #352's rule names
("within some reasonable limit so the flip flopping doesn't occur every few seconds"). The maintainer
ruled the write follows the clock (#643 Option A) and accepted its cost: during the window the pin can
name a machine the client is not being served on.

This file pins the write's four behaviours and the counter the ruling's instrument half asked for. The
same behaviour on a live router, with the pin moved by a real displacement rather than by hand, is
`tests/test_pin_displacement.py::test_the_cooled_pair_is_not_re_pinned_to_the_machine_that_answered`.
"""
from __future__ import annotations

import contextlib

from buncha_ai.config import get_settings
from buncha_ai.routing import displacement
from buncha_ai.routing.pins import PinTable


@contextlib.contextmanager
def _window(seconds: float):
    """A pinned cooldown length, with the clock empty before and after.

    The clock is module state, so leaving a window armed would let the next test in the suite see it —
    the same isolation `tests/test_pin_displacement.py` gives its own clock.
    """
    displacement.reset()
    settings = get_settings()
    previous = settings.pin_flip_cooldown_s
    settings.pin_flip_cooldown_s = seconds
    try:
        yield
    finally:
        settings.pin_flip_cooldown_s = previous
        displacement.reset()


def _pinned(ttl_s: int = 600) -> tuple[PinTable, int]:
    """A table with one live pin on server 5, and the key id that holds it."""
    pins = PinTable()
    pins.set(7, "model-a", 5, ttl_s)
    return pins, 7


def test_a_response_from_another_machine_does_not_move_a_cooling_pair() -> None:
    """The whole ruling in one line: the pair stays where it was, and nothing is queued for the table."""
    pins, key_id = _pinned()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a")
        assert pins.set(key_id, "model-a", 6, 600) is False, (
            "#643: the completion path moved a pin its own window said to leave alone")
        assert pins.get(key_id, "model-a") == 5
        # The held write queues no row. A queued pin is a preference the background writer will land
        # (#396), so writing one here would move the pin a few seconds later and make the hold a delay
        # rather than a refusal. (`_pinned`'s own write is already queued, so the assertion is that the
        # queue did not grow.)
        assert pins.preview().pending == 1, "a held pin write still queued its row"
        assert displacement.pin_writes_held() == 1


def test_the_refusals_are_counted_because_a_held_write_produces_no_row_at_all() -> None:
    """The instrument #643 asked for: the ledger cannot see a request that was served normally.

    The count is what makes the setting tunable. `cooldowns` analytics reports the shadow's verdicts,
    which say what the router *would* have done; this says what the pin table *did*, and without it an
    operator raising `pin_flip_cooldown_s` has no way to tell a limit that bites from a limit that does
    nothing.
    """
    pins, key_id = _pinned()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a")
        assert [pins.set(key_id, "model-a", 6, 600) for _ in range(4)] == [False] * 4
        assert displacement.pin_writes_held() == 4
        # A pair the window has nothing to do with is not charged to it: this second key has no pin and
        # no verdict, so its write is a normal pin, not a refusal that happened to be counted.
        assert pins.set(8, "model-a", 6, 600) is True
        assert displacement.pin_writes_held() == 4


def test_a_response_from_the_pinned_machine_is_still_a_refresh() -> None:
    """The pin working is not a flip, and refusing it would let a healthy affinity expire mid-batch.

    Without this case the hold would starve exactly the traffic pins exist for: a client whose every
    request is served by its pinned server would get no TTL refresh, and a same-model batch would lose
    its affinity at `pin_ttl_s` with nothing about it changing.
    """
    pins, key_id = _pinned()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a")
        assert pins.set(key_id, "model-a", 5, 600) is True
        assert pins.get(key_id, "model-a") == 5
        assert displacement.pin_writes_held() == 0, "a refresh is not a held move"


def test_a_pair_with_no_live_pin_is_pinned_where_the_client_actually_was() -> None:
    """There is nothing to keep, so recording the answer restores affinity rather than moving it.

    This is also what bounds the stale pin the ruling accepted: the hold never extends a pin's deadline,
    so a pair parked on a machine it is no longer using ages out at `pin_ttl_s` and re-pins to wherever
    its traffic really lands. Only a `displaced` verdict re-arms the window (#352 item 3), so this write
    cannot restart the hold either.
    """
    pins = PinTable()
    with _window(90.0):
        key_id = 9
        displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a")
        assert pins.set(key_id, "model-a", 6, 600) is True
        assert pins.get(key_id, "model-a") == 6
        assert displacement.pin_writes_held() == 0


def test_an_expired_pin_is_not_something_the_window_can_hold() -> None:
    """A dead deadline is not a preference; the write that replaces it is not a flip either."""
    pins = PinTable()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, 11, "model-a")
        assert pins.set(11, "model-a", 5, -1) is True   # written, already past its deadline
        assert pins.get(11, "model-a") is None
        assert pins.set(11, "model-a", 6, 600) is True
        assert pins.get(11, "model-a") == 6


def test_a_zero_window_holds_nothing_in_either_direction() -> None:
    """`pin_flip_cooldown_s = 0` means the limit is off, and the write path agrees with the shadow.

    The shadow arms nothing at zero (`note` returns 0), so a write path that still held would be
    enforcing a limit the operator turned off.
    """
    pins, key_id = _pinned()
    with _window(0.0):
        assert displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a") == 0.0
        assert pins.set(key_id, "model-a", 6, 600) is True
        assert pins.get(key_id, "model-a") == 6
        assert displacement.pin_writes_held() == 0


def test_a_keyless_caller_still_records_nothing() -> None:
    """#208's rule is untouched by the hold: `(None, model)` is not a pin, and refusing it changes naught."""
    pins = PinTable()
    with _window(90.0):
        assert pins.set(None, "model-a", 5, 600) is False
        assert pins.preview().live == 0
        assert displacement.pin_writes_held() == 0, (
            "a keyless caller has no window to hold it, so its absence is not a refusal")
