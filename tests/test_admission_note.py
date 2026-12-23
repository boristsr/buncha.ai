"""#341: an out-of-queue refusal row says *why* nothing could serve it.

Before this column, a refusal row carried `error_class` and nothing else. #338's storm wrote 146,787
null-server rows that could say "someone hammered this model" and not "and here is why nothing could
answer it", because eligibility computed the reasons and threw them away. `admission_note` is that
discarded fact: bounded `server_id:reason` pairs, assembled where the refusal is raised.

Two of the ticket's cases cannot be asserted from the ledger at all, and that is itself a fact worth
stating: #133 writes a refusal row only for a 5xx or 499, so a 404 (`model_not_found`,
`endpoint_not_supported`) and a 400 `capability_not_supported` are admissions that produce **no row**
while still excluding real hosts. Those are asserted on the `AdmissionTrace` the caller passes into
`resolve_candidates_full` — the same object the router hands to `_record_refusal` when it does write a
row, so the note under a refusal and the note under a silent 404 are the same computation.

`gap_memory` and `load_failed` are the two codes the live read on the dev instance found neither on
traffic nor among the reasons named as needing a fleet shape this machine lacks, and each has a reason
of its own: the gap-memory walk answers the 404 that writes no row, so no load against any fleet can
produce that sighting, and `load_failed` needs an engine that actually fails a load, which no machine
here was doing. Both are asserted below at the walk that skips the candidate — #341's answer to the
"what is still owed" question was precisely that these two can only be seen where the reason is set.

The bounds the ticket sets are asserted as deliberately as the behaviour:
* NULL when nothing was excluded — never `""`, never `0` (#66);
* a long list is cut with a visible marker, inside the cap;
* a host that a profile pool keeps on a later entry is not blamed for an earlier one (rule 4: no
  verdict the router did not earn);
* `server_id` stays NULL on a refusal row (#133), and no prompt text reaches the column (#294's
  redaction rules apply to a new column like any other).
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlmodel import select

import test_refusal_log as rl
from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ConnectMode,
    KeyPriority,
    ModelAccessMode,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    VirtualProfile,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.proxy.admission import (
    AVAILABILITY,
    CAPABILITY,
    GAP_MEMORY,
    LOAD_FAILED,
    MAX_NOTE_CHARS,
    NOT_ADVERTISED,
    OFFLINE,
    OWNER_PARKED,
    PROTOCOL,
    QUEUE_FULL,
    QUEUE_TIMEOUT,
    SERVER_OFFLINE,
    WARMING,
    AdmissionTrace,
    parse_note,
)
from buncha_ai.proxy.eligibility import admission_offline_reason, resolve_candidates_full
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.protocols import ANTHROPIC
from buncha_ai.proxy.requirements import Requirements
from buncha_ai.proxy.route_gaps import route_gaps
from buncha_ai.proxy.route_matrix import (
    ROUTE_BY_PATH,
    SOURCE_ORIGIN_ANSWER,
    UNSUPPORTED,
    VerdictRow,
    store_matrix,
)
from buncha_ai.routing import warmth
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.scheduler import scheduler_registry
from sim_fleet import wait_scheduler

# Long set (#354): 5.4 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


DEAD_ENGINE = rl.DEAD_ENGINE
ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


def _run(fn):
    """Run one query against the test database, the way the unit-level routing tests do."""
    async def _go():
        async with get_session_factory()() as session:
            return await fn(session)

    return asyncio.run(_go())


def _principal(user_id: int) -> KeyPrincipal:
    return KeyPrincipal(key_id=1, user_id=user_id, priority=KeyPriority.medium,
                        privacy_mode=False, is_admin=False)


def _admin_id() -> int:
    return _run(lambda s: _admin_in(s))


async def _admin_in(session) -> int:
    admin = (await session.exec(select(User).where(
        User.username == ADMIN_USER
    ))).first()
    assert admin is not None and admin.id is not None
    return admin.id


def _live_server(owner_id: int, *, name: str, protocols: list[str] | None = None,
                 models: dict[str, dict] | None = None,
                 access_mode: ModelAccessMode | None = None,
                 selection: list[str] | None = None) -> int:
    """A live direct server over a dead engine, with the model rows a test needs.

    Discovery is never run: `ServerModel` rows are written by hand, because these tests are about
    admission, not about what an engine reported. `models` maps a model id to the row's fields.
    """
    async def _go() -> int:
        async with get_session_factory()() as session:
            server = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=ShareScope.all,
                **({"protocols_json": json.dumps(protocols)} if protocols is not None else {}),
                **({"model_access_mode": access_mode} if access_mode is not None else {}),
                **({"model_selection_json": json.dumps(selection)} if selection is not None else {}),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id = server.id
            for model_id, fields in (models or {}).items():
                session.add(ServerModel(server_id=server_id, model_id=model_id, **fields))
            await session.commit()
            return server_id

    return asyncio.run(_go())


def _resolve(user_id: int, requested: str, *, requirements: Requirements | None = None,
             engine_path: str | None = None) -> tuple[int, AdmissionTrace]:
    """Resolve once with a caller-owned trace: the answer the client gets, and the note a refusal
    would carry. The trace is what the ledger assertions below cannot provide for a 404 or a 400."""
    trace = AdmissionTrace()

    async def _go() -> int:
        async with get_session_factory()() as session:
            try:
                await resolve_candidates_full(
                    session, _principal(user_id), requested, requirements=requirements,
                    engine_path=engine_path, trace=trace,
                )
            except OpenAIAPIError as exc:
                return exc.status
            return 200

    return asyncio.run(_go()), trace


# --------------------------------------------------------------------------- the note itself
def test_pairs_are_ordered_by_reason_then_server_and_never_repeated():
    """The order is what makes Analytics' group-by work: two requests refused the same way must
    write the same string, and a reason stated twice is not a stronger reason."""
    trace = AdmissionTrace()
    trace.exclude(30, QUEUE_FULL)
    trace.exclude(11, NOT_ADVERTISED)
    trace.exclude(4, NOT_ADVERTISED)
    trace.exclude(11, NOT_ADVERTISED)  # the same host consulted on two branches of one resolution
    trace.exclude(None, PROTOCOL)  # a synthesized candidate has no row to name (#227)
    assert trace.render() == "4:not_advertised 11:not_advertised 30:queue_full"
    assert trace.reason_codes() == [NOT_ADVERTISED, QUEUE_FULL]


def test_a_host_a_pool_keeps_on_a_later_entry_is_not_blamed():
    """#341 rule 4: a verdict the router did not earn is not written. A pool asks its members one
    entry at a time, so a host ruled out for an early entry and kept for a later one was never
    excluded from this request."""
    trace = AdmissionTrace()
    trace.exclude(7, NOT_ADVERTISED)
    trace.exclude(8, AVAILABILITY)
    trace.kept(7)
    assert trace.render() == "8:availability"


def test_a_long_list_is_cut_with_a_visible_marker_inside_the_cap():
    """Truncation is stated rather than silent, and the cap is the column's promise, not a hint."""
    trace = AdmissionTrace()
    for i in range(1, 41):
        trace.exclude(i, OFFLINE)
    note = trace.render()
    assert note is not None and len(note) <= MAX_NOTE_CHARS
    assert note.endswith("more)") and "(+" in note
    assert note.startswith("1:offline")
    # Whatever survived is a real pair, and the count says how many did not.
    shown = note.split(" (+")[0].split(" ")
    dropped = int(note.split("(+")[1].split(" ")[0])
    assert len(shown) + dropped == 40


def test_an_empty_trace_is_null_rather_than_an_empty_string():
    """#66: nothing excluded and "excluded nothing visible" are different facts, and the column says
    the first one by being absent."""
    assert AdmissionTrace().render() is None
    trace = AdmissionTrace()
    trace.exclude(None, OFFLINE)
    assert trace.render() is None


# --------------------------------------------------------------------------- what was excluded
def test_every_host_that_said_no_to_a_capability_is_named_with_the_flags():
    """#64's refusal names the capability to the *client*; the ledger used to get none of it. The
    flags are sorted, because `Requirements.required` is a set — two orders would split one refusal
    into two Analytics groups."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    denied = _live_server(admin, name=f"note341-denied-{tag}", models={
        f"cap-{tag}": {"capabilities_json": '{"tools": false, "vision": false}'},
    })
    also_denied = _live_server(admin, name=f"note341-denied2-{tag}", models={
        f"cap-{tag}": {"capabilities_json": '{"vision": false, "tools": false}'},
    })
    status, trace = _resolve(admin, f"cap-{tag}", requirements=Requirements(
        required=frozenset({"tools", "vision"}),
        reasons={"tools": "the request sends tools", "vision": "the request sends an image"},
    ))
    assert status == 400  # `capability_not_supported` — refused by the router, and no row (#133)
    assert trace.reason_codes() == [CAPABILITY]
    assert trace.render() == (
        f"{denied}:capability(tools,vision) {also_denied}:capability(tools,vision)"
    )


def test_a_server_that_does_not_speak_the_door_is_named_as_protocol_and_still_404s():
    """#192's deliberate shape is untouched: a cross-protocol request answers like an unknown model.
    What is new is that the note says *why*, which is the difference between a typo and a fleet that
    only speaks Anthropic."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    claude_only = _live_server(admin, name=f"note341-anth-{tag}", protocols=[ANTHROPIC], models={
        f"wire-{tag}": {},
    })
    status, trace = _resolve(admin, f"wire-{tag}")
    assert status == 404  # `model_not_found`, exactly as before
    assert trace.render() == f"{claude_only}:protocol"


def test_nothing_advertises_the_id_is_named_apart_from_a_blocked_id():
    """#99 blocks an advertised model and 404s it like an unknown one on purpose; the note keeps the
    two facts apart, because the operator's fix is different — one is a typo, one is a switch."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    blocked = _live_server(
        admin, name=f"note341-blocked-{tag}", access_mode=ModelAccessMode.blocklist,
        selection=[f"held-{tag}"], models={f"held-{tag}": {}},
    )
    status, trace = _resolve(admin, f"held-{tag}")
    assert status == 404
    assert trace.render() == f"{blocked}:availability"

    other = _live_server(admin, name=f"note341-absent-{tag}", models={f"other-{tag}": {}})
    status, trace = _resolve(admin, f"missing-{tag}")
    assert status == 404
    assert trace.reason_codes() == [NOT_ADVERTISED]
    assert f"{other}:not_advertised" in (trace.render() or "")


def test_a_pool_that_keeps_a_member_writes_no_note():
    """The rule-4 case end to end: a two-entry pool over two hosts, each holding one entry. Every
    host is ruled out for one entry and kept for the other, so nothing was excluded and the note is
    NULL rather than a list of hosts this request could have been served by."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    _live_server(admin, name=f"note341-pool-a-{tag}", models={f"one-{tag}": {}})
    _live_server(admin, name=f"note341-pool-b-{tag}", models={f"two-{tag}": {}})

    async def _seed() -> None:
        async with get_session_factory()() as session:
            session.add(VirtualProfile(
                owner_id=admin, name=f"pool-{tag}", share_scope=ShareScope.all,
                entries_json=json.dumps([{"model": f"one-{tag}"}, {"model": f"two-{tag}"}]),
            ))
            await session.commit()

    asyncio.run(_seed())
    status, trace = _resolve(admin, f"pool-{tag}")
    assert status == 200
    assert trace.render() is None


def test_a_route_verdict_that_removed_a_host_names_the_verdicts_source():
    """#327 drops a host whose stored verdict rules this surface out, and #330's answer was to say
    *who* said it. The note quotes the verdict's own source name rather than spelling "no such route"
    a second way (#234's module doc), because a stale probe and a shipped claim need different fixes."""
    SPEECH = "/v1/audio/speech"
    route_gaps.clear()  # a remembered gap from another module would be a second, different reason
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    sid = _live_server(admin, name=f"note341-route-{tag}", models={f"speech-{tag}": {}})

    async def _store() -> None:
        async with get_session_factory()() as session:
            await store_matrix(session, sid, {
                ROUTE_BY_PATH[SPEECH].name: VerdictRow(
                    verdict=UNSUPPORTED, signals=("engine-answer",),
                    source=SOURCE_ORIGIN_ANSWER, probed_at=utcnow(), authenticated=True,
                ),
            })
            await session.commit()

    asyncio.run(_store())
    status, trace = _resolve(admin, f"speech-{tag}", engine_path=SPEECH)
    assert status == 404  # `endpoint_not_supported` (#327), which still writes no row (#133)
    assert trace.render() == f"{sid}:route(origin-answer)"


# --------------------------------------------------------------------------- the row a client hit
async def test_a_capacity_refusal_names_the_offline_machine_the_caller_is_not_told_about():
    """#206 withholds a server's state from a caller, and #133 leaves the row without a `server_id`;
    that is exactly why the operator could not tell a parked machine from a missing model. The row
    now says which host was parked and why, while the caller's answer keeps its old wording."""
    uid = uuid.uuid4().hex[:8]
    model = f"note341-offline-{uid}"
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_unavailable_server(admin_id, f"note341-off-{uid}", model)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            resp = await rl._chat(client, key, model)
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"]["code"] == "model_unavailable"
        # The refusal says nothing about the machine: no name in the message, no id in the body.
        assert server_id is not None and str(server_id) not in resp.text
        assert f"note341-off-{uid}" not in resp.text
        rows = await rl._log_rows(model)
        refusals = [r for r in rows if r.server_id is None]
        assert len(refusals) == 1 and refusals[0].error_class == "model_unavailable"
        assert refusals[0].admission_note == f"{server_id}:offline"
    finally:
        await rl._shutdown(router)


async def _create_disabled_server(owner_id: int, name: str, model: str) -> int:
    """A row the operator switched off while its health still reads online — #934's exact shape."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=rl.DEAD_ENGINE, share_scope=ShareScope.all,
            status=ServerStatus.online, enabled=False,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
        session.add(ServerModel(server_id=server_id, model_id=model))
        await session.commit()
        return server_id


async def test_a_switched_off_machine_names_the_switch_in_the_note():
    """#938 ruling B: the code stays `offline`, and the gate that fired rides beside it.

    The string exists because of what #934 read on the live instance: a row whose `status` said
    `online`, whose `online` said `true` and whose `enabled` said `false` produced `1:offline`, and the
    operator went looking for a dead tunnel. `disabled` is the one gate no field *besides* the row's own
    flag named, so it is the one that gets a suffix; the degraded machine above still reads bare
    `offline`, because `status` says that on its own.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"note938-off-{uid}"
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await _create_disabled_server(admin_id, f"note938-off-{uid}", model)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            resp = await rl._chat(client, key, model)
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"]["code"] == "model_unavailable"
        rows = await rl._log_rows(model)
        refusals = [r for r in rows if r.server_id is None]
        assert len(refusals) == 1, rl._shape(rows)
        assert refusals[0].admission_note == f"{server_id}:offline(disabled)"
        # The caller's answer is untouched (#206): the note is an operator artefact, and a client that
        # was never granted this machine must not learn its name or its switch from a refusal body.
        assert str(server_id) not in resp.text and "disabled" not in resp.text
    finally:
        await rl._shutdown(router)


def test_a_detail_suffix_never_splits_the_offline_group():
    """Ruling B's whole cost: `offline(disabled)` ranks, folds and reads back as `offline`.

    Old rows carry the bare code and new rows carry the suffix. If the suffix became its own bucket, the
    Requests page's group-by and every saved filter would straddle the rename day-over-day — which is why
    option A (a new `disabled` code) was rejected rather than merely unfavored.
    """
    trace = AdmissionTrace()
    trace.exclude(3, OFFLINE)
    trace.exclude(4, f"{OFFLINE}(disabled)")
    assert trace.reason_codes() == [OFFLINE]
    assert trace.ids_for(OFFLINE) == "3 4"
    note = trace.render()
    assert note == "3:offline 4:offline(disabled)"
    assert parse_note(note)[0] == [(3, OFFLINE), (4, OFFLINE)]


@pytest.mark.parametrize(
    ("fields", "owner_active", "expected"),
    [
        # The switch is the only gate that gets a suffix, because it is the only one no field
        # *besides* the row named on #934: `status` said `online`, `online` said `true`.
        ({"enabled": False, "status": ServerStatus.online}, True, f"{OFFLINE}(disabled)"),
        # A degraded mark is written on the row itself, so the bare code already says enough, and a
        # suffix here would split the note's `offline` bucket for a cause the card shows anyway.
        ({"enabled": True, "status": ServerStatus.degraded}, True, OFFLINE),
        # A tunnel with no agent: the registry's own fact, and the row's `online` field carries it.
        ({"enabled": True, "status": ServerStatus.online, "connect_mode": ConnectMode.tunnel},
         True, OFFLINE),
        # The account gate keeps its own code, unchanged (#292).
        ({"enabled": False, "status": ServerStatus.online}, False, OWNER_PARKED),
    ],
)
def test_only_the_hand_switch_grows_a_detail_suffix(fields: dict, owner_active: bool,
                                                    expected: str) -> None:
    """Ruling B's boundary: one code, and only the switch names itself inside it."""
    server = Server(owner_id=1, name=f"suffix-{uuid.uuid4().hex[:8]}", engine_url=rl.DEAD_ENGINE,
                    **{"connect_mode": ConnectMode.direct, **fields})
    assert admission_offline_reason(server, owner_active=owner_active) == expected


async def _switch_off(server_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        server.enabled = False
        session.add(server)
        await session.commit()


async def test_a_chain_refusal_blames_the_switch_in_the_note_too():
    """The chain door names the switch the same way a fresh request does (#938), and the ledger's
    re-home column keeps the bare code its own wording documents (#355).

    #934's operator read a note. The chain path (`proxy/router.py`, the `previous_response_id` holder
    check) writes that same note from the same gate, so it had the same misleading string: a turn
    continued against a machine the operator switched off read `1:offline` beside a row whose `status`
    said `online`. `ChainHolderUnavailable.cause` is a different artefact — it writes
    `chain_rehome_reason`, whose documented vocabulary is the three bare names — so it is left alone.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"chain938-{uid}"
    engine = await rl._start(rl._make_engine(model, responses=True))
    router = await rl._start(router_app)
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_server(admin_id, engine.port, name=f"chain938-srv-{uid}")
        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router.port}") as client:
            first = await client.post("/v1/responses", headers=headers,
                                      json={"model": model, "input": "hi"})
            assert first.status_code == 200, first.text
            await _switch_off(server_id)
            second = await client.post(
                "/v1/responses", headers=headers,
                json={"model": model, "input": "again",
                      "previous_response_id": first.json()["id"]},
            )
        assert second.status_code == 503, second.text
        assert second.json()["error"]["code"] == "sticky_target_unavailable"
        rows = await rl._log_rows(model)
        refusal = next(r for r in rows if r.server_id is None)
        assert refusal.admission_note == f"{server_id}:offline(disabled)"
        assert refusal.chain_rehome_reason is None or "(" not in refusal.chain_rehome_reason
    finally:
        await rl._shutdown(engine, router)


async def test_a_queue_full_refusal_blames_no_server_and_carries_no_prompt():
    """The ticket's last two cases in one request. Nothing was excluded from the candidate list and
    the queue was full, so the note says only the queue reason; `server_id` stays NULL (#133), which
    is what makes the note the operator's only clue; and a prompt-shaped payload never reaches it."""
    secret = f"PROMPT-MARKER-{uuid.uuid4().hex[:8]}"
    uid = uuid.uuid4().hex[:8]
    model = f"note341-qfull-{uid}"
    engine = await rl._start(rl._make_engine(model, slow_s=0.8))
    engine_port = engine.port
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_server(admin_id, engine_port, name=f"note341-q-{uid}",
                                            max_concurrent=1)
        body = {"model": model, "messages": [{"role": "user", "content": secret},
                                             {"role": "assistant", "content": "echo " + secret}]}
        with rl._settings(queue_global_depth=0):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                # The prompt-shaped body is sent by the arriving request on purpose: the assertion below is
                # that no part of it lands in the new column, and that is only true of a request that had it.
                async def _arrive() -> httpx.Response:
                    return await client.post("/v1/chat/completions",
                                             headers={"Authorization": f"Bearer {key}"}, json=body)

                first = asyncio.create_task(rl._chat(client, key, model))
                # The precondition is a **slot that is actually held**: `queue_full` is the answer a request
                # gets when it arrives with no free slot and no queue room, so a second arrival sent on a
                # timer measures how fast this machine was, not what the router decides (#226's rule, and
                # #547's measurement of what the timer costs). Poll the live scheduler until the one slot is
                # occupied, then arrive.
                await wait_scheduler(server_id, lambda s: s.active == 1,
                                     message=f"server {server_id} holding its one slot")
                second = asyncio.create_task(_arrive())
                r1, r2 = await asyncio.gather(first, second)
        assert (r1.status_code, r2.status_code) == (200, 503), (r1.text, r2.text)
        assert r2.json()["error"]["code"] == "queue_full"

        await flush_logs()
        async with get_session_factory()() as session:
            rows = (await session.exec(
                select(RequestLog).where(RequestLog.model_requested == model)
            )).all()
        refusal = next(r for r in rows if r.server_id is None)
        served = next(r for r in rows if r.server_id is not None)
        assert refusal.error_class == "queue_full"
        # Only the queue, and no other reason mixed in: nothing was ruled out before admission.
        assert refusal.admission_note == f"{server_id}:queue_full"
        assert [r for r in rows if r.server_id is not None and r.status == 200]
        assert served.admission_note is None  # a served request excluded nothing
        # #294's redaction rules apply to a new column like any other: prompt text never lands here.
        values = " ".join(str(getattr(refusal, name)) for name in RequestLog.model_fields)
        assert secret not in values
    finally:
        await rl._shutdown(engine, router)


async def test_a_queue_timeout_note_names_the_machine_the_wait_ran_out_on():
    """The 504 the queue answers is the row #338's storm was made of, and this fleet's live pass
    produced exactly this shape. #133 keeps `server_id` NULL on it, so the note is the only place
    that says *which* machine the wait ran out on — the difference between "the fleet is full" and
    "one machine is at its cap", which is what decides whether the fix is more capacity or a retry."""
    uid = uuid.uuid4().hex[:8]
    model = f"note341-qto-{uid}"
    engine = await rl._start(rl._make_engine(model, slow_s=1.2))
    engine_port = engine.port
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_server(admin_id, engine_port, name=f"note341-qto-{uid}",
                                            max_concurrent=1)
        with rl._settings(queue_wait_timeout_s=0.4):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                first = asyncio.create_task(rl._chat(client, key, model))
                # 0.4 s of queue patience is shorter than the 1.2 s the engine is holding the slot for, so
                # the wait is guaranteed to run out — but only once the slot **is** held. The 0.15 s the rig
                # used to sleep is a guess about machine speed (#226, #547): when it is short the second
                # request walks into a free slot, gets served, and the 504 below is measuring nothing.
                await wait_scheduler(server_id, lambda s: s.active == 1,
                                     message=f"server {server_id} holding its only slot")
                refused = await rl._chat(client, key, model)
                assert refused.status_code == 504, refused.text
                assert refused.json()["error"]["code"] == "queue_timeout"
                served = await first
                assert served.status_code == 200, served.text

        await flush_logs()
        async with get_session_factory()() as session:
            rows = (await session.exec(
                select(RequestLog).where(RequestLog.model_requested == model)
            )).all()
        refusal = next(r for r in rows if r.server_id is None)
        assert refusal.error_class == "queue_timeout"
        assert refusal.queue_wait_ms is not None and refusal.queue_wait_ms >= 350
        # The machine it waited on is named; the served row keeps no note.
        assert refusal.admission_note == f"{server_id}:{QUEUE_TIMEOUT}"
        assert next(r for r in rows if r.server_id is not None).admission_note is None
    finally:
        await rl._shutdown(engine, router)


async def test_a_machine_that_died_mid_wait_is_named_as_server_offline():
    """The queue's other terminal reason: the engine vanished while this request waited for a slot.
    The class says a waiter had nowhere to go; the note says which machine went nowhere, without
    charging it a failure row (#133 keeps the two separate — failure statistics count engine
    attempts, not admissions)."""
    uid = uuid.uuid4().hex[:8]
    model = f"note341-dead-{uid}"
    engine = await rl._start(rl._make_engine(model, slow_s=0.8))
    engine_port = engine.port
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_server(admin_id, engine_port, name=f"note341-dead-{uid}",
                                            max_concurrent=1)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            first = asyncio.create_task(rl._chat(client, key, model))
            # "Dies mid-queue" is two states, and the test needs both before it can break the engine: the
            # slot taken, and a waiter standing in the queue behind it. Sleeps were the rig's guess at that
            # pair (#226, #547); the scheduler's own counters are the fact, so the failure is applied when
            # the queue actually has someone in it.
            await wait_scheduler(server_id, lambda s: s.active == 1,
                                 message=f"server {server_id} holding its one slot")
            waiter = asyncio.create_task(rl._chat(client, key, model))
            await wait_scheduler(server_id, lambda s: s.queued == 1,
                                 message=f"a waiter queued behind the slot on server {server_id}")
            scheduler_registry.fail_server(server_id, ConnectionError())  # dies mid-queue
            served, refused = await first, await waiter
        assert (served.status_code, refused.status_code) == (200, 503), (served.text, refused.text)
        assert refused.json()["error"]["code"] == "server_offline"

        await flush_logs()
        async with get_session_factory()() as session:
            rows = (await session.exec(
                select(RequestLog).where(RequestLog.model_requested == model)
            )).all()
        refusal = next(r for r in rows if r.server_id is None)
        assert refusal.admission_note == f"{server_id}:{SERVER_OFFLINE}"
    finally:
        await rl._shutdown(engine, router)


async def test_a_warming_refusal_names_the_machine_the_caller_should_wait_on():
    """#103's refusal promises a load in progress, and `Retry-After` already promises *when* — what
    it never said, and what the operator cannot infer from a null-server row, is *which* machine is
    still loading. The gate skipped that candidate before its slot, so the note is the only record."""
    uid = uuid.uuid4().hex[:8]
    model = f"note341-warm-{uid}"
    # A wedged engine: the warm-up probe reaches it and fails, so the gate holds the candidate out.
    engine = await rl._start(rl._make_engine(model, always_500=True))
    engine_port = engine.port
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_server(admin_id, engine_port, name=f"note341-warm-{uid}",
                                            single_model_mode=True)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            resp = await rl._chat(client, key, model)
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"]["code"] == "model_warming"

        rows = await rl._log_rows(model)
        refusal = next(r for r in rows if r.server_id is None)
        assert refusal.error_class == "model_warming"
        assert refusal.admission_note == f"{server_id}:{WARMING}"
        # The gate's own probe attempt is a server-attributed row, and it carries no note: it is an
        # attempt that reached the engine, not an admission that excluded a host (#341 rule 4).
        probe = next(r for r in rows if r.error_class == "warm_probe_failed")
        assert probe.admission_note is None
    finally:
        await rl._shutdown(engine, router)


async def test_a_host_ruled_out_by_a_remembered_gap_reaches_a_note_only_via_a_refusal_that_outscores_404():
    """#233's live memory skips a candidate before its slot, so its engine is never asked. When that
    host was the only candidate the answer is the 404 `endpoint_not_supported`, and #133 writes no row
    for a 404 — so `gap_memory` cannot appear on live traffic at all, at any load, on any fleet. It is
    the structural case, not a gap in the sampling.

    Reaching the ledger therefore needs an admission that outranks the 404, and the walk has one: the
    warm gate's 503 (#103), which is written just below. So this pairs a host the router knows has no
    such route with one the gate is holding out, and the row's note names both. The 404 leg is run
    here too, for the half of this that is a fact about the column rather than about the row: it is the
    reason the assertion below has to look the way it does."""
    uid = uuid.uuid4().hex[:8]
    model = f"note341-gap-{uid}"
    only_gap_host = f"note341-gap2-{uid}"
    # A healthy engine that must never be asked: the remembered gap rules its host out at the walk.
    gap_engine = await rl._start(rl._make_engine(model))
    engine_port = gap_engine.port
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        gap_id = await rl._create_server(admin_id, engine_port, name=f"note341-gap-{uid}")
        wedged = await rl._start(rl._make_engine(model, always_500=True))
        wedge_port = wedged.port
        warming_id = await rl._create_server(admin_id, wedge_port, name=f"note341-wedge-{uid}",
                                             single_model_mode=True)
        route_gaps.note(gap_id, "/v1/chat/completions")

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            resp = await rl._chat(client, key, model)
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"]["code"] == "model_warming"

        rows = await rl._log_rows(model)
        refusal = next(r for r in rows if r.server_id is None)
        assert refusal.error_class == "model_warming"
        # Both machines, in render order: the gap outranks the gate, and neither is blamed for the
        # other's reason. Ordering is what makes an identical admission group as one.
        assert refusal.admission_note == f"{gap_id}:{GAP_MEMORY} {warming_id}:{WARMING}"
        # The gap host was never asked. An attempt row there would mean a round trip it did not make.
        assert not [r for r in rows if r.server_id == gap_id], rl._shape(rows)

        # The 404 leg: the same host, a model nothing else advertises, no gate to outrank the 404.
        async with get_session_factory()() as session:
            session.add(ServerModel(server_id=gap_id, model_id=only_gap_host))
            await session.commit()
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            resp = await rl._chat(client, key, only_gap_host)
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "endpoint_not_supported"
        # #133: this admission excluded a host and wrote nothing. Which is why the note above had to
        # be reached through a 503, and why no live read can ever show `gap_memory` on its own.
        assert await rl._log_rows(only_gap_host) == []
    finally:
        await rl._shutdown(gap_engine, wedged, router)


async def test_a_load_the_engine_failed_is_named_on_the_refusal_that_never_asks_again():
    """#312's memory, asserted where the skip happens rather than where it is written.

    The first request is the one that learns the load fails: the engine takes longer to answer than
    the warm probe will wait, which is a failed load and not a busy engine (#181's split), so the
    memory is earned by the path rather than seeded by the test. The second request is what the memory
    is for: its candidate is skipped before the slot, so it answers `model_load_failed` — a different
    class, a different note, and no second probe. The two rows are the ledger's record of one machine
    that could not bring a model up, told apart only by the reason the note carries."""
    uid = uuid.uuid4().hex[:8]
    model = f"note341-loadfail-{uid}"
    # Slow enough that the probe gives up on it: on an opaque engine this probe *is* the load.
    engine = await rl._start(rl._make_engine(model, slow_s=2.0))
    engine_port = engine.port
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_server(admin_id, engine_port, name=f"note341-lf-{uid}",
                                            single_model_mode=True)
        with rl._settings(warm_probe_timeout_s=0.3, warm_instant_failure_ms=50,
                          warm_cooldown_s=60.0):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                first = await rl._chat(client, key, model)
                assert first.status_code == 503, first.text
                assert first.json()["error"]["code"] == "model_warming"  # it paid the probe
                assert warmth.load_failed(server_id, model)  # the memory the skip below reads

                second = await rl._chat(client, key, model)
                assert second.status_code == 503, second.text
                assert second.json()["error"]["code"] == "model_load_failed"
                assert int(second.headers["retry-after"]) >= 1  # the rest of the window, not a floor

        by_class = {r.error_class: r.admission_note for r in await rl._log_rows(model)
                    if r.server_id is None}
        assert by_class == {
            "model_warming": f"{server_id}:{WARMING}",  # the refusal that asked the engine
            "model_load_failed": f"{server_id}:{LOAD_FAILED}",  # the one that remembered not to
        }
    finally:
        await rl._shutdown(engine, router)


async def test_a_denied_realtime_handshake_notes_the_parked_machine():
    """The socket path writes the same null-server refusal row (#215 counts a realtime turn as a
    streamed turn), so it needs the note too: a client denied an upgrade with `model_unavailable`
    otherwise leaves the operator the same mute row #338 could only count. The handshake builds its
    own trace, and the note is rendered from that trace rather than from anything the turn would do."""
    uid = uuid.uuid4().hex[:8]
    model = f"note341-ws-{uid}"
    router = await rl._start(router_app)
    router_port = router.port
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_unavailable_server(admin_id, f"note341-ws-{uid}", model)
        status, err, _headers = await rl._denial(router_port, model, key)
        assert status == 503 and err["code"] == "model_unavailable"
    finally:
        await rl._shutdown(router)

    rows = await rl._log_rows(model)
    refusals = [r for r in rows if r.server_id is None]
    assert len(refusals) == 1, rl._shape(rows)
    assert refusals[0].error_class == "model_unavailable"
    assert refusals[0].streamed is True
    assert refusals[0].admission_note == f"{server_id}:offline"


# --------------------------------------------------------------------------- the reader surfaces
def test_refusals_group_by_note_so_an_identical_admission_collapses():
    """#338 wanted an aggregate and could not build one: thousands of refusals whose mechanism was
    invisible. The note is part of the group key, so identical admissions collapse and different
    ones do not — and a row from before #341 stays its own group rather than joining a new one."""
    tag = uuid.uuid4().hex[:6]
    model = f"note341-agg-{tag}"
    note = f"7:{QUEUE_FULL}"

    async def _seed() -> dict:
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(
                User.username == ADMIN_USER
            ))).first()
            assert admin is not None
            since = utcnow() - timedelta(minutes=5)
            session.add_all([
                RequestLog(ts=since, model_requested=model, user_id=admin.id, status=503,
                           error_class="queue_full", admission_note=note),
                RequestLog(ts=since, model_requested=model, user_id=admin.id, status=503,
                           error_class="queue_full", admission_note=note),
                RequestLog(ts=since, model_requested=model, user_id=admin.id, status=503,
                           error_class="queue_full", admission_note=f"9:{QUEUE_FULL}"),
                RequestLog(ts=since, model_requested=model, user_id=admin.id, status=503,
                           error_class="model_unavailable"),  # history: no note recorded
            ])
            await session.commit()
            return {"since": since, "user_id": admin.id}

    seed = asyncio.run(_seed())

    async def _go() -> None:
        async with get_session_factory()() as session:
            rows = await analytics.refusals_by_model(
                session, since=seed["since"], user_id=seed["user_id"]
            )
            mine = [r for r in rows if r["model"] == model]
            by_note = {r["admission_note"]: r["count"] for r in mine}
            assert by_note == {note: 2, f"9:{QUEUE_FULL}": 1, None: 1}
            assert sum(r["count"] for r in mine) == 4  # grouping splits, never drops

            listed = await analytics.recent_requests(
                session, since=seed["since"], user_id=seed["user_id"], limit=50, errors_only=True
            )
            assert {r["admission_note"] for r in listed if r["model"] == model} == {
                note, f"9:{QUEUE_FULL}", None
            }

    asyncio.run(_go())
