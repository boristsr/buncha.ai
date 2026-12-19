"""#643 — the pin write honours `pin_flip_cooldown_s`.

The setting's copy has always said a pair is "left where they are" inside the window. Until this ticket
the only thing that honoured the clock was #352's shadow: `displacement.decide` refused to say
`displaced` twice, while `proxy/router.py`'s two completion handlers wrote
`pin_table.set(conversation, model, served_server, pin_ttl_s)` on every served response. So the pair's pin
followed the traffic anyway, and the knob bounded the *report* rather than the churn #352's rule names
("within some reasonable limit so the flip flopping doesn't occur every few seconds"). The maintainer
ruled the write follows the clock (#643 Option A) and accepted its cost: during the window the pin can
name a machine the client is not being served on.

This file pins the write's four behaviours and the counter the ruling's instrument half asked for. The
same behaviour on a live router, with the pin moved by a real displacement rather than by hand, is
`tests/test_pin_displacement.py::test_the_cooled_pair_is_not_re_pinned_to_the_machine_that_answered`.

**#868 keys the pin on the conversation and leaves the clock on the credential**, so every call here
passes both: the conversation is what is pinned, `key_id=` is what the window is looked up by. The last
two tests hold that split, including the consequence worth stating out loud — inside a window, a flip
observed on one conversation holds its credential's *other* conversations from moving their pins.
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


def _pinned(ttl_s: int = 600) -> tuple[PinTable, str, int]:
    """A table with one live pin on server 5, and the conversation and credential behind it."""
    pins = PinTable()
    pins.set("conv-held", "model-a", 5, ttl_s, key_id=7)
    return pins, "conv-held", 7


def test_a_response_from_another_machine_does_not_move_a_cooling_pair() -> None:
    """The whole ruling in one line: the pair stays where it was, and nothing is queued for the table."""
    pins, conv_id, key_id = _pinned()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a")
        assert pins.set(conv_id, "model-a", 6, 600, key_id=key_id) is False, (
            "#643: the completion path moved a pin its own window said to leave alone")
        assert pins.get(conv_id, "model-a") == 5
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
    pins, conv_id, key_id = _pinned()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a")
        assert [pins.set(conv_id, "model-a", 6, 600, key_id=key_id) for _ in range(4)] == [False] * 4
        assert displacement.pin_writes_held() == 4
        # A pair the window has nothing to do with is not charged to it: this second conversation has no
        # pin and its credential has no verdict, so its write is a normal pin, not a refusal that
        # happened to be counted.
        assert pins.set("conv-other", "model-a", 6, 600, key_id=8) is True
        assert displacement.pin_writes_held() == 4


def test_a_response_from_the_pinned_machine_is_still_a_refresh() -> None:
    """The pin working is not a flip, and refusing it would let a healthy affinity expire mid-batch.

    Without this case the hold would starve exactly the traffic pins exist for: a client whose every
    request is served by its pinned server would get no TTL refresh, and a same-model batch would lose
    its affinity at `pin_ttl_s` with nothing about it changing.
    """
    pins, conv_id, key_id = _pinned()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a")
        assert pins.set(conv_id, "model-a", 5, 600, key_id=key_id) is True
        assert pins.get(conv_id, "model-a") == 5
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
        assert pins.set("conv-new", "model-a", 6, 600, key_id=key_id) is True
        assert pins.get("conv-new", "model-a") == 6
        assert displacement.pin_writes_held() == 0


def test_an_expired_pin_is_not_something_the_window_can_hold() -> None:
    """A dead deadline is not a preference; the write that replaces it is not a flip either."""
    pins = PinTable()
    with _window(90.0):
        displacement.note(displacement.VERDICT_DISPLACED, 11, "model-a")
        # written, already past its deadline
        assert pins.set("conv-expired", "model-a", 5, -1, key_id=11) is True
        assert pins.get("conv-expired", "model-a") is None
        assert pins.set("conv-expired", "model-a", 6, 600, key_id=11) is True
        assert pins.get("conv-expired", "model-a") == 6


def test_a_zero_window_holds_nothing_in_either_direction() -> None:
    """`pin_flip_cooldown_s = 0` means the limit is off, and the write path agrees with the shadow.

    The shadow arms nothing at zero (`note` returns 0), so a write path that still held would be
    enforcing a limit the operator turned off.
    """
    pins, conv_id, key_id = _pinned()
    with _window(0.0):
        assert displacement.note(displacement.VERDICT_DISPLACED, key_id, "model-a") == 0.0
        assert pins.set(conv_id, "model-a", 6, 600, key_id=key_id) is True
        assert pins.get(conv_id, "model-a") == 6
        assert displacement.pin_writes_held() == 0


# --------------------------------------------------------------------------- #868's split
def test_a_conversation_with_no_identity_records_nothing() -> None:
    """The pin's own key, not the credential's: no conversation means nothing to keep on a machine.

    This is the #208 rule re-stated on the new key. The old reason — one shared `(None, model)` row
    would pin every keyless client to whoever arrived last — is gone with the key, and its replacement is
    simpler: there is no conversation to keep. The ruling's *\"Q2, trust the inference\"* is the other
    half, and it says the same thing from the read side: `get(None, …)` finds nothing, with no fallback
    to anything the credential holds — which is what the ruling's "trust the inference" means for a turn
    the inference could not read at all.
    """
    pins = PinTable()
    with _window(90.0):
        assert pins.set(None, "model-a", 5, 600, key_id=7) is False
        assert pins.preview().live == 0
        assert displacement.pin_writes_held() == 0, (
            "a caller with no conversation has no pin to hold, so its absence is not a refusal")
        pins.set("conv-known", "model-a", 5, 600, key_id=7)
        assert pins.get(None, "model-a") is None, (
            "#868: a request the identity instrument could not resolve must not inherit a pin")


def test_one_conversation_s_flip_window_holds_its_credential_s_others_by_design() -> None:
    """The consequence of leaving the clock on the credential, pinned so it is a decision.

    #868 re-keysed the pin and the ruling leaves the displacement rules alone, so the window that
    #352's shadow arms stays `(key_id, model)`. What that buys is stability the ruling wanted; what it
    costs is that a flip seen on conversation A holds conversation B of the same credential on the same
    model from moving its pin for the length of the window. Recorded here rather than left to be
    rediscovered as a bug: re-keying the clock too would let a caller mint fresh windows by opening
    conversations, which is the mistake #208 closed for anonymous traffic.
    """
    pins = PinTable()
    with _window(90.0):
        pins.set("conv-a", "model-a", 5, 600, key_id=7)
        pins.set("conv-b", "model-a", 5, 600, key_id=7)
        displacement.note(displacement.VERDICT_DISPLACED, 7, "model-a")
        assert pins.set("conv-b", "model-a", 6, 600, key_id=7) is False
        assert pins.get("conv-b", "model-a") == 5
        # And the sharing stops at the credential: another key's conversation on the same model is
        # nowhere in this window.
        assert pins.set("conv-c", "model-a", 6, 600, key_id=8) is True
        assert pins.get("conv-c", "model-a") == 6
