"""#355: what a chained turn's **body** carries, how that is read, and what the router may do with it.

SPEC-C1 was ruled on 2026-11-25 (#355 comment 13434, option 2): a `previous_response_id` chain may
resume on another machine, but **only when the conversation can be reconstructed**, and that test has
to be made against the request in hand — never against a history the router kept. The second half of
the ruling is the harder half and the one this file is about: the router is not allowed to *know* a
conversation, so reconstructability has to be read off a body it has already parsed and is about to
throw away. What makes that reading cheap is that it also makes the ruling cheaper than the ticket
assumed — "carries the conversation" is a property of the request, not of any state.

The ruling's own caveat sets the shape of the answer. A client sending back a *message* history may
not send the engine's reasoning and tool-call items, so replaying that history to another machine
produces a correct-looking answer that has silently lost the chain's trace. A boolean would have
moved conversations that could not survive moving, so the instrument answers with one of four shapes
and keeps `messages` apart from `messages+items` on purpose.

Records only, like the three shadows beside it (#315, #344, #352, #381): the four `chain_*` columns
ride the row and the pinned route is untouched while the holder can serve the turn. #355 has since
built the **acting** half for the one case the ruling approved without a price — a holder that cannot
serve the turn at all — and that half is what the last test here switches off, because the shadow's
value is that it says what a switch would have moved.

Coverage, in the order the ledger needs it: the four body shapes and the two that are easy to confuse,
what may be priced and what must stay NULL, the ordering that ranks another machine's ability, the
NULL discipline on both the verdict and the schema, the two knobs, and four end-to-end turns through
the real router that show the shadow reads a chained turn, moves what the ruling says to move, and
leaves the rest where it was.
"""
from __future__ import annotations

import asyncio

import pytest

from llm_router import settings_catalog
from llm_router.config import get_settings
from llm_router.models import RequestLog
from llm_router.proxy.errors import ChainHolderUnavailable, OpenAIAPIError
from llm_router.proxy.router import ChainRehome, _chain_fields, _chain_rehome_forced
from llm_router.routing import chain_shadow
from llm_router.routing.startability import (
    START_HELD,
    START_LOADING,
    START_QUIET,
    START_REFUSED,
    START_RESIDENT,
    START_UNKNOWN,
)
from llm_router.settings_runtime import RUNTIME_SETTINGS
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet, wait_until

# Only the sim-fleet tests boot a router; the rest of the file is pure classification.
pytestmark = pytest.mark.slow


# --------------------------------------------------------------------------- the four shapes
def _message(text: str) -> dict:
    return {"role": "user", "content": text}


def test_a_string_input_carries_only_the_new_turn():
    """Today's normal agent shape, and the one the ruling says must keep waiting.

    The id is the whole handle on the conversation, so there is nothing to send to another machine
    and the turn belongs where the prefix is. `carried_chars` is None rather than 0: the prefix worth
    pricing lives on the holder and the router cannot see it (#66).
    """
    body = chain_shadow.inspect({"input": "hello"})
    assert body is not None
    assert body.carries == chain_shadow.BODY_TURN_ONLY
    assert body.carried_chars is None
    assert body.replayable is False


def test_a_single_message_item_is_still_only_the_new_turn():
    """A list is not a history. One message item is the turn being asked for now.

    The distinction matters because clients send the new turn in both shapes, and reading a list as
    history would price a replay of a conversation the body never carried.
    """
    body = chain_shadow.inspect({"input": [_message("hello")]})
    assert body is not None
    assert body.carries == chain_shadow.BODY_TURN_ONLY
    assert body.carried_chars is None


def test_resending_two_messages_is_a_replayable_history_and_lossy():
    """`messages`: there is something to send, and it is **not** everything the next turn needs.

    This is the ruling's caveat in the vocabulary, and the reason a boolean was not acceptable. The
    shape says a replay would run; `replayable` says there is anything to replay; neither one says
    the trace survived — only `messages+items` does.
    """
    body = chain_shadow.inspect({"input": [_message("a"), {"role": "assistant", "content": "b"},
                                           _message("c")]})
    assert body is not None
    assert body.carries == chain_shadow.BODY_MESSAGES
    assert body.replayable is True
    assert body.carried_chars and body.carried_chars > 0


def test_reasoning_and_tool_items_make_the_replay_carry_the_trace():
    """`messages+items`: the client sent the engine's own work back, so the replay is not lossy.

    A reasoning item cannot be asked for as a new turn, so any one of them in `input` is prior turns
    coming back. Tool calls are included for the same reason: the trace is what a moved chain needs
    to keep, and a `function_call` is part of it.
    """
    for item in ({"type": "reasoning", "summary": []},
                 {"type": "function_call", "name": "x", "arguments": "{}"},
                 {"type": "web_search_call"}):
        body = chain_shadow.inspect({"input": [item, _message("next")]})
        assert body is not None, item
        assert body.carries == chain_shadow.BODY_MESSAGES_WITH_ITEMS, item
        assert body.replayable is True


def test_pointing_at_content_is_not_carrying_it():
    """`referenced`: an `item_reference` — or a bare `{"id": …}` — puts the history on a pointer.

    Reported apart even when the body also carries messages, because a history count actively
    misleads in this shape: the size looks self-contained while the content is on the holder. So the
    price is NULL even though items were counted.
    """
    for items in ([{"type": "item_reference", "id": "rm_1"}, _message("next")],
                  [{"id": "rm_1"}, _message("next")]):
        body = chain_shadow.inspect({"input": items})
        assert body is not None, items
        assert body.carries == chain_shadow.BODY_REFERENCED, items
        assert body.replayable is False
        assert body.carried_chars is None


def test_a_body_that_is_not_a_turn_is_not_a_question():
    """`None` means "not looked at", never "carries nothing" (#66).

    An embeddings call, a malformed body, or a plain absent `input` ask nothing about chains, and a
    NULL column on the row is what keeps them apart from a turn that really was `turn-only`.
    """
    for payload in (None, {}, {"messages": []}, {"input": 5}, {"input": [1, 2]}):
        assert chain_shadow.inspect(payload) is None, payload


def test_the_history_size_is_canonical_not_literal():
    """The same history reordered or re-spaced is the same size, at the same rate the other
    shadows price with — so a replay cost read across two rows means one fleet number (#66).
    """
    first = {"input": [_message("a" * 50), _message("b" * 50)], "instructions": "be brief"}
    second = {"instructions": "be brief", "input": [_message("b" * 50), _message("a" * 50)]}
    left, right = chain_shadow.inspect(first), chain_shadow.inspect(second)
    assert left is not None and right is not None
    assert left.carried_chars == right.carried_chars
    # Instructions are part of what a replay must re-prefill, so the size is above the items alone.
    items_only = chain_shadow.inspect({"input": first["input"]})
    assert items_only is not None and left.carried_chars > items_only.carried_chars


def test_nothing_carried_has_no_price_and_a_free_rate_is_no_price():
    """NULL is not "free replay": it is the case whose prefix only the holder has (#66)."""
    assert chain_shadow.replay_cost_ms(None, 250) is None
    assert chain_shadow.replay_cost_ms(5_000, 0) is None
    # 5 000 canonical chars at 250 ms/kchar is 1 250 ms — the same arithmetic as `_prefix_cost_ms`.
    assert chain_shadow.replay_cost_ms(5_000, 250) == 1_250


# --------------------------------------------------------------------------- the alternate machine
def test_the_best_state_is_the_ablest_answer_not_the_last_one():
    """Aggregating another machine's ability has to rank, or a `resident` hides behind an `unknown`.

    `resident` leads because it is the only state that answers the ruling's question outright — a
    machine that could have begun this turn this instant. The rest say how far away the ability is,
    and the two "not now, and it ends at a deadline" states stay apart for the same reason
    `routing/startability` keeps them apart.
    """
    assert chain_shadow.best_state([START_UNKNOWN, START_RESIDENT]) == START_RESIDENT
    assert chain_shadow.best_state([START_LOADING, START_RESIDENT]) == START_RESIDENT
    assert chain_shadow.best_state([START_QUIET, START_HELD]) == START_QUIET
    assert chain_shadow.best_state([START_HELD, START_REFUSED, START_UNKNOWN]) == START_HELD
    # An unranked word is not dropped: it still describes a machine, and ranking it last is the
    # conservative reading rather than the one that makes it disappear.
    assert chain_shadow.best_state([START_RESIDENT, "mystery"]) == START_RESIDENT
    # No machine to ask about is not the same answer as a machine that cannot.
    assert chain_shadow.best_state([]) is None


def test_the_verdict_is_immutable_and_the_wait_half_is_absent():
    """Four fields, and deliberately not five.

    A chained turn resolves to exactly one candidate, so the row's own `queue_wait_ms` **is** the
    wait on the machine holding the prefix; a fifth column repeating it would let two numbers
    describe one wait and start a disagreement about which is true.
    """
    verdict = chain_shadow.ChainShadow(reconstructable="turn-only", replay_cost_ms=None,
                                       alt_startable=None, alt_count=None)
    assert verdict.alt_count is None
    with pytest.raises(Exception):
        verdict.alt_count = 0  # frozen: a verdict must not be edited after it is recorded


def test_the_alternate_read_carries_the_requests_own_capability_demand():
    """The request's `requirements` have to reach the alternate count, or "elsewhere" is overstated.

    A machine that would have refused the turn on capability (#64) is not somewhere this chain could
    have gone, and #355's moving half is priced off this number — so counting it errs in the one
    direction this instrument may not. The wiring is a single keyword argument, which is precisely the
    kind of thing a refactor drops without any test noticing, so it is asserted at the seam.
    """
    from llm_router.proxy import router as router_mod
    from llm_router.proxy.requirements import Requirements

    seen: dict[str, object] = {}

    async def _spy(db, principal, model, protocol, *, exclude_server_id, requirements=None):
        seen["model"], seen["exclude"] = model, exclude_server_id
        seen["requirements"] = requirements
        return START_RESIDENT, 2

    async def _go():
        original = router_mod._chain_alternates
        router_mod._chain_alternates = _spy
        try:
            return await router_mod._shadow_chain(
                None, None, {"input": "next turn"}, "m1", "openai",
                server_id=7, startable_now=False,
                requirements=Requirements(required=frozenset({"vision"})))
        finally:
            router_mod._chain_alternates = original

    verdict = asyncio.run(_go())

    assert verdict is not None
    assert (verdict.alt_startable, verdict.alt_count) == (START_RESIDENT, 2)
    assert seen["model"] == "m1" and seen["exclude"] == 7, (
        "the holder of the chain must be excluded: counting it as an alternate would report a "
        "machine that cannot take the turn as somewhere the turn could have gone"
    )
    assert seen["requirements"] is not None, (
        "the alternate read ran without the request's capability demand, so it counted machines "
        "that would have refused it (#64)"
    )
    assert "vision" in seen["requirements"].required


# --------------------------------------------------------------------------- the ledger
def test_the_ledger_columns_are_nullable_with_no_default():
    """An old row, or a non-chained row, or a switch off, all come back absent — never as a zero
    replay cost the shadow did not measure (#66).

    The last two are the acting pair from #355's ruling. `chain_rehome_server_id` is an Integer with no
    foreign key on purpose: the row outlives the server, and a chain that moved off a machine later
    deleted must keep saying which one it left.
    """
    for name in ("chain_reconstructable", "chain_replay_cost_ms", "chain_alt_startable",
                 "chain_alt_count", "chain_rehome_server_id", "chain_rehome_reason"):
        column = RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, name
    assert not RequestLog.__table__.columns["chain_rehome_server_id"].foreign_keys


def test_no_verdict_maps_every_field_to_none_in_one_place():
    """Both recorders render through the same helper, so a served row and a refusal row cannot
    disagree about which columns a non-question fills.
    """
    assert _chain_fields(None) == {"chain_reconstructable": None, "chain_replay_cost_ms": None,
                                  "chain_alt_startable": None, "chain_alt_count": None,
                                  "chain_rehome_server_id": None, "chain_rehome_reason": None}
    verdict = chain_shadow.ChainShadow(reconstructable="messages", replay_cost_ms=250,
                                       alt_startable=START_RESIDENT, alt_count=1)
    assert _chain_fields(verdict) == {"chain_reconstructable": "messages",
                                      "chain_replay_cost_ms": 250,
                                      "chain_alt_startable": START_RESIDENT,
                                      "chain_alt_count": 1,
                                      "chain_rehome_server_id": None,
                                      "chain_rehome_reason": None}
    # The acting half rides beside the shadow half on the same row: the machine it left, the reason it
    # could not serve, and — already in `chain_replay_cost_ms` — the price the move paid.
    moved = _chain_fields(verdict, ChainRehome(server_id=7, reason="offline"))
    assert moved["chain_rehome_server_id"] == 7 and moved["chain_rehome_reason"] == "offline"
    assert moved["chain_replay_cost_ms"] == 250


# --------------------------------------------------------------------------- the acting gate
def test_only_a_holder_that_cannot_serve_the_turn_opens_the_re_home():
    """The gate reads the holder's **cause**, not the status code, and three causes are not four refusals.

    `offline`, `owner_parked` and `availability` are the three ways the machine holding a chain can be
    unable to take this turn, and they are the three words the ledger column carries: a box being
    rebooted, an account switched off, and an operator blocking the model are three different fixes, and
    `sticky_target_unavailable` alone cannot tell the first two apart. The other two refusals the same
    function raises are not the gate's business — the caller was given a reason for them, and moving the
    turn would rewrite an answer the client already has.
    """
    replayable = {"model": "m1", "input": [_message("c|1"), _message("c|2")]}
    for cause in ("offline", "owner_parked", "availability"):
        exc = ChainHolderUnavailable(503, "the holder cannot take this turn", "server_error",
                                     cause=cause, code="sticky_target_unavailable")
        assert _chain_rehome_forced(replayable, exc, "m1") == cause, cause

    for exc in (OpenAIAPIError(400, "this chain is not yours", "invalid_request_error",
                               code="response_not_found"),
                OpenAIAPIError(400, "this host has no such capability", "invalid_request_error",
                               code="capability_not_supported")):
        assert _chain_rehome_forced(replayable, exc, "m1") is None, exc.code

    # Nothing to replay, and nothing to route elsewhere: both keep §6.8's own refusal rather than
    # inventing a conversation or a model to continue.
    gone = ChainHolderUnavailable(503, "the holder cannot take this turn", "server_error",
                                  cause="offline", code="sticky_target_unavailable")
    assert _chain_rehome_forced({"model": "m1", "input": "c|2"}, gone, "m1") is None
    assert _chain_rehome_forced(replayable, gone, None) is None


def test_the_switch_off_is_the_rollback_and_the_shadow_still_reads_the_body(monkeypatch) -> None:
    """Off restores the hard route at the gate itself, without blinding the instrument.

    A deployment that decides its chains must not move gets §6.8 back exactly; the shadow's columns are
    computed separately, so the ledger still says what a turn *would* have been able to replay. That is
    what lets the switch be judged from the rows a deployment already has.
    """
    monkeypatch.setattr(get_settings(), "chain_rehome_enabled", False)
    exc = ChainHolderUnavailable(503, "the holder cannot take this turn", "server_error",
                                 cause="offline", code="sticky_target_unavailable")
    assert _chain_rehome_forced({"model": "m1",
                                 "input": [_message("c|1"), _message("c|2")]}, exc, "m1") is None
    assert chain_shadow.inspect({"model": "m1",
                                 "input": [_message("c|1"), _message("c|2")]}).replayable


def test_the_re_home_switch_is_runtime_editable_visible_and_default_on():
    """On by default because the ruling is that a chain is re-homed and never refused, and **not**
    demoted because it is the one control on this card that changes routing.

    The three shadows beside it record a counterfactual and act on nothing, so their kill switches live
    in the Advanced tier. This one is the handle an operator reaches for when moved chains turn out to
    be wrong, and hiding it behind a collapsed card would make the rollback harder than the rule.
    """
    assert RUNTIME_SETTINGS["chain_rehome_enabled"] == (bool, None, None)
    assert get_settings().chain_rehome_enabled is True
    assert "chain_rehome_enabled" not in settings_catalog.ADVANCED_KEYS
    pinflip = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "pinflip")
    assert "chain_rehome_enabled" in pinflip[3]
    assert settings_catalog.SETTING_LABELS["chain_rehome_enabled"]
    assert settings_catalog.SETTING_MEANINGS["chain_rehome_enabled"]


def test_the_switch_is_runtime_editable_demoted_and_default_on():
    """On by default, because the ruling's evidence can only come from a live fleet and the fleet
    runs in a container nobody shells into; demoted because it is an instrument, not a knob.

    It sits on #352's pin-displacement card rather than earning one of its own: both shadows ask the
    chained-turn and pinned-turn versions of the same counterfactual and act on neither.
    """
    assert RUNTIME_SETTINGS["chain_shadow_enabled"] == (bool, None, None)
    assert get_settings().chain_shadow_enabled is True
    assert "chain_shadow_enabled" in settings_catalog.ADVANCED_KEYS
    pinflip = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "pinflip")
    assert "chain_shadow_enabled" in pinflip[3]
    assert "pin_flip_shadow_enabled" in pinflip[3], (
        "the two shadows that weigh a caller's slot against the rest of the fleet share a card"
    )
    assert settings_catalog.SETTING_LABELS["chain_shadow_enabled"]
    assert settings_catalog.SETTING_MEANINGS["chain_shadow_enabled"]


# --------------------------------------------------------------------------- end to end
def _two_box_fleet(**settings) -> dict:
    """Two healthy boxes serving the same model, engines and servers sharing names.

    `turn_ms` is long enough below that a background turn holds a box's single slot while a chained
    turn arrives, which is the one arrangement that makes the alternate question real.
    """
    return {
        "engines": [EngineSpec(name="a", models=("m1",), turn_ms=40),
                    EngineSpec(name="b", models=("m1",), turn_ms=40)],
        "servers": [ServerSpec(name="a", engine="a"), ServerSpec(name="b", engine="b")],
        "keys": [KeySpec(label="agent")],
        "settings": dict(settings),
    }


def _one_busy_box_fleet() -> dict:
    """One box, one slot, and a turn long enough to still be running when the next one arrives."""
    return {
        "engines": [EngineSpec(name="solo", models=("m1",), turn_ms=900)],
        "servers": [ServerSpec(name="solo", engine="solo", max_concurrent=1)],
        "keys": [KeySpec(label="agent")],
        "settings": {},
    }


async def test_a_chained_turn_records_what_it_carried_and_goes_nowhere():
    """The instrument's own contract: a chained turn is read, recorded, and still served by the
    machine holding its prefix.

    A string `input` is the normal agent shape, so the row says `turn-only` with nothing to price;
    the alternate pair is NULL because the holder could take the turn this instant, which is not the
    same answer as "nowhere to go" (#66).
    """
    async with sim_fleet(**_two_box_fleet()) as fleet:
        first = await fleet.response("agent", "m1", chain="shadow-a", turn=1)
        assert first.status_code == 200, first.text
        home = first.json()["served_by"]
        second = await fleet.response("agent", "m1", chain="shadow-a", turn=2,
                                      previous_response_id=first.json()["id"])
        assert second.status_code == 200, second.text
        assert second.json()["served_by"] == home, (
            "the shadow moved a chain: §5's hard route is untouched until #411 prices a hand-over"
        )

        rows = await fleet.wait_rows(2)
        chained = rows[-1]
        assert chained.pin_state == "sticky"
        assert chained.chain_reconstructable == chain_shadow.BODY_TURN_ONLY
        assert chained.chain_replay_cost_ms is None
        assert chained.chain_alt_startable is None and chained.chain_alt_count is None
        # The turn that opened the chain named no `previous_response_id`, so it is not a chained turn
        # and asks nothing (#66) — the absence is what makes the row above readable.
        assert rows[0].chain_reconstructable is None


async def test_a_body_that_carries_its_history_has_a_price():
    """`messages` through the real proxy: replayable, priced, and still not everything the turn needs.

    The price comes from the body in hand, not from `conv_chain_chars` — the conversation registry
    reads `messages`, which a `/v1/responses` body does not have, so a chained turn has never had a
    chain size until #355 asked for one.
    """
    history = [{"role": "user", "content": "shadow-b|1"},
               {"role": "assistant", "content": "x" * 400},
               {"role": "user", "content": "shadow-b|2"}]
    async with sim_fleet(**_two_box_fleet()) as fleet:
        first = await fleet.response("agent", "m1", chain="shadow-b", turn=1)
        assert first.status_code == 200, first.text
        home = first.json()["served_by"]
        second = await fleet.response("agent", "m1", chain="shadow-b", turn=2,
                                      previous_response_id=first.json()["id"],
                                      extra={"input": history})
        assert second.status_code == 200, second.text
        assert second.json()["served_by"] == home

        chained = (await fleet.wait_rows(2))[-1]
        assert chained.chain_reconstructable == chain_shadow.BODY_MESSAGES
        assert chained.chain_replay_cost_ms == chain_shadow.replay_cost_ms(
            chain_shadow.inspect({"input": history}).carried_chars,
            get_settings().conv_prefill_ms_per_kchar)
        assert chained.chain_replay_cost_ms > 0


async def test_a_held_chain_asks_the_alternate_question_and_a_lone_fleet_answers_zero():
    """The one case the ruling is read for, and the NULL-versus-0 boundary in the same row.

    A single-box fleet with that box busy: the machine holding the conversation cannot take the turn,
    so the alternate question is asked — and its honest answer is `0`, no other machine the key may
    use offers the model. `0` is a finding and not a gap; NULL would have let a reader believe the
    question had not run (#66). The turn still waits for its holder rather than moving.
    """
    async with sim_fleet(**_one_busy_box_fleet()) as fleet:
        first = await fleet.response("agent", "m1", chain="shadow-c", turn=1)
        assert first.status_code == 200, first.text

        # A background turn on a different chain, holding the box's only slot.
        background = asyncio.create_task(
            fleet.response("agent", "m1", chain="shadow-busy", turn=1))
        await wait_until(lambda: fleet.engine("solo").agent_turn_count() >= 2)

        follow = await fleet.response("agent", "m1", chain="shadow-c", turn=2,
                                      previous_response_id=first.json()["id"])
        assert follow.status_code == 200, follow.text
        assert follow.json()["served_by"] == first.json()["served_by"]
        await background

        chained = [r for r in await fleet.wait_rows(3)
                   if r.pin_state == "sticky" and r.chain_reconstructable is not None][-1]
        assert chained.chain_alt_startable is None
        assert chained.chain_alt_count == 0


async def test_the_switch_off_asks_nothing():
    """Off is not "no chain could move": the four columns stay empty rather than showing a verdict.

    The same turn shape, on a switch-off fleet, produces the same routing and no reading at all —
    which is what makes the on-run above a measurement rather than an artefact of the instrument.
    """
    async with sim_fleet(**_two_box_fleet(chain_shadow_enabled=False)) as fleet:
        first = await fleet.response("agent", "m1", chain="shadow-off", turn=1)
        assert first.status_code == 200, first.text
        second = await fleet.response("agent", "m1", chain="shadow-off", turn=2,
                                      previous_response_id=first.json()["id"])
        assert second.status_code == 200, second.text
        assert second.json()["served_by"] == first.json()["served_by"]

        rows = await fleet.wait_rows(2)
        assert rows[-1].pin_state == "sticky"
        for name in ("chain_reconstructable", "chain_replay_cost_ms", "chain_alt_startable",
                     "chain_alt_count"):
            assert getattr(rows[-1], name) is None, name


async def test_the_re_home_switch_off_puts_the_hard_route_back():
    """`chain_rehome_enabled=False` is the rollback, and the shadow keeps saying what it cost.

    The same fleet, the same gone box, and a body that does carry its conversation — the exact shape
    the moving half acts on. With the switch off the turn is refused the way §6.8 always refused it,
    while `chain_reconstructable` still reads `messages` on that refusal: the instrument reports the
    chain an operator chose not to move, which is the difference between a switch and a blindness
    (#66). The re-home pair stays NULL, because nothing moved and "could have" is not a fact the
    ledger is allowed to invent.
    """
    async with sim_fleet(**_two_box_fleet(chain_rehome_enabled=False)) as fleet:
        first = await fleet.response("agent", "m1", chain="rehome-off", turn=1, history=True)
        assert first.status_code == 200, first.text
        home = first.json()["served_by"]
        await fleet.bring_down(home)
        await fleet.mark_unlive(home)

        follow = await fleet.response("agent", "m1", chain="rehome-off", turn=2,
                                      previous_response_id=first.json()["id"], history=True)
        error = (follow.json().get("error") or {}) if follow.content else {}
        assert follow.status_code == 503, (
            f"the switch off did not restore the hard route: {follow.status_code} "
            f"{error.get('code')} — {follow.text}"
        )
        assert error.get("code") == "sticky_target_unavailable", error

        refusal = (await fleet.wait_rows(2))[-1]
        assert refusal.chain_reconstructable == chain_shadow.BODY_MESSAGES, (
            "the shadow stopped reading a chain the router refused to move")
        assert refusal.chain_rehome_server_id is None and refusal.chain_rehome_reason is None, (
            "a chain that was never moved reads in the ledger as if it had been")
