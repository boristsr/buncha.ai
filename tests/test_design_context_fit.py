"""#573: the candidate walk never asks whether a request fits a machine's window.

Design test (#522): the ruling is the specification, and a red test here means the router does not do
what was ruled, not that a test got stale.

Ruled in `docs/routing-principles.md` under "Also binding", and written out in `docs/routing.md` §11:

    **The router never estimates whether a request fits a machine's window**: the candidate walk chooses
    from what it already reads — door, route surface, answered capability, residency, measured score —
    and an engine that refuses the turn for size is the answer, forwarded with its own wording and
    recorded against that machine so a person can count how often this stance costs anything.

**Decides:** a prompt larger than a machine's advertised window is that machine's answer to give, not a
reason to leave it out of the walk. — #573

Maintainer ruling 23319 (2026-12-13) chose Option 4 — *"leave it to the engine — today's behaviour
stands. No router-side context-fit check is built."* — with the cost named rather than shaved down: 29
turns of one conversation were refused in one day on `router.example` by `box-anon` after crossing its
131,072-token window, while wider-window machines served that same conversation 144 times. A ruling to
build nothing still needs a proof, because the thing it rules out is a plausible-looking feature
contribution: one `if` in the eligibility walk, reviewed as code, with nothing in the corpus to say it
was decided against. That `if` is what these two tests are armed for.

**The two claims**, each with the mutation that reddens it and only it (both run against the shipped
code before being written down):

1. **A turn larger than the only window in the fleet still reaches that box.** Rig: one machine whose
   engine advertises 600 tokens, one prompt many times larger. Mutation: drop any candidate whose
   recorded window is below the request's estimated size — a context-fit filter's minimal shape, and
   the same shape the ticket's Options 1 and 2 argued over. The claim goes red as a refusal that never
   reached an engine, which is exactly how the ruling says it must not read.
2. **A wider window does not take the turn off the faster narrow box.** Rig: two machines for one
   model, the *narrower* one the faster one by measured latency, and the prompt dwarfing the narrow
   window. Mutation: order the candidates by window width, which is the quieter of the two possible
   mechanisms — nothing is excluded, so the only witness is which engine's log the ask appears in.
   Claim 1 cannot see this one: a filter and a sort are different code, and only one of them is a
   refusal. Measured: the filter reddens both tests (`2 failed`), the sort reddens this one alone
   (`1 failed, 1 passed`), and the file is green with the shipped code (`2 passed`).

What is deliberately **not** claimed here, because the ruling says it is already the shape of the
router. The window is read in one place, and it *widens* there: residency's capacity decline
(`_over_capacity` in `routing/residency.py`, #439) drops a hold over a prefix that cannot fit, and the
population that fires it is guarded by `tests/test_residency_over_capacity_row.py` and
`tests/test_residency_enforcement.py`. And an engine's own size refusal is forwarded in the engine's own
words — `tests/test_api_surface.py::
test_upstream_rejection_is_forwarded_without_pin_or_verdict` sends a prompt whose fake-engine answer is
`context_length_exceeded` and asserts the caller sees that code and the row records `upstream_4xx`.

¶4 of the ruling calls that pair the compensating control, and the split is worth stating exactly, because
the two halves are different instruments. The engine's *wording* goes to the caller and is not stored; the
ledger keeps the status, the machine, the refusal class, and — the part claim 1 asserts — `conv_chain_chars`,
the size of the turn as the router itself measured it. That column is written by `_log_row`, the same call
the rejection path uses, which is what lets a count of this stance's cost be taken even from a machine that
answered nothing but 400. Cited rather than repeated for the pass-through half; asserted here for the
countable half.

See `tests/sim_fleet.py` for the rig; `EngineSpec.context_length` is what a box says about itself on its
own `/v1/models` entry, so the premise below is discovery's answer, not a column a test wrote.
"""

from __future__ import annotations

import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import ServerModel
from buncha_ai.routing.metrics import metrics_registry
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# The narrow box's advertised window, and a prompt that dwarfs it. `OVERSIZED` is ~15,000 tokens at the
# router's own conversion (`_CHARS_PER_TOKEN = 4.0` in `routing/residency.py`) and 25x the window the box
# advertises, so a fit check of any coarseness fires — and it is plain text, so no capability, route
# surface, or token-counting quirk is what the rig is actually exercising.
NARROW_CTX = 600
WIDE_CTX = 131_072
OVERSIZED = "x" * 60_000

CHAT = "/v1/chat/completions"


def _narrow_only() -> dict:
    """One machine, one model, one window the test is about to dwarf."""
    return {
        "engines": [EngineSpec(name="narrow", models=("m1",), turn_ms=100, context_length=NARROW_CTX)],
        "servers": [ServerSpec(name="narrow", engine="narrow", max_concurrent=2)],
        "keys": [KeySpec(label="caller")],
    }


def _narrow_and_wide() -> dict:
    """Two machines for one model, where the **faster** one is the one with the smaller window.

    The speeds are the point: `turn_ms` 100 against 1000 is a ten-fold difference the router measures for
    itself, so claim 2 asks a real question — whose opinion wins, the score or the window — and answers it
    with an engine's log rather than with a list a test built.
    """
    return {
        "engines": [
            EngineSpec(name="narrow", models=("m1",), turn_ms=100, context_length=NARROW_CTX),
            EngineSpec(name="wide", models=("m1",), turn_ms=1000, context_length=WIDE_CTX),
        ],
        "servers": [
            ServerSpec(name="narrow", engine="narrow", max_concurrent=2),
            ServerSpec(name="wide", engine="wide", max_concurrent=2),
        ],
        # Two keys, because §6.4's pin is keyed on credential and model. The warm-up turns below earn the
        # score on one credential; the measured turn arrives on a credential that has never been served,
        # so what it is routed by can only be the walk itself and not a pin jumping the queue.
        "keys": [KeySpec(label="warmer"), KeySpec(label="caller")],
    }


async def _asked(fleet, box: str) -> int:
    """How many times this box's own engine has been asked on the chat surface."""
    return len(fleet.engine(box).asked_on(CHAT))


async def _stored_window(fleet, box: str, short: str = "m1") -> int | None:
    """What the router recorded this box advertises — the premise every claim here leans on.

    Read back from the model row rather than from `EngineSpec`, because a rig whose premise was never
    discovered proves nothing about a walk that ignores it.
    """
    factory = get_session_factory()
    async with factory() as session:
        found = list((await session.exec(
            select(ServerModel).where(ServerModel.server_id == fleet.server_ids[box],
                                      ServerModel.model_id == fleet.model(short)),
        )).all())
    assert len(found) == 1, f"no model row for {box}/{short}: {found}"
    return found[0].context_length


async def test_a_turn_larger_than_the_only_window_is_still_handed_to_that_box():
    """Claim 1: the engine is the one that says no, and saying no costs a turn rather than a refusal.

    Mutation: skip a candidate whose `context_length` is below the request's estimated size (the
    context-fit filter's minimal shape). The ask below then never happens and the caller is refused by the
    router, which is the behaviour 23319 rules out.
    """
    async with sim_fleet(**_narrow_only()) as fleet:
        assert await _stored_window(fleet, "narrow") == NARROW_CTX, (
            "discovery never recorded the narrow window, so this rig is not the premise it claims"
        )

        before = await _asked(fleet, "narrow")
        resp = await fleet.chat("caller", "m1", chain="big", turn=1,
                                extra={"messages": [{"role": "user", "content": OVERSIZED}]})

        # 200 because the fake engine states no window of its own: it advertises 600 and answers anyway.
        # The number is not the claim — that the box was reached at all is, and it is the row below that
        # says the router wrote an answer rather than a refusal.
        assert resp.status_code == 200, resp.text
        assert await _asked(fleet, "narrow") == before + 1, (
            f"{len(OVERSIZED)} characters against a box advertising {NARROW_CTX} tokens of window, and "
            "the box was never asked: something between the caller and the engine read the window"
        )

        rows = [r for r in await fleet.rows(models=["m1"]) if r.model_requested == fleet.model("m1")]
        assert len(rows) == 1, f"expected one row for one turn: {rows}"
        assert rows[0].status == 200 and rows[0].error_class is None, (
            f"the ledger did not record a served answer: {rows[0].status} {rows[0].error_class}"
        )
        assert rows[0].server_id == fleet.server_ids["narrow"], (
            "the answer is not attributed to the machine that gave it, so the count the ruling calls its "
            "compensating control cannot be taken from the ledger"
        )
        # ¶4 of the ruling makes the ledger the compensating control, and this is the column that earns it:
        # the turn's size as the router measured it, written by `_log_row` and not by the engine, which is
        # why an engine that refused the turn leaves the same figure behind. Refusals per machine are
        # countable from `error_class`; without the size beside them, "this stance costs 29 turns a day"
        # and "this stance is about to cost more" are the same number.
        assert rows[0].conv_chain_chars and rows[0].conv_chain_chars > NARROW_CTX, (
            f"the row does not carry the size that made this turn worth arguing about: "
            f"{rows[0].conv_chain_chars!r} against a {NARROW_CTX}-token window"
        )


async def test_a_wider_window_does_not_take_the_turn_off_the_faster_narrow_box():
    """Claim 2: width is not an ordering key, so the scored machine keeps the oversized turn.

    Mutation: order the candidates by `context_length` descending. Nothing is excluded, so no refusal
    appears and claim 1 stays green; the only witness is the narrow box's own engine log.
    """
    async with sim_fleet(**_narrow_and_wide()) as fleet:
        # Earn the score rather than declare it: one small turn on each box, named, on the credential
        # that will not make the measured request.
        for box in ("narrow", "wide"):
            resp = await fleet.chat("warmer", "m1", chain=f"warm-{box}", turn=1,
                                    extra={"model": fleet.direct_model(box, "m1")})
            assert resp.status_code == 200, resp.text
        lat = {b: metrics_registry.peek(fleet.server_ids[b]).ewma_latency_ms
               for b in ("narrow", "wide")}
        assert lat["narrow"] is not None and lat["wide"] is not None and lat["narrow"] < lat["wide"], (
            f"the rig's premise is gone, so the claim below has no scored order to hold: {lat}"
        )
        assert await _stored_window(fleet, "narrow") == NARROW_CTX
        assert await _stored_window(fleet, "wide") == WIDE_CTX, (
            "the wide box's window was not recorded, so the sort the mutation adds would have nothing "
            "to sort by and this test would pass for the wrong reason"
        )

        asked = {b: await _asked(fleet, b) for b in ("narrow", "wide")}
        resp = await fleet.chat("caller", "m1", chain="big", turn=1,
                                extra={"messages": [{"role": "user", "content": OVERSIZED}]})
        assert resp.status_code == 200, resp.text

        after = {b: await _asked(fleet, b) for b in ("narrow", "wide")}
        assert after["narrow"] == asked["narrow"] + 1, (
            f"the faster box was passed over for a turn that does not fit it: asked {asked} -> {after}"
        )
        assert after["wide"] == asked["wide"], (
            f"the wide box took a turn the narrow box had already earned, on a fleet whose scores say "
            f"otherwise: asked {asked} -> {after}"
        )
