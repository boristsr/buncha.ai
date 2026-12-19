"""Scheduled sharing hours (#693): *when* a server is shared, not only to whom.

Ruling 23305 (option A) chose the shape — "a simple weekly schedule, one or more windows per weekday,
evaluated at admission", cron refused — and ruling 24662 settled the four holes it left: the owner
states a window in their own clock and the router stores UTC; an admin editing another account's
schedule may narrow it, where narrowing means every minute the new schedule shares was already shared;
an out-of-window refusal reuses `not_shared`; and the schedule round-trips through the config document
under that same subset rule.

Three levels, because the ruling touches three:

* **the arithmetic** (`share_windows`) is pure, so it is tested at fixed instants — a window that is
  open at 08:59 and shut at 17:00 *is* the feature, and naming the instant is honest here because the
  function takes it as an argument.
* **the door** (`authorized_servers`) is tested against the **real clock**, with windows built around
  this minute, because its claim is about now: a machine that is not shared at this instant is neither
  a candidate nor in the listing. Nothing is monkeypatched — a schedule pinned to a fake clock would
  pass while the shipped door read the wall clock and shared everything.
* **the write surfaces** (REST, config document) are tested for #141's minute test and for the round
  trip, since a document people replay is where a widening schedule would otherwise arrive quietly.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal, anonymous_principal
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, KeyPriority, Server, ServerUser, ShareScope, User
from buncha_ai.proxy.eligibility import NOT_SHARED, AdmissionTrace, authorized_servers
from buncha_ai.share_windows import (
    ShareWindow,
    WindowError,
    describe,
    dump_windows,
    has_no_schedule,
    json_from_payload,
    mask_of,
    narrowing_ok,
    parse_window_payloads,
    parse_windows,
    payloads_of,
    shared_now,
    shift_to_utc,
    windows_payload_ok,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"

#: The ruling's own example, and the wrap it asked the builder to allow.
BUSINESS = ShareWindow(days=(0, 1, 2, 3, 4), start=9 * 60, end=17 * 60)
NIGHT = ShareWindow(days=(1,), start=22 * 60, end=2 * 60)


@pytest.fixture(autouse=True)
def _ensure_schema():
    """Start the app once per test so create_all + the bootstrap admin exist before direct DB use."""
    with TestClient(app):
        yield


# --------------------------------------------------------------------------- the arithmetic
def test_a_weekday_window_is_open_inside_it_and_closed_outside_it():
    """The ruling's own example, minute by minute: shared 09:00–17:00 Mon–Fri, and not at 17:00."""
    raw = dump_windows([BUSINESS])
    # 2026-12-15 is a Tuesday; 2026-12-12 a Saturday; 2026-12-13 a Sunday.
    assert shared_now(raw, datetime(2026, 12, 15, 9, 0, tzinfo=UTC)), "start is inclusive"
    assert shared_now(raw, datetime(2026, 12, 15, 16, 59, tzinfo=UTC))
    assert not shared_now(raw, datetime(2026, 12, 15, 17, 0, tzinfo=UTC)), "end is exclusive"
    assert not shared_now(raw, datetime(2026, 12, 15, 8, 59, tzinfo=UTC))
    assert not shared_now(raw, datetime(2026, 12, 12, 10, 0, tzinfo=UTC)), "Saturday is not on the list"
    assert not shared_now(raw, datetime(2026, 12, 13, 10, 0, tzinfo=UTC)), "nor is Sunday"


def test_a_window_that_wraps_past_midnight_belongs_to_both_days_it_crosses():
    """`end <= start` wraps (ruling: the builder decides, and "20:00–02:00 nights" must be storable).

    The wrap is not cosmetic. Reading `end <= start` as an empty window would make the nights this
    shape exists for share nothing; reading `start == end` as empty too would make "shared all day"
    unstatable, since `24:00` is not a time a form can hold.
    """
    raw = dump_windows([NIGHT])
    assert shared_now(raw, datetime(2026, 12, 15, 23, 30, tzinfo=UTC)), "Tuesday 23:30 is the window"
    assert shared_now(raw, datetime(2026, 12, 16, 1, 30, tzinfo=UTC)), "and it spills into Wednesday"
    assert not shared_now(raw, datetime(2026, 12, 16, 2, 0, tzinfo=UTC)), "shut at 02:00"
    assert not shared_now(raw, datetime(2026, 12, 14, 23, 30, tzinfo=UTC)), "Monday night was never listed"

    all_day = dump_windows([ShareWindow(days=(2,), start=0, end=0)])
    assert shared_now(all_day, datetime(2026, 12, 16, 0, 0, tzinfo=UTC))
    assert shared_now(all_day, datetime(2026, 12, 16, 23, 59, tzinfo=UTC))
    assert not shared_now(all_day, datetime(2026, 12, 15, 12, 0, tzinfo=UTC)), "Wednesday only"


def test_no_schedule_means_always_shared_and_an_unreadable_blob_does_too():
    """`[]` is "no schedule", not "never" — and a blob that cannot be parsed reads the same way.

    This is the test that stops the feature being a fleet-wide outage on the day it ships: every server
    that has never had a window holds `[]`, so reading that value as *shut* would share nothing
    anywhere. The corrupt-blob half is #66's rule for an unattributable value (keep the plainer
    behaviour): the alternative is that a column nobody can parse locks a fleet out of its own sharing,
    and an admin page that cannot agree with the door is worse than either reading.
    """
    for blank in (None, "", "   ", "[]", "[ ]"):
        assert shared_now(blank, datetime(2026, 12, 12, 3, 0, tzinfo=UTC)), blank
    for broken in ("not json", '{"days": 3}', "null", "[42]", "[", "0"):
        assert shared_now(broken, datetime(2026, 12, 12, 3, 0, tzinfo=UTC)), broken
    # The same reading on the other side of the door: an unreadable blob's minutes are "everything", so
    # any schedule written over it is a narrowing and #141 has nothing to refuse. The alternative — a
    # corrupt column that blocks every admin edit — would turn a data fault into an unmanageable server.
    assert narrowing_ok("[", "[]")
    assert narrowing_ok("[", dump_windows([BUSINESS]))
    assert payloads_of("[") == []


def test_a_first_schedule_on_a_server_that_had_none_is_widening():
    """The one place the gate reads `[]` as *nothing shared*, and the door still reads it as everything.

    Ruling 24662 ¶2 puts a schedule under #141 with a minute test, then closes the gap that test would
    otherwise leave: *"Anything that adds shared time — including the first window on a server that had
    none — is widening and answers 403."* Read purely as minutes, a first window on a server whose empty
    column means "always shared" cuts hours out and would land. So `narrowing_ok` asks the ruled question
    first — no schedule, nothing to narrow — and only then compares minutes, with both sides read the way
    the door reads them. That keeps #693's reading 1 true (an empty column cannot shut a deployed fleet's
    sharing), keeps an empty-to-empty edit a no-op rather than a refusal, and keeps clearing somebody's
    schedule the widening it has always been.
    """
    biz = dump_windows([BUSINESS])
    at = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)  # a Monday, outside BUSINESS hours
    for none in (None, "", "   ", "[]", "null"):
        assert has_no_schedule(none), none
        assert not narrowing_ok(none, biz), f"a first schedule on {none!r} is widening"
        assert narrowing_ok(none, "[]"), "proposing no schedule where there is none is a no-op"
        assert narrowing_ok(none, none)
        # The door's reading is untouched — this is the line that keeps #693's reading 1 true: adding the
        # column must not turn a fleet's sharing off, so an empty schedule is shared right now.
        assert shared_now(none, at), none
    # An unreadable blob is a data fault rather than "no schedule": #66 reads it as shared at both doors,
    # so a corrupt column costs its operator protection but never costs an admin the ability to repair it.
    assert not has_no_schedule("[")
    assert narrowing_ok("[", biz)
    # And the new side keeps the door's reading, so the gate cannot be walked through backwards.
    assert not narrowing_ok(biz, "[]"), "clearing a schedule still shares the minutes it shut"


def test_two_windows_that_overlap_share_the_union_of_their_minutes():
    """The minute-mask representation is what makes the overlapping windows the ruling allows free."""
    split = dump_windows([
        ShareWindow(days=(0,), start=9 * 60, end=12 * 60),
        ShareWindow(days=(0,), start=11 * 60, end=17 * 60),
    ])
    whole = dump_windows([ShareWindow(days=(0,), start=9 * 60, end=17 * 60)])
    assert mask_of(parse_windows(split)) == mask_of(parse_windows(whole))
    for hour in (9, 11, 12, 16):
        at = datetime(2026, 12, 14, hour, 30, tzinfo=UTC)  # a Monday
        assert shared_now(split, at) == shared_now(whole, at), hour


def test_narrowing_is_judged_on_minutes_and_not_on_window_lists():
    """Ruling 24662 ¶2: the new schedule may share no minute the old one did not.

    The split pair is the case a list comparison gets wrong: `{Mon 09–12, Mon 11–14}` shares through
    14:00, so `Mon 09–15` widens even though its single window "looks like" windows already there.
    Clearing a schedule is widening, because no schedule shares every minute including those the deleted
    windows held shut. A **first** schedule on a server that had none is widening too — the ruling's
    parenthetical, asserted in :func:`test_a_first_schedule_on_a_server_that_had_none_is_widening`
    because it needs the two readings of `[]` compared side by side, not slipped into this table.
    """
    biz = dump_windows([BUSINESS])
    shorter = dump_windows([ShareWindow(days=(0, 1, 2, 3, 4), start=10 * 60, end=16 * 60)])
    longer = dump_windows([ShareWindow(days=(0, 1, 2, 3, 4), start=9 * 60, end=18 * 60)])
    assert narrowing_ok(biz, biz), "an echoed schedule is not a widening"
    assert narrowing_ok(biz, shorter), "an hour cut off each end is exactly the narrowing #141 is for"
    assert not narrowing_ok(biz, longer), "an added hour is not"
    assert not narrowing_ok(biz, "[]"), "clearing a schedule shares everything it had shut"
    assert not narrowing_ok("[]", biz), "a first window is widening — ruling 24662 ¶2's parenthetical"
    assert not narrowing_ok(
        dump_windows([ShareWindow(days=(0,), start=9 * 60, end=12 * 60),
                      ShareWindow(days=(0,), start=11 * 60, end=14 * 60)]),
        dump_windows([ShareWindow(days=(0,), start=9 * 60, end=15 * 60)]),
    ), "the pair shares to 14:00, so 09–15 adds an hour"


def test_a_window_stated_in_the_owner_clock_is_stored_as_the_same_instants_in_utc():
    """Ruling 24662 ¶1: the owner states local, the router stores UTC.

    Sydney is UTC+11 in December, so "Mon 09:00 Sydney" is Sunday 22:00 UTC — the weekday label has to
    move with the minute, or every Australian morning lands a day late. The consequence the ruling
    accepted, and that `share_windows`' docstring states rather than hides, is that the stored interval
    is then fixed: a zone that moves its clock keeps the interval and drifts against the wall clock.
    """
    sydney = dump_windows(shift_to_utc(
        [BUSINESS], "Australia/Sydney", at=datetime(2026, 12, 15, 10, 0, tzinfo=UTC)))
    assert shared_now(sydney, datetime(2026, 12, 14, 22, 30, tzinfo=UTC)), "Mon 09:30 Sydney"
    assert not shared_now(sydney, datetime(2026, 12, 14, 21, 30, tzinfo=UTC)), "Mon 08:30 Sydney"
    assert shared_now(sydney, datetime(2026, 12, 15, 5, 0, tzinfo=UTC)), "Mon 16:00 Sydney"
    assert not shared_now(sydney, datetime(2026, 12, 15, 6, 30, tzinfo=UTC)), "Mon 17:30 Sydney"
    # A browser that will not say where it is means UTC, and a save is never refused because somebody
    # hid their clock settings.
    assert dump_windows(shift_to_utc([BUSINESS], None)) == dump_windows([BUSINESS])
    assert dump_windows(shift_to_utc([BUSINESS], "Mars/Olympus")) == dump_windows([BUSINESS])


def test_an_unstorable_schedule_is_refused_with_a_sentence_that_names_the_mistake():
    """One parser for every surface, so its refusals are the product's wording and not three dialects."""
    for bad, needle in (
        ([{"days": [], "start": "09:00", "end": "17:00"}], "at least one day"),
        ([{"days": [7], "start": "09:00", "end": "17:00"}], r"0 \(Monday\) to 6 \(Sunday\)"),
        ([{"days": [0], "start": "25:00", "end": "17:00"}], "24-hour"),
        ([{"days": [0], "start": "9am", "end": "17:00"}], "24-hour"),
        ([{"start": "09:00", "end": "17:00"}], "at least one day"),
        ({"days": [0]}, "must be a list"),
    ):
        with pytest.raises(WindowError, match=needle):
            parse_window_payloads(bad)
        assert not windows_payload_ok(bad), needle
    too_many = [{"days": [d], "start": "01:00", "end": "02:00"} for d in range(7)] * 6
    with pytest.raises(WindowError, match="at most"):
        parse_window_payloads(too_many)
    assert windows_payload_ok(too_many[:5])


def test_a_schedule_is_described_in_words_an_owner_can_read_off_their_own_card():
    """The badge's tooltip and the audit line are the same sentence, so neither invents a format."""
    assert describe(dump_windows([BUSINESS])) == "Mon-Fri 09:00-17:00 UTC"
    assert describe(dump_windows([NIGHT])) == "Tue 22:00-02:00 UTC"
    assert describe(dump_windows([ShareWindow(days=(5, 6), start=0, end=0)])) == "Sat-Sun all day UTC"
    assert describe(dump_windows([ShareWindow(days=(2,), start=540, end=540)])).endswith("all day UTC")
    assert "no schedule" in describe("[]")
    assert "no schedule" in describe(None)


def test_the_stored_form_round_trips_without_losing_a_wrap():
    """What a surface stores is what the door reads: payloads → blob → payloads, unchanged."""
    for windows in ([BUSINESS], [NIGHT], [BUSINESS, NIGHT]):
        raw = json_from_payload([w.to_payload() for w in windows])
        assert payloads_of(raw) == sorted(
            [w.to_payload() for w in windows], key=lambda p: (p["days"][0], p["start"], p["end"])
        ), windows
    # A minute-count spelling on the wire is the same window (this router's config documents have
    # carried both spellings for a time of day), and a repeated day is one day.
    assert payloads_of(json_from_payload([{"days": [1, 1, 2], "start": 540, "end": "17:00"}])) == [
        {"days": [1, 2], "start": "09:00", "end": "17:00"}
    ]


def test_the_audit_line_names_the_schedule_it_changed():
    """The history card is where an owner finds out somebody moved their hours, so it has to read as hours.

    `server_authority.describe` writes that line from the pre-write snapshot, so the snapshot has to
    carry the schedule for the comparison to exist at all — asserted through a real row rather than a
    hand-written dict, which would have passed while `snapshot()` still omitted the column.
    """
    from buncha_ai.admin.server_authority import ServerChanges, snapshot
    from buncha_ai.admin.server_authority import describe as describe_change

    owner = _make_user(f"sxaudit{uuid.uuid4().hex[:6]}")
    biz = dump_windows([BUSINESS])
    sid = _seed_server(owner, biz)

    async def _before() -> dict:
        async with get_session_factory()() as s:
            return await snapshot(s, await s.get(Server, sid))

    before = asyncio.run(_before())
    assert before["share_windows_json"] == biz, "the snapshot carries the schedule it compares against"

    shorter = dump_windows([ShareWindow(days=(0, 1, 2, 3, 4), start=10 * 60, end=16 * 60)])
    line = describe_change(before, ServerChanges(share_windows_json=shorter))
    assert any(c.startswith("sharing schedule ")
               and "Mon-Fri 09:00-17:00 UTC" in c
               and "Mon-Fri 10:00-16:00 UTC" in c for c in line), line
    # An echoed schedule is not an edit (#243's precedent), so it must not leave a line behind.
    assert not any("sharing schedule" in c
                   for c in describe_change(before, ServerChanges(share_windows_json=biz)))


# --------------------------------------------------------------------------- the door
def _open_today() -> str:
    """A weekly window that is open at this instant: the whole of today, UTC (`start == end` is 24 h).

    Stated as a whole weekday rather than as "now ± an hour" on purpose. A window built from the minute
    is either a wrap or an out-of-range time depending on when the suite runs — 23:30 asks for `24:30`,
    which is not a time and lands back here as *no schedule* (the corrupt-blob reading), so the test
    would pass for the wrong reason at one end of the day and fail at the other. The minute-level edges
    are covered by the arithmetic tests above, at named instants.
    """
    return dump_windows([ShareWindow(days=(datetime.now(UTC).weekday(),), start=0, end=0)])


def _shut_today() -> str:
    """A weekly window this instant falls outside of, whatever minute it is.

    The whole of a weekday that is not today: shut at every minute of the week except two days the
    caller's clock is not in. Nothing is monkeypatched — the schedule under test is one the shipped
    `shared_now` reads as closed at the moment it is asked.
    """
    other = (datetime.now(UTC).weekday() + 2) % 7
    return dump_windows([ShareWindow(days=(other,), start=0, end=0)])


def _make_user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            u = User(username=username, password_hash="x", is_admin=False, is_active=True)
            s.add(u)
            await s.commit()
            await s.refresh(u)
            return u.id

    return asyncio.run(_go())


def _seed_server(owner_id: int, windows: str, *, scope: ShareScope = ShareScope.all,
                 grantee_id: int | None = None) -> int:
    """A live-in-scope server with `windows`, and a grant row when a caller needs one.

    The grant exists so a test cannot pass on the grant path by accident: the caller is already inside
    the envelope, and the only thing between them and the machine is the clock.
    """
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(
                owner_id=owner_id, name=f"S{uuid.uuid4().hex[:10]}", connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=scope, share_windows_json=windows,
            )
            s.add(srv)
            await s.commit()
            if grantee_id is not None:
                s.add(ServerUser(server_id=srv.id, user_id=grantee_id))
            await s.commit()
            return srv.id

    return asyncio.run(_go())


def _authorized_as(principal: KeyPrincipal, trace: AdmissionTrace | None = None) -> list[int]:
    async def _go() -> list[int]:
        async with get_session_factory()() as s:
            return [srv.id for srv in await authorized_servers(s, principal, trace=trace)]

    return asyncio.run(_go())


def _authorized(user_id: int, trace: AdmissionTrace | None = None) -> list[int]:
    return _authorized_as(KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                       privacy_mode=False, is_admin=False), trace)


def _authorized_keyless(trace: AdmissionTrace | None = None) -> list[int]:
    """What a keyless request (#208) may use: the anonymous principal, with no account to ask."""
    return _authorized_as(anonymous_principal("203.0.113.7"), trace)


def test_a_shared_server_is_a_candidate_inside_its_window_and_not_outside_it():
    """The door's half of #693, on the real clock, because "right now" is the whole question.

    Two servers, one open at this minute and one shut, both shared with the caller. Only the open one
    is a candidate, and the shut one's exclusion is the door's existing `not_shared`: ruling 24662 ¶3
    refused a new code, which also means a listing cannot leak that a window exists at all.
    """
    owner = _make_user(f"sxowner{uuid.uuid4().hex[:6]}")
    caller = _make_user(f"sxcallr{uuid.uuid4().hex[:6]}")
    open_id = _seed_server(owner, _open_today(), grantee_id=caller)
    shut_id = _seed_server(owner, _shut_today(), grantee_id=caller)

    trace = AdmissionTrace()
    ids = _authorized(caller, trace)
    assert open_id in ids, "a window that is open right now must not hide the machine"
    assert shut_id not in ids, "a window that is shut right now must not be offered"
    # The trace is the other half of the claim: the shut machine is excluded exactly once and by the
    # scope's own code, and the open one is not excluded at all (so nothing here hints at a schedule).
    assert [(sid, code) for sid, code in trace.entries if sid in {open_id, shut_id}] == [
        (shut_id, NOT_SHARED)
    ]


def test_a_keyless_caller_is_bound_by_the_schedule_because_it_owns_nothing():
    """#208's keyless tier is another account for this purpose: a closed window closes it too.

    The exemption in `authorized_servers` is written as *a named account owning this row* rather than as
    a bare `server.owner_id != principal.user_id`. `Server.owner_id` is non-nullable today, so the two
    readings agree on every row this database can hold; the explicit `user_id is not None` is what keeps
    the ruling true if a row without an owner ever appears (a nested-router import, a future server
    source), because a keyless principal carries `user_id = None` and an id comparison would then read
    equal and wave it through. What this test pins is the behaviour the ruling asks for, stated for the
    tier where an id comparison is least able to decide it.

    The second half — the same machine inside its window is offered keylessly — is what makes this the
    clock's refusal rather than the anonymous tier's confinement to `share_scope == all`.
    """
    owner = _make_user(f"sxowner{uuid.uuid4().hex[:6]}")
    shut_id = _seed_server(owner, _shut_today(), scope=ShareScope.all)
    trace = AdmissionTrace()
    assert shut_id not in _authorized_keyless(trace)
    assert (shut_id, NOT_SHARED) in trace.entries

    open_id = _seed_server(owner, _open_today(), scope=ShareScope.all)
    assert open_id in _authorized_keyless(), "an open window still shares with a keyless caller"


def test_the_owner_routes_to_their_own_machine_whatever_its_schedule_says():
    """A schedule says when *other* accounts may use a machine; an owner shut out at 18:00 is a bug."""
    owner = _make_user(f"sxowner{uuid.uuid4().hex[:6]}")
    shut_id = _seed_server(owner, _shut_today(), scope=ShareScope.owner)
    assert shut_id in _authorized(owner)


def test_a_server_with_no_schedule_is_untouched_by_the_feature():
    """The deployment test: every row written before this column exists holds `[]` and routes as before."""
    owner = _make_user(f"sxowner{uuid.uuid4().hex[:6]}")
    caller = _make_user(f"sxcallr{uuid.uuid4().hex[:6]}")
    plain = _seed_server(owner, "[]", grantee_id=caller)
    assert plain in _authorized(caller)


# --------------------------------------------------------------------------- REST
def _login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _payload() -> dict:
    return {"name": f"Sched{uuid.uuid4().hex[:6]}", "connect_mode": "tunnel", "share_scope": "all"}


def test_the_api_takes_a_schedule_and_reports_whether_it_is_open_now():
    """Create with a schedule, read it back, and see the door's own answer beside it."""
    with TestClient(app) as c:
        _login(c)
        payload = _payload()
        payload["share_windows"] = [{"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00"}]
        created = c.post("/admin/api/v1/servers", json=payload)
        assert created.status_code == 201, created.text
        row = created.json()
        assert row["share_windows"] == payload["share_windows"]
        assert row["share_windows_now"] is shared_now(dump_windows([BUSINESS]))

        edited = c.patch(f"/admin/api/v1/servers/{row['id']}", json={
            "share_windows": [{"days": [5, 6], "start": "00:00", "end": "00:00"}]})
        assert edited.status_code == 200, edited.text
        assert edited.json()["share_windows"] == [{"days": [5, 6], "start": "00:00", "end": "00:00"}]
        assert edited.json()["share_windows_now"] is shared_now(
            dump_windows([ShareWindow(days=(5, 6), start=0, end=0)])
        )

        # An absent field is not a proposal, checked while a schedule is actually stored: an edit of
        # `display_name` that quietly cleared the windows would be the worst possible failure of this
        # field, because it opens the machine to everyone its scope reaches.
        untouched = c.patch(f"/admin/api/v1/servers/{row['id']}", json={"max_concurrent": 2})
        assert untouched.status_code == 200, untouched.text
        assert untouched.json()["share_windows"] == [{"days": [5, 6], "start": "00:00", "end": "00:00"}]

        cleared = c.patch(f"/admin/api/v1/servers/{row['id']}", json={"share_windows": []})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["share_windows"] == []
        assert cleared.json()["share_windows_now"] is True


def test_a_window_that_cannot_be_parsed_is_refused_with_the_parser_s_sentence():
    """A schedule that is silently dropped is the worst answer available: restriction asked, wide open stored.

    So the failure has to be loud, on the surface it was written on, and name what is wrong — the same
    sentences `share_windows` raises for the config door and the settings form.
    """
    with TestClient(app) as c:
        _login(c)
        bad = _payload()
        bad["share_windows"] = [{"days": [0], "start": "9am", "end": "17:00"}]
        created = c.post("/admin/api/v1/servers", json=bad)
        assert created.status_code == 422, created.text
        assert "24-hour" in created.text

        row = c.post("/admin/api/v1/servers", json=_payload()).json()
        patched = c.patch(f"/admin/api/v1/servers/{row['id']}",
                          json={"share_windows": [{"days": [], "start": "09:00", "end": "17:00"}]})
        assert patched.status_code == 422, patched.text
        assert "at least one day" in patched.text
        again = c.get(f"/admin/api/v1/servers/{row['id']}").json()
        assert again["share_windows"] == [], "a refused edit stores nothing at all"


def test_an_admin_may_cut_an_hour_from_someone_else_s_window_and_may_not_add_one():
    """#141 extended to minutes (ruling 24662 ¶2), on the REST door an administrator actually uses."""
    with TestClient(app) as c:
        _login(c)  # the bootstrap admin is the actor; the servers below belong to somebody else
        c.post("/users", data={"username": "schedbob", "password": "schedbobpassword",
                               "csrf_token": c.cookies.get("lr_csrf")})
    bob = _user_id("schedbob")
    biz = dump_windows([BUSINESS])
    sid = _seed_foreign(bob, biz)

    with TestClient(app) as c:
        _login(c)
        narrower = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_windows": [
            {"days": [0, 1, 2, 3, 4], "start": "10:00", "end": "16:00"}]})
        assert narrower.status_code == 200, narrower.text

        wider = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_windows": [
            {"days": [0, 1, 2, 3, 4], "start": "10:00", "end": "17:00"}]})
        assert wider.status_code == 403, wider.text
        assert "widen" in wider.text.lower()

        cleared = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_windows": []})
        assert cleared.status_code == 403, "no schedule shares every minute the windows held shut"

        row = c.get(f"/admin/api/v1/servers/{sid}").json()
    assert row["share_windows"] == [{"days": [0, 1, 2, 3, 4], "start": "10:00", "end": "16:00"}], (
        "a refused schedule writes nothing"
    )


def _user_id(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == username))).first()
            assert row is not None
            return row.id

    return asyncio.run(_go())


def _seed_foreign(owner_id: int, windows: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=f"For{uuid.uuid4().hex[:8]}",
                         connect_mode=ConnectMode.tunnel, engine_url=DEAD_ENGINE,
                         share_scope=ShareScope.all, share_windows_json=windows)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


# --------------------------------------------------------------------------- config document
def _servers_from_export(c: TestClient) -> list[dict]:
    r = c.get("/admin/api/v1/config?format=json")
    assert r.status_code == 200, r.text
    return r.json().get("servers") or []


def test_the_config_document_carries_the_schedule_and_re_imports_it_unchanged():
    """Ruling 24662 ¶4: the schedule round-trips, or a backup restores a fleet with its hours open.

    Asserted against this router's own export rather than a hand-written document, because the export is
    what an operator replays — and asserted across a wrap (`Tue 22:00–02:00`), since a serialiser that
    normalises a wrap into an empty span is the failure this ruling exists to prevent.
    """
    wrap = [{"days": [1], "start": "22:00", "end": "02:00"}]
    with TestClient(app) as c:
        _login(c)
        payload = _payload()
        payload["share_windows"] = wrap
        name = payload["name"]
        created = c.post("/admin/api/v1/servers", json=payload)
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        other = c.post("/admin/api/v1/servers", json=_payload()).json()

        exported = [s for s in _servers_from_export(c) if s["name"] == name]
        assert exported and exported[0]["share_windows"] == wrap, "the export keeps the wrap"

        # Narrow it, then replay the export: the document wins, minute for minute, and only on the
        # server its own entry names — a fleet restore that reached sideways would move hours an
        # operator never wrote an entry for.
        assert c.patch(f"/admin/api/v1/servers/{sid}",
                       json={"share_windows": [{"days": [1], "start": "23:00", "end": "01:00"}]}
                       ).status_code == 200
        r = c.post("/admin/api/v1/config?format=json",
                   json={"version": 2, "servers": exported}, headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["share_windows"] == wrap
        assert c.get(f"/admin/api/v1/servers/{other['id']}").json()["share_windows"] == []


def test_a_config_entry_widening_a_foreign_schedule_is_skipped_and_named():
    """#141 holds on the document door too: an import may narrow a foreign schedule, never widen it.

    The entry's other fields still apply — the import stays additive (§10.2) — and the skip is a log
    line, the same shape a widening `share_scope` already takes.
    """
    with TestClient(app) as c:
        _login(c)
        c.post("/users", data={"username": "schedcarol", "password": "schedcarolpwd1",
                               "csrf_token": c.cookies.get("lr_csrf")})
    carol = _user_id("schedcarol")
    name = f"Cfg{uuid.uuid4().hex[:6]}"

    async def _seed() -> None:
        async with get_session_factory()() as s:
            s.add(Server(owner_id=carol, name=name, connect_mode=ConnectMode.tunnel,
                         engine_url=DEAD_ENGINE, share_scope=ShareScope.all, max_concurrent=8,
                         share_windows_json=dump_windows([BUSINESS])))
            await s.commit()

    asyncio.run(_seed())
    entry = {"name": name, "connect_mode": "tunnel", "max_concurrent": 3,
             "share_windows": [{"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00"}]}
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/config?format=json", json={"version": 2, "servers": [entry]},
                   headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        row = c.get(f"/admin/api/v1/servers/{_server_id(name)}").json()
    assert row["share_windows"] == payloads_of(dump_windows([BUSINESS])), (
        "the widening hour must not have landed"
    )
    assert row["max_concurrent"] == 3, "and the rest of the entry still applied"

    # The other half of the gate: a document that *cuts* an hour is the narrowing #141 exists for, so
    # it lands, and an operator can manage a foreign fleet with the same export they manage their own.
    entry["share_windows"] = [{"days": [0, 1, 2, 3, 4], "start": "10:00", "end": "16:00"}]
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/config?format=json", json={"version": 2, "servers": [entry]},
                   headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        row = c.get(f"/admin/api/v1/servers/{_server_id(name)}").json()
    assert row["share_windows"] == [{"days": [0, 1, 2, 3, 4], "start": "10:00", "end": "16:00"}]


def test_a_config_document_holding_an_unparsable_window_is_refused_whole():
    """#658's door, learned for this field: a window that cannot parse would import as *no schedule*.

    An empty schedule is the widest thing the field can hold, so dropping an unreadable window in
    silence is a widening nobody asked for — the document is refused before any entry is applied.
    """
    with TestClient(app) as c:
        _login(c)
        good = _payload()
        bad = _payload()
        bad["share_windows"] = [{"days": [0], "start": "09:00", "end": "25:00"}]
        r = c.post("/admin/api/v1/config?format=json",
                   json={"version": 2, "servers": [good, bad]},
                   headers={"Content-Type": "application/json"})
        assert r.status_code == 422, r.text
        assert "share_windows" in r.text
        names = {s["name"] for s in _servers_from_export(c)}
        assert good["name"] not in names, "a refused document must not leave its valid entry behind"


def _server_id(name: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(Server).where(Server.name == name))).first()
            assert row is not None
            return row.id

    return asyncio.run(_go())


def test_the_stored_blob_survives_a_json_round_trip_through_the_column():
    """Cheap insurance that the column holds what the door parses: text in, text out, same minutes."""
    raw = dump_windows([BUSINESS, NIGHT])
    assert json.loads(raw)
    assert mask_of(parse_windows(json.dumps(json.loads(raw)))) == mask_of(parse_windows(raw))
