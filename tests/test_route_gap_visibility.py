"""#924: a route-gap mark leaves a trace, and the memory it leaves behind reads back per server.

#233 made the gap memory cheap by making the *skip* silent: a candidate known to lack the route is passed
over before its slot is taken, so it writes no ledger row, no queue time and no log line. The cost of that
design surfaced on 2026-12-20, when one lied-200 answer from a mid-reload engine made this router skip a
healthy machine for one hour and forty-nine minutes while the outage read as an idle server. Nothing in the
log said why, because only the mark knew anything, and the mark said nothing either; the clear side had
been logging since #234.

So these tests hold three small promises: `note_gap` writes exactly one info line per mark, naming the
answer that caused it and who asked (#340's server-named case is the one that cost the blackout);
`note_route_answered` writes one line when a remembered gap ends and none when the request merely confirms
what was already known; and `GET /admin/api/v1/servers/{id}/route-gaps` answers "what is this router
refusing to send this machine, and what has it stopped believing?" without reading deployed code.

The cross-account shape of the new route (owner 200, stranger 404) is driven by the #674 sweep in
`tests/cross_account_sweep.py`, like every other id-addressed route; this file is about what the answer
contains.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

import buncha_ai
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ShareScope, User
from buncha_ai.proxy.route_gaps import (
    GAP_ENDPOINT,
    GAP_ERROR_BODY,
    GAP_FORGOT_REFRESH,
    GAP_NEVER_TRIED,
    GAP_ROUTE_ANSWERED,
    note_gap,
    note_route_answered,
    route_gaps,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
SPEECH = "/v1/audio/speech"
EMBEDDINGS = "/v1/embeddings"


@pytest.fixture(autouse=True)
def _clean_memory() -> Iterator[None]:
    """The memory is process-wide, so a mark from one test cannot describe another's server."""
    route_gaps.clear()
    yield
    route_gaps.clear()


def _marks(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "route_gap_noted"]


def _ends(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "route_gap_answered"]


async def _create_server_row() -> tuple[int, str]:
    """A server row owned by the bootstrap admin, never probed, so the memory is all there is to show."""
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        server = Server(
            owner_id=admin.id, name=f"gap-view-{uuid.uuid4().hex[:6]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1",
            share_scope=ShareScope.owner,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        name, server_id = server.name, server.id
    assert server_id is not None
    return int(server_id), name


def _new_server() -> tuple[int, str]:
    return asyncio.run(_create_server_row())


def _admin_client() -> TestClient:
    client = TestClient(app)
    client.get("/login")
    response = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return client


# --------------------------------------------------------------------------- the log line
def test_marking_a_gap_logs_which_answer_it_was_and_who_asked():
    """The mark is the only moment this fact is visible, so the line has to carry the whole story.

    `error_class` tells a 404-shaped answer from a lied-200 (#231) — on 2026-12-20 both were possible, and
    only one of them meant the machine was in trouble — and `caller_named` marks out #340's case, where
    the client chose this machine, so nothing prevented the request that made the mark.
    """
    with capture_logs() as logs:
        note_gap(4242, SPEECH, error_class=GAP_ERROR_BODY, caller_named=True)

    marked = _marks(logs)
    assert len(marked) == 1, marked
    assert marked[0]["log_level"] == "info"
    assert marked[0]["server_id"] == 4242
    assert marked[0]["path"] == SPEECH
    assert marked[0]["error_class"] == GAP_ERROR_BODY
    assert marked[0]["caller_named"] is True
    assert marked[0]["gap_reason"] == GAP_NEVER_TRIED


def test_the_reason_in_the_line_is_the_state_before_the_mark():
    """#234 Part 2's ordering, now the function's job rather than each call site's.

    A line and a row that say why the router *asked* have to describe the moment it decided to ask. Read
    after the write, every mark would report `known` — the router blaming its own memory for a gap the
    engine had just reported, which is the misreading these lines exist to prevent.
    """
    route_gaps.route_answered(4242, SPEECH)  # the route was there the last time it was asked
    with capture_logs() as logs:
        reason = note_gap(4242, SPEECH, error_class=GAP_ENDPOINT, caller_named=False)

    assert reason == GAP_ROUTE_ANSWERED
    assert _marks(logs)[0]["gap_reason"] == GAP_ROUTE_ANSWERED
    assert route_gaps.paths(4242) == [SPEECH]  # and the write itself happened


def test_a_mark_on_a_pair_that_answered_again_is_still_one_line():
    """One line per mark, not per pair: a route that comes and goes is the incident worth seeing.

    Traffic cannot re-mark a pair that is already being skipped, so a second line means something moved in
    between — which is why info is the right level here and why this is no log-spam risk.
    """
    with capture_logs() as first:
        note_gap(4242, SPEECH, error_class=GAP_ENDPOINT, caller_named=False)
    route_gaps.route_answered(4242, SPEECH)
    with capture_logs() as second:
        note_gap(4242, SPEECH, error_class=GAP_ENDPOINT, caller_named=False)

    assert len(_marks(first)) == len(_marks(second)) == 1
    assert _marks(second)[0]["gap_reason"] == GAP_ROUTE_ANSWERED


def test_the_dispatch_path_has_no_way_to_mark_or_clear_a_gap_silently():
    """A second writer would reintroduce the bug this ticket is about, so the bare writes are fenced.

    `RouteGapTable.note` and `RouteGapTable.route_answered` stay public — a test that only needs the
    memory filled or emptied calls them, and a table should not know about the log. That is exactly why
    nothing else may reach for them: every change a request can trigger goes through `note_gap` or
    `note_route_answered`, or the change is invisible again.
    """
    package = pathlib.Path(buncha_ai.__file__).parent
    calls = ("route_gaps.note(", "route_gaps.route_answered(")
    silent = [
        f"{path.relative_to(package.parent)}: {call}" for path in sorted(package.rglob("*.py"))
        if path.name != "route_gaps.py"
        for call in calls if call in path.read_text()
    ]
    assert silent == [], f"changes the gap memory without logging it: {silent}"


def test_a_route_answering_again_ends_the_skip_in_one_line_and_only_then():
    """The other half of the pair: the log shows the machine coming back, not just going dark.

    `route_answered` runs on every request an engine answers about its route, so a line per call would
    bury the log in traffic and none of it would be news. One line belongs to the only version of the
    event that changes what the router does — there *was* a gap being skipped, and now there is not.
    """
    with capture_logs() as logs:
        note_gap(4242, SPEECH, error_class=GAP_ENDPOINT, caller_named=False)
        assert _ends(logs) == []  # marking is not the same event as answering

    with capture_logs() as logs:
        note_route_answered(4242, SPEECH)
    assert [(one["server_id"], one["path"]) for one in _ends(logs)] == [(4242, SPEECH)]
    assert route_gaps.paths(4242) == []
    assert route_gaps.forgotten_paths(4242) == {SPEECH: GAP_ROUTE_ANSWERED}

    with capture_logs() as logs:  # the ordinary request: nothing was remembered, so nothing is said
        note_route_answered(4242, SPEECH)
        note_route_answered(4243, EMBEDDINGS)
    assert _ends(logs) == []


# ------------------------------------------------------------------ the memory, read back
def test_remembered_ages_oldest_first_and_forgotten_keeps_its_reason():
    """The two lists the admin view prints, straight from the table's own clocks.

    Ages are monotonic seconds, so they are passed in rather than waited for: what matters is that the
    oldest mark sorts first, and that "how long has this stood?" is answerable at all — which #233 makes
    impossible by any other means now that nothing expires.
    """
    note_gap(4242, SPEECH, error_class=GAP_ENDPOINT, caller_named=False, now=100.0)
    note_gap(4242, EMBEDDINGS, error_class=GAP_ENDPOINT, caller_named=False, now=130.0)

    assert route_gaps.remembered(4242, now=160.0) == [(SPEECH, 60.0), (EMBEDDINGS, 30.0)]

    assert route_gaps.forget(4242, reason=GAP_FORGOT_REFRESH) == 2
    assert route_gaps.remembered(4242) == []
    assert route_gaps.forgotten_paths(4242) == {SPEECH: GAP_FORGOT_REFRESH,
                                                EMBEDDINGS: GAP_FORGOT_REFRESH}


def test_the_admin_route_shows_what_is_being_skipped_and_what_was_forgotten():
    """The incident, readable from a page an operator already has credentials for."""
    server_id, name = _new_server()
    client = _admin_client()

    body = client.get(f"/admin/api/v1/servers/{server_id}/route-gaps").json()
    assert body == {"server_id": server_id, "name": name, "gaps": [], "forgotten": []}

    note_gap(server_id, SPEECH, error_class=GAP_ERROR_BODY, caller_named=True)
    route_gaps.route_answered(server_id, EMBEDDINGS)

    body = client.get(f"/admin/api/v1/servers/{server_id}/route-gaps").json()
    assert [gap["path"] for gap in body["gaps"]] == [SPEECH]
    assert body["gaps"][0]["age_s"] >= 0
    assert body["forgotten"] == [{"path": EMBEDDINGS, "reason": GAP_ROUTE_ANSWERED}]


def test_a_memory_this_process_never_had_reports_empty_not_unknown():
    """A restart forgets the gaps *and* the reasons, so "nothing" must never read as "not tracked".

    #234 Part 2's `never_tried` is the ledger's word for this; the route's word is two empty lists, so an
    operator can tell "this router has asked this machine about everything" apart from a surface that
    cannot answer at all.
    """
    server_id, _ = _new_server()
    client = _admin_client()

    body = client.get(f"/admin/api/v1/servers/{server_id}/route-gaps").json()
    assert body["gaps"] == [] and body["forgotten"] == []
    assert route_gaps.why_unknown(server_id, SPEECH) == GAP_NEVER_TRIED
