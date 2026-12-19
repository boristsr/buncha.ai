"""#693 commit 2: the sharing-hours builder on the server card, and the clock it writes through.

Ruling 23305 ¶3 is the UI half of the feature: "the UI shows the schedule, and the badges reflect the
current state … outside it shows not-shared, so the badge never claims a sharing that is not active at the
moment it is read". Ruling 24662 ¶1 decides what the form submits: *"an owner sets in their own time, but
then the server converts to UTC to store it"*.

Both are server-side claims, so this file tests the rendered page and the handler, not the browser script:

* the card renders what is stored, and the badge row says what is true **now** (a card whose machine is
  shut to other accounts right now must not wear "shared with all");
* a save stores the same instants the owner meant, whether the browser sent a zone name or only its numeric
  offset — and no clock at all is the documented UTC reading, not a guess;
* the gate that owns #141 sees **UTC** minutes. This is the ordering the whole clock story turns on: an
  administrator editing in their own evening, on somebody else's machine, is widening a schedule if the
  comparison happens before the shift, and it looks like an unchanged field while it does;
* a card that never rendered the builder cannot clear the hours. The handler's replace semantics for every
  field it shows (#660's rule) needs an answer for a page that predates the feature, and "that field was not
  on the form" is a different instruction from "the owner unticked it".

The door itself (`authorized_servers`) and the REST and config surfaces are `tests/test_share_windows.py`;
this file is the page.

Every assertion about a card reads **that card's** markup: the settings database is shared across the run,
so a page-wide `count(...) == 1` would depend on which other tests had already drawn a window.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlmodel import select

import buncha_ai
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, NodeType, Server, ShareScope, User, utcnow
from buncha_ai.share_windows import MAX_WINDOWS, ShareWindow, dump_windows, parse_windows, payloads_of

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"

#: The ruling's own example, in UTC: Monday 09:00 to 17:00.
MON_9_5 = ShareWindow(days=(0,), start=9 * 60, end=17 * 60)
#: A window this instant is certainly outside: yesterday, in Mon=0 order.
YESTERDAY = (datetime.now(UTC).weekday() - 1) % 7
TODAY = datetime.now(UTC).weekday()
NOT_SHARED_NOW = "not shared now"
SYDNEY = "Australia/Sydney"


# --------------------------------------------------------------------------- helpers
def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _ensure_login(client: TestClient) -> None:
    """Sign this client in if it is not already.

    Needed because several tests build a POST body before they look at the page, and an unauthenticated POST
    to this router answers **303 to /login** — the very status a refused save answers with. A helper that
    only fetched a CSRF token would therefore hand a test a passing assertion and an untouched row.

    `follow_redirects=False` is not an optimisation: the client follows redirects by default, so a followed
    sign-in redirect reads as `200` and the login page comes back looking like the Servers page — every
    assertion below would then be reading a sign-in form.
    """
    if client.get("/servers", follow_redirects=False).status_code == 303:
        _login(client)


def _csrf(client: TestClient, path: str = "/servers") -> str:
    _ensure_login(client)
    client.get(path)
    return client.cookies.get("lr_csrf") or ""


def _page(client: TestClient) -> str:
    _ensure_login(client)
    page = client.get("/servers").text
    assert 'class="server-form"' in page, "this is the sign-in page, not the Servers page"
    return page


def _flash(client: TestClient, location: str) -> str:
    """Every flash on the page the redirect landed on, tags stripped — what the operator reads."""
    text = client.get(location).text
    out = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m)).strip()
           for m in re.findall(r'class="flash flash-\w+"[^>]*>(.*?)</div>', text, re.S)]
    return " | ".join(out)


def _seed(name: str, *, owner: str = ADMIN_USER,
          windows: list[ShareWindow] | None = None) -> int:
    """A server on this fleet, optionally with a schedule already drawn on it."""

    async def _go() -> int:
        async with get_session_factory()() as s:
            account = (await s.exec(select(User).where(User.username == owner))).first()
            srv = Server(name=name, owner_id=account.id, engine_url=DEAD_ENGINE,
                         connect_mode=ConnectMode.direct, max_concurrent=4,
                         node_type=NodeType.auto, share_scope=ShareScope.all,
                         share_windows_json=dump_windows(windows or []))
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _make_account(username: str) -> None:
    """A second account, so an administrator is provably editing somebody else's machine."""

    async def _go() -> None:
        async with get_session_factory()() as s:
            if (await s.exec(select(User).where(User.username == username))).first():
                return
            s.add(User(username=username, password_hash="x", is_admin=False, created_at=utcnow()))
            await s.commit()

    asyncio.run(_go())


def _stored(server_id: int) -> list[ShareWindow]:
    async def _go() -> list[ShareWindow]:
        async with get_session_factory()() as s:
            return parse_windows((await s.get(Server, server_id)).share_windows_json)

    return asyncio.run(_go())


def _card(html: str, server_id: int) -> str:
    """One server card's markup, anchored on its settings form.

    Same anchor `tests/test_server_authority.py` uses: the id appears elsewhere on the page, the form
    action does not.
    """
    i = html.index(f'action="/servers/{server_id}" class="server-form"')
    start = html.rindex('class="card server-card server-row"', 0, i)
    end = html.find('class="card server-card server-row"', i)
    return html[start:end if end != -1 else len(html)]


def _body(name: str, csrf: str, **over) -> dict:
    """What the card's own form submits, plus whatever a test is asserting on.

    `share_hours_form` is in the base set because that is what a rendered card sends; the tests that remove
    it are testing the page that predates the feature. `engine_url` is blank because a blank means
    "unchanged" to this handler, which keeps these tests off the engine-URL rules.
    """
    fields = {"name": name, "display_name": "", "engine_url": "", "max_concurrent": "4",
              "node_type": "auto", "share_scope": "all", "model_access_mode": "blocklist",
              "share_hours_form": "1", "csrf_token": csrf}
    fields.update({k: v for k, v in over.items() if v is not None})
    return fields


def _hours(on: bool = True, **rows) -> dict:
    """A form body carrying one window: `days=(0,)`, `start="09:00"`, `end="17:00"`, optional clock.

    The day ticks are a **repeated** key, so its value is a list — `httpx` encodes one entry per element,
    which is what a browser does with seven checkboxes of one name.
    """
    out: dict = {"share_hours_on": "1"} if on else {}
    days = rows.get("days", ())
    if days:
        out["share_window_day"] = [f"{rows.get('row', 0)}:{day}" for day in days]
    for key in ("start", "end"):
        if rows.get(key) is not None:
            out[f"share_window_{key}"] = rows[key]
    if rows.get("tz"):
        out["share_window_tz"] = rows["tz"]
    if rows.get("offset") is not None:
        out["share_window_offset"] = str(rows["offset"])
    return out


def _save(client: TestClient, server_id: int, name: str, **over):
    return client.post(f"/servers/{server_id}", data=_body(name, _csrf(client), **over),
                       follow_redirects=False)


def _post_hours(client: TestClient, server_id: int, name: str, **rows):
    """A Save whose sharing rows are the only thing being asserted on."""
    return _save(client, server_id, name, **_hours(**rows))


def _sydney_offset() -> int:
    """The offset `shift_to_utc` resolves today — the rule is "the offset now", not "+10:00"."""
    return int(ZoneInfo(SYDNEY).utcoffset(datetime.now(UTC)).total_seconds() // 60)


# --------------------------------------------------------------------------- the card
def test_a_closed_schedule_wears_not_shared_now_and_an_open_one_wears_its_scope():
    """Ruling 23305 ¶3, both sides, on one page: a scope badge must not outlive the window that grants it.

    The closed machine is shared `all` — the widest scope there is — so any scope badge left standing on it
    would be the claim the ruling forbids. The open card is the control that keeps this from being an
    assertion that the string simply never renders.
    """
    open_id = _seed("hours-open", windows=[ShareWindow(days=tuple(range(7)), start=0, end=0)])
    closed_id = _seed("hours-closed", windows=[ShareWindow(days=(YESTERDAY,), start=9 * 60, end=17 * 60)])

    with TestClient(app) as client:
        page = _page(client)
        closed, opened = _card(page, closed_id), _card(page, open_id)

    assert NOT_SHARED_NOW in closed, "a machine shut to other accounts right now"
    assert "shared with all" not in closed, "the badge may not claim a sharing the clock has closed"
    assert "shared with all" in opened, "the open card keeps the badge its scope earned"
    assert NOT_SHARED_NOW not in opened


def test_the_builder_renders_the_stored_window_and_marks_its_times_as_stored_utc():
    """The no-JavaScript answer: the card shows the stored UTC hours, ticked as stored.

    `data-hours-utc` is what `share-schedule.js` rewrites, so its presence is the whole of the promise that
    the form works before any script runs — and the visible `value` is the stored time, not a placeholder.
    """
    server_id = _seed("hours-shown", windows=[ShareWindow(days=(0, 2, 4), start=22 * 60, end=2 * 60)])
    with TestClient(app) as client:
        card = _card(_page(client), server_id)

    assert 'name="share_hours_form" value="1"' in card
    assert 'name="share_hours_on" value="1" checked' in card
    assert 'value="0:0"' in card and 'value="0:2"' in card and 'value="0:4"' in card
    assert 'value="22:00"' in card and 'data-hours-utc="22:00"' in card
    assert 'value="02:00"' in card and 'data-hours-utc="02:00"' in card
    assert "Add another window" in card
    assert card.count('name="share_window_day"') == 14, "the window's seven ticks plus the spare row's"


def test_a_server_with_no_schedule_is_not_offered_one():
    """The deploy must be invisible: an unscheduled card has the box **unchecked** and one spare row.

    Not a cosmetic promise. `[]` means shared around the clock, so a card that rendered a checked box with
    no windows would show an owner a schedule that does not exist — and the same layout with a window drawn
    is the one place an owner could tick a machine into an outage they did not mean.
    """
    server_id = _seed("hours-none")
    with TestClient(app) as client:
        card = _card(_page(client), server_id)

    assert 'name="share_hours_on" value="1" checked' not in card
    assert NOT_SHARED_NOW not in card
    assert card.count('class="share-hour-row"') == 1, "the spare row for the next window, and nothing more"


# --------------------------------------------------------------------------- the save
def test_the_owner_s_clock_is_honoured_and_the_stored_window_is_the_same_instant_in_utc():
    """Ruling 24662 ¶1 on the write path: typed in Sydney, stored in UTC, same minute either way."""
    offset = _sydney_offset()
    server_id = _seed("hours-sydney")

    with TestClient(app) as client:
        assert _post_hours(client, server_id, "hours-sydney", days=(TODAY,), start="09:00",
                           end="17:00", tz=SYDNEY).status_code == 303

    stored = _stored(server_id)
    assert len(stored) == 1
    assert stored[0].start == (9 * 60 - offset) % (24 * 60)
    assert stored[0].end == (17 * 60 - offset) % (24 * 60)


def test_an_unresolvable_zone_name_falls_back_to_the_offset_the_browser_sent():
    """The fallback that stops a saved schedule sliding: a name this router's tz database lacks.

    Without the numeric offset the only honest reading of an unknown name is UTC — which stores the
    wall-clock times as UTC and moves the owner's hours by the difference the moment the page is rendered
    again. A schedule that quietly drifts is the failure #693 exists to avoid, so the browser sends both and
    the server takes the second when it cannot read the first.
    """
    server_id = _seed("hours-fallback")
    with TestClient(app) as client:
        assert _post_hours(client, server_id, "hours-fallback", days=(TODAY,), start="09:00",
                           end="17:00", tz="Mars/Olympus_Mons", offset=660).status_code == 303

    stored = _stored(server_id)
    assert stored[0].start == (9 * 60 - 660) % (24 * 60)
    assert stored[0].end == (17 * 60 - 660) % (24 * 60)


def test_an_empty_zone_name_falls_back_to_the_offset_too():
    """A browser that reports an empty zone is the same case as one that reports a name it cannot read.

    `Intl` can hand back `""`, and the handler must not treat that as a verdict about UTC while the numeric
    offset sent beside it says otherwise.
    """
    server_id = _seed("hours-emptyzone")
    with TestClient(app) as client:
        assert _post_hours(client, server_id, "hours-emptyzone", days=(0,), start="09:00",
                           end="17:00", tz="", offset=-120).status_code == 303
    # 09:00 on a clock two hours west of UTC is 11:00 UTC: the offset is how far east the browser is, and
    # going home from a local time means subtracting it.
    assert _stored(server_id) == [ShareWindow(days=(0,), start=11 * 60, end=19 * 60)]


def test_no_clock_at_all_means_the_times_are_utc_and_stay_that_way():
    """The no-JavaScript form: no zone, no offset, and the stored window is exactly what was typed."""
    server_id = _seed("hours-nozone")
    with TestClient(app) as client:
        assert _post_hours(client, server_id, "hours-nozone", days=(0,), start="09:00",
                           end="17:00").status_code == 303
    assert _stored(server_id) == [MON_9_5]


def test_an_absurd_offset_is_ignored_rather_than_applied():
    """A form that claims a 40-hour clock is a broken form, not a clock. Better UTC than a wild shift."""
    server_id = _seed("hours-ridiculous")
    with TestClient(app) as client:
        assert _post_hours(client, server_id, "hours-ridiculous", days=(0,), start="09:00",
                           end="17:00", tz="Mars/Olympus_Mons", offset=2400).status_code == 303
    assert _stored(server_id) == [MON_9_5]


def test_turning_the_hours_off_clears_the_schedule():
    """The checkbox is the instruction. Unchecked with the builder rendered is `[]`, not silence.

    This is the half the marker buys: an unchecked box on a card that rendered the builder says *no
    schedule*, which shares every minute the deleted windows held closed.
    """
    server_id = _seed("hours-off", windows=[MON_9_5])
    with TestClient(app) as client:
        assert _save(client, server_id, "hours-off", **_hours(on=False)).status_code == 303
    assert _stored(server_id) == []


def test_a_card_that_never_rendered_the_builder_leaves_the_hours_alone():
    """A page open across the deploy must not retire a schedule it never showed.

    Without `share_hours_form` the handler cannot tell "the owner unticked it" from "this form predates the
    field", and #660's quiet success is exactly the shape of that mistake: a successful-looking Save, and a
    fleet sharing at the wrong hours. The marker is why the same handler can keep replace semantics for
    everything it does render.
    """
    server_id = _seed("hours-stale", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        stale = _body("hours-stale", _csrf(client))
        stale.pop("share_hours_form")
        assert client.post(f"/servers/{server_id}", data=stale, follow_redirects=False).status_code == 303
    assert _stored(server_id) == [MON_9_5]

    # And the same card with the marker and the box off does clear it: the marker is the distinction, not
    # an excuse to ignore the field.
    with TestClient(app) as client:
        assert _save(client, server_id, "hours-stale", **_hours(on=False)).status_code == 303
    assert _stored(server_id) == []


# --------------------------------------------------------------------------- refusals
def test_a_window_with_days_but_no_time_is_refused_and_writes_nothing():
    """Dropping an unreadable row is the one thing a sharing form may not do.

    A schedule that loses a window in transit is a machine that stops sharing hours its owner believes are
    open, so the row is refused with the parser's own sentence and the server's current schedule stays.
    """
    server_id = _seed("hours-half", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        # A blank `<input type=time>` submits its name with an empty value, which is what an owner who
        # never finished the row actually sends.
        r = _post_hours(client, server_id, "hours-half", days=(1,), start="09:00", end="")
        assert r.status_code == 303
        assert "no start and end time" in _flash(client, r.headers["location"])
    assert _stored(server_id) == [MON_9_5]

    with TestClient(app) as client:
        _login(client)
        r = _post_hours(client, server_id, "hours-half", days=(1,), start="10pm", end="02:00")
        assert r.status_code == 303
        assert "HH:MM" in _flash(client, r.headers["location"])
    assert _stored(server_id) == [MON_9_5], "a refused save writes nothing, not half a schedule"


def test_the_blank_spare_row_the_card_always_renders_saves_nothing():
    """A real browser submits the spare row too, with both times empty — and that row says nothing.

    This is the difference between a form that works and a form that flashes at every owner on every Save:
    the card renders one empty row so a browser without JavaScript can add a window, so the empty row is in
    the POST of every ordinary save. Refusing it would be the same mistake as dropping a half-filled one, in
    the other direction.
    """
    server_id = _seed("hours-spare", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        body = _body("hours-spare", _csrf(client), share_hours_on="1",
                     share_window_day=["0:0"], share_window_start=["09:00", ""],
                     share_window_end=["17:00", ""])
        r = client.post(f"/servers/{server_id}", data=body, follow_redirects=False)
        assert r.status_code == 303
        assert "Server updated" in _flash(client, r.headers["location"])
    assert _stored(server_id) == [MON_9_5]


def test_more_windows_than_the_cap_is_refused_rather_than_truncated():
    """The cap is 35 windows; a 36th is refused in a sentence, not quietly dropped.

    A schedule that arrived with 40 rows and stored 35 would share hours its owner can no longer see on the
    page, which is the same failure as dropping a half-filled row.
    """
    server_id = _seed("hours-many")
    rows = MAX_WINDOWS + 1
    # Every row must hold a legal `HH:MM`: walking the clock naively reaches `24:00` by row 24, and the
    # save would then be refused for a malformed time rather than for the cap this test measures.
    with TestClient(app) as client:
        _login(client)
        body = _body("hours-many", _csrf(client), share_hours_on="1",
                     share_window_day=[f"{i}:{i % 7}" for i in range(rows)],
                     share_window_start=[f"{(i * 3) % 24:02d}:00" for i in range(rows)],
                     share_window_end=[f"{((i * 3) % 24 + 1) % 24:02d}:00" for i in range(rows)])
        r = client.post(f"/servers/{server_id}", data=body, follow_redirects=False)
        assert r.status_code == 303
        assert "at most" in _flash(client, r.headers["location"])
    assert _stored(server_id) == []


def test_a_malformed_day_value_is_refused_rather_than_ignored():
    """A hand-built form cannot smuggle a day outside 0–6, nor a row prefix the builder never renders."""
    server_id = _seed("hours-tamper", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        body = _body("hours-tamper", _csrf(client), share_hours_on="1",
                     share_window_day=["0:9"], share_window_start="09:00", share_window_end="17:00")
        assert client.post(f"/servers/{server_id}", data=body, follow_redirects=False).status_code == 303
        assert "malformed" in _flash(client, "/servers")
    assert _stored(server_id) == [MON_9_5]


def test_mismatched_time_lists_are_refused():
    """A form with two starts and one end is a broken form; guessing which row is which is not a repair."""
    server_id = _seed("hours-skew", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        body = _body("hours-skew", _csrf(client), share_hours_on="1",
                     share_window_day=["0:0", "1:1"], share_window_start=["09:00", "10:00"],
                     share_window_end=["17:00"])
        assert client.post(f"/servers/{server_id}", data=body, follow_redirects=False).status_code == 303
        assert "incomplete" in _flash(client, "/servers")
    assert _stored(server_id) == [MON_9_5]


# --------------------------------------------------------------------------- #141 through the form
def test_an_admin_may_cut_hours_from_another_account_s_schedule_through_the_card():
    """#141's narrowing rule, on the page: an hour can be taken away, and that is all."""
    _make_account("hours-owner")
    server_id = _seed("hours-foreign", owner="hours-owner", windows=[MON_9_5])
    with TestClient(app) as client:
        assert _post_hours(client, server_id, "hours-foreign", days=(0,), start="10:00",
                           end="16:00").status_code == 303
    assert _stored(server_id) == [ShareWindow(days=(0,), start=10 * 60, end=16 * 60)]


def test_an_admin_may_not_add_hours_to_another_account_s_schedule_through_the_card():
    """The same form, refused: the minutes it would share were not already shared.

    A comparison of window *lists* would not settle this — one day of 09:00–17:00 replaced by another day of
    the same length is neither bigger nor smaller. The minute test is the ruling's, and it is what this
    asserts: Tuesday 09:00–17:00 was never in a Monday-only schedule.
    """
    _make_account("hours-owner")
    server_id = _seed("hours-foreign-widen", owner="hours-owner", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        r = _post_hours(client, server_id, "hours-foreign-widen", days=(1,), start="09:00", end="17:00")
        assert r.status_code == 303
        assert "sharing schedule" in _flash(client, r.headers["location"])
    assert _stored(server_id) == [MON_9_5]


def test_an_admin_cannot_draw_a_first_schedule_on_somebody_elses_server():
    """Ruling 24662 ¶2's parenthetical on the card: a server with no schedule has nothing to narrow.

    The minute test on its own lets this through — an empty schedule shares the whole week, so a first
    window reads as a cut — and that reading contradicted the same ruling's own sentence until #693's
    review caught it. The control is the owner drawing the same window on their own machine, which is the
    act the ruling reserves: that one lands.
    """
    _make_account("hours-owner")
    server_id = _seed("hours-foreign-first", owner="hours-owner")
    with TestClient(app) as client:
        _login(client)
        r = _post_hours(client, server_id, "hours-foreign-first", days=(0,), start="09:00", end="17:00")
        assert r.status_code == 303
        flash = _flash(client, r.headers["location"])
        assert "only its owner" in flash, flash
    assert _stored(server_id) == [], "a refused first window must not reach the row"

    own_id = _seed("hours-own-first")
    with TestClient(app) as client:
        assert _post_hours(client, own_id, "hours-own-first", days=(0,), start="09:00",
                           end="17:00").status_code == 303
    assert _stored(own_id) == [MON_9_5], "the owner still owns their own schedule"


def test_the_narrowing_gate_compares_utc_minutes_and_not_the_admin_s_wall_clock():
    """The ordering the clock story turns on.

    An administrator edits somebody else's Monday 09:00–17:00 **UTC** schedule from a UTC+10 browser and
    submits "Monday 09:00 to 17:00" — the same characters, and a different week: shifted to UTC those are
    Sunday 23:00 to Monday 07:00, hours the schedule never shared. If the gate saw the wall-clock minutes it
    would compare Monday with itself and land, so the shift happens first. The control is the same form with
    no clock at all: read as UTC it *is* the current schedule, and an echoed field is not an edit.
    """
    _make_account("hours-owner")
    server_id = _seed("hours-ordering", owner="hours-owner", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        r = _post_hours(client, server_id, "hours-ordering", days=(0,), start="09:00", end="17:00",
                        tz=SYDNEY, offset=_sydney_offset())
        assert r.status_code == 303
        assert "sharing schedule" in _flash(client, r.headers["location"])
    assert _stored(server_id) == [MON_9_5], "a widened schedule must not reach the row"

    with TestClient(app) as client:
        assert _post_hours(client, server_id, "hours-ordering", days=(0,), start="09:00",
                           end="17:00").status_code == 303
    assert _stored(server_id) == [MON_9_5]


def test_a_foreign_payload_without_the_builder_marker_cannot_clear_somebody_s_hours():
    """The two rules compose: an absent field is not a proposal, even when the caller could have written it.

    An administrator cannot widen a foreign schedule through a form they did not render, and equally cannot
    clear one by omitting the marker — the scope and grant list still go through #141's check either way.
    """
    _make_account("hours-owner")
    server_id = _seed("hours-foreign-stale", owner="hours-owner", windows=[MON_9_5])
    with TestClient(app) as client:
        _login(client)
        stale = _body("hours-foreign-stale", _csrf(client))
        stale.pop("share_hours_form")
        assert client.post(f"/servers/{server_id}", data=stale, follow_redirects=False).status_code == 303
    assert _stored(server_id) == [MON_9_5]
    assert payloads_of(dump_windows(_stored(server_id))) == payloads_of(dump_windows([MON_9_5]))


# --------------------------------------------------------------------------- the script and its cost
def test_the_script_is_a_file_and_the_card_carries_no_inline_script():
    """CSP: `script-src 'self'`. The builder's behaviour has to ship as a static file, not page markup."""
    static = pathlib.Path(buncha_ai.__file__).parent / "static"
    body = (static / "share-schedule.js").read_text(encoding="utf-8")
    server_id = _seed("hours-script")
    with TestClient(app) as client:
        page = _page(client)
    card = _card(page, server_id)

    # The script tag is page-level (one include for every card), so it is not inside a card's markup.
    assert page.count('<script src="/static/share-schedule.js">') == 1
    assert "<script>" not in card
    for hook in ("data-share-hours", "data-hour-row", "data-hours-add", "data-hours-rows",
                 "data-hours-utc", "share_window_tz", "share_window_offset"):
        assert hook in body, hook
