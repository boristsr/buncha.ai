"""Live dashboard tests (#120).

Covers the per-minute graph series (``minute_series``), the polling payload
(``GET /admin/api/v1/analytics/dashboard``), the server-side SVG builder, and the SSR
dashboard's live tiles / graph / live-updated table cells — including the live realtime
sockets a key is holding open, which is load the scheduler's counters cannot show (#270).
RequestLog rows seeded by other tests stay out of the exact assertions by using fresh users
and servers (the conftest fixture tombstones leftover servers after every test).
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import i18n, models
from buncha_ai.admin.web import _hour_graph_svg
from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, ConnectMode, RequestLog, Server, User, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.proxy.realtime_sessions import reset_live_sessions, session_opened
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- helpers
def _ensure_schema() -> None:
    """Create the test schema (normally the TestClient lifespan does this; the direct
    ``minute_series`` tests below never build the app, so they need it explicitly)."""

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)

    asyncio.run(_go())


def _ensure_admin() -> int:
    """Guarantee the bootstrap admin exists; return its id (owned-row scoping below)."""

    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _ensure_user(username: str, password: str) -> int:
    """Create a regular (non-admin) user directly and return its id."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            user = User(username=username, password_hash=hash_password(password))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    return asyncio.run(_go())


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _login(client: TestClient) -> None:
    _login_as(client, ADMIN_USER, ADMIN_PASS)


def _seed_server(owner_id: int, name: str) -> int:

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1",
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return server.id

    return asyncio.run(_go())


def _seed_key(owner_id: int, name: str) -> int:
    """A client key row, so a live realtime session (#270) has an owner to attribute to."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            key = ClientKey(user_id=owner_id, name=name, key_hash=hash_token(name),
                            key_prefix="sk-lr-test")
            session.add(key)
            await session.commit()
            await session.refresh(key)
            return key.id

    return asyncio.run(_go())


def _seed_logs(rows: list[dict]) -> None:
    """Insert RequestLog rows exactly as given (ts must be explicit for bucket math)."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            for row in rows:
                session.add(RequestLog(**row))
            await session.commit()

    asyncio.run(_go())


def _minute_series(user_id: int | None, minutes: int = 60) -> list[dict]:

    async def _go() -> list[dict]:
        factory = get_session_factory()
        async with factory() as session:
            return await analytics.minute_series(session, minutes=minutes, user_id=user_id)

    return asyncio.run(_go())


def _anchor() -> datetime:
    """A timestamp safely inside the current minute (seeding and querying share it)."""
    return utcnow().replace(second=0, microsecond=0) + timedelta(seconds=1)


def _tile_value(body: str, label: str) -> str:
    """The value rendered in the stat tile labelled `label` (#201 token group). The attribute
    tolerates the id-bearing live tiles (#120, #270), which are the ones dashboard.js refreshes."""
    m = re.search(
        r'<span class="stat-value"[^>]*>([^<]+)</span>\s*<span class="stat-label">' + re.escape(label) + "</span>",
        body,
    )
    assert m, f"stat tile {label!r} not rendered"
    return m.group(1)


# --------------------------------------------------------------------------- minute_series
def test_minute_series_buckets_backfills_and_prunes_out_of_window():
    _ensure_schema()
    uid = _ensure_user(f"series-{uuid.uuid4().hex[:8]}", "pw-series-123")
    sid = _seed_server(uid, "series-owner")
    floor = _anchor().replace(second=0, microsecond=0)
    _seed_logs([
        # current (partial) minute: 200s with latency → avg 200.0
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor + timedelta(seconds=2), "status": 200, "latency_ms": 100.0},
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor + timedelta(seconds=5), "status": 200, "latency_ms": 300.0},
        # 3 minutes back: server error with latency
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor - timedelta(minutes=3), "status": 500, "latency_ms": 900.0,
         "error_class": "upstream_5xx"},
        # 7 minutes back: #125 transport failure — status 0 counts as an error, no latency
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor - timedelta(minutes=7), "status": 0, "error_class": "transport_error"},
        # 61 minutes back: outside the window entirely
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor - timedelta(minutes=61), "status": 200, "latency_ms": 1.0},
    ])

    series = _minute_series(uid)
    by_minute = {b["minute"]: b for b in series}
    assert len(series) == 60
    # Continuous timeline: every minute floored(start)..floored(end), no gaps.
    for i in range(1, 60):
        assert series[i]["minute"] - series[i - 1]["minute"] == timedelta(minutes=1)
    # Exact buckets (looked up by value, so a minute rollover during the test can't flake).
    assert by_minute[floor] == {
        "minute": floor, "count": 2, "errors": 0, "unsupported": 0, "avg_latency_ms": 200.0,
    }
    b3 = by_minute[floor - timedelta(minutes=3)]
    assert b3["count"] == 1 and b3["errors"] == 1 and b3["avg_latency_ms"] == 900.0
    b7 = by_minute[floor - timedelta(minutes=7)]
    assert b7["count"] == 1 and b7["errors"] == 1 and b7["avg_latency_ms"] is None
    # A zero minute sits between the seeded ones (back-filled, not omitted).
    empty = by_minute[floor - timedelta(minutes=2)]
    assert empty == {"minute": floor - timedelta(minutes=2), "count": 0, "errors": 0,
                     "unsupported": 0, "avg_latency_ms": None}
    assert floor - timedelta(minutes=61) not in by_minute
    # The window is exactly the requested number of buckets ending at the current minute.
    assert series[-1]["minute"] >= floor
    assert series[0]["minute"] == series[-1]["minute"] - timedelta(minutes=59)


def test_minute_series_scopes_to_own_requests_and_owned_servers():
    """A viewer sees their own traffic and traffic on servers they own — nothing else."""
    _ensure_schema()
    uid_a = _ensure_user(f"scope-a-{uuid.uuid4().hex[:8]}", "pw-scope-123")
    uid_b = _ensure_user(f"scope-b-{uuid.uuid4().hex[:8]}", "pw-scope-123")
    sid_a = _seed_server(uid_a, "scope-a-srv")
    sid_b = _seed_server(uid_b, "scope-b-srv")
    floor = _anchor().replace(second=0, microsecond=0)
    _seed_logs([
        # A's own request on A's server — invisible to B (B neither made nor owns it).
        {"user_id": uid_a, "server_id": sid_a, "model_requested": "m",
         "ts": floor + timedelta(seconds=2), "status": 200},
        # A's request that landed on B's server — visible to B (server-owner widening).
        {"user_id": uid_a, "server_id": sid_b, "model_requested": "m",
         "ts": floor + timedelta(seconds=3), "status": 404},
    ])

    bucket_b = next(b for b in _minute_series(uid_b) if b["minute"] == floor)
    assert bucket_b["count"] == 1 and bucket_b["errors"] == 1  # only the request on B's server
    # A made both requests, so it sees both; B's server is irrelevant to A's scope.
    assert sum(b["count"] for b in _minute_series(uid_a)) == 2
    assert sum(b["count"] for b in _minute_series(uid_b)) == 1


# --------------------------------------------------------------------------- graph builder
def test_hour_graph_svg_renders_bars_errors_and_latency_line():
    series = [
        {"count": 0, "errors": 0, "unsupported": 0, "avg_latency_ms": None},
        {"count": 4, "errors": 2, "unsupported": 1, "avg_latency_ms": 120.0},
        {"count": 2, "errors": 0, "unsupported": 0, "avg_latency_ms": 60.0},
    ]
    svg = _hour_graph_svg(series)
    assert svg.startswith('<svg viewBox="0 0 600 170"')
    assert svg.count('class="graph-count"') == 2  # the zero minute renders no bar
    assert svg.count('class="graph-error"') == 1  # red slice only where attempts failed
    # #234: a route gap is not a fault, so it gets its own amber slice rather than a share of the
    # red one — and it stays visible on the graph instead of vanishing from it.
    assert svg.count('class="graph-gap"') == 1
    gap = re.search(r'class="graph-gap"[^>]*\sy="([0-9.]+)"', svg)
    err = re.search(r'class="graph-error"[^>]*\sy="([0-9.]+)"', svg)
    assert gap and err
    assert float(gap.group(1)) < float(err.group(1))  # stacked above the red slice, not over it
    assert 'class="graph-latency"' in svg and "polyline" in svg  # >=2 timed minutes → line
    assert "peak 4 req/min" in svg and "latency ≤ 120 ms" in svg
    assert "last 3 min, ending now" in svg
    assert "faults, route gaps" in svg  # the aria says what the three slices are

    single = _hour_graph_svg([{"count": 1, "errors": 1, "unsupported": 0, "avg_latency_ms": 33.0}])
    assert 'class="graph-latency-dot"' in single and "polyline" not in single
    assert 'class="graph-gap"' not in single  # a minute with no gaps draws no gap slice
    assert _hour_graph_svg([]) == ""
    idle = _hour_graph_svg([{"count": 0, "errors": 0, "unsupported": 0, "avg_latency_ms": None}] * 3)
    assert "graph-count" not in idle and "peak 0 req/min" in idle  # scale fallback, no /0


def test_every_minute_gets_a_hover_strip_whose_title_names_the_time_and_the_count():
    """Hovering a bar highlights it and reveals the minute (#120 follow-up).

    The strip is the hover target for a whole minute — full column height, zero minutes included,
    because an empty minute still answers "when, and how much" — and its `title` is the shared
    tooltip's prose (#219): the time first, then how many requests the minute received, then the
    fault / route-gap / latency slices the bar visibly carries.
    """
    base = utcnow().replace(second=0, microsecond=0) - timedelta(minutes=2)
    series = [
        {"minute": base, "count": 0, "errors": 0, "unsupported": 0, "avg_latency_ms": None},
        {"minute": base + timedelta(minutes=1), "count": 3, "errors": 1, "unsupported": 0,
         "avg_latency_ms": 120.0},
        {"minute": base + timedelta(minutes=2), "count": 1, "errors": 0, "unsupported": 1,
         "avg_latency_ms": None},
    ]
    svg = _hour_graph_svg(series)
    strips = re.findall(r'<rect class="graph-hover"[^>]*/>', svg)
    assert len(strips) == 3, "every minute — including the empty one — is a hover target"
    # The time first, then the count: the shape the user asked for, verbatim. The prose is written
    # twice — `data-tip` for the shared tooltip, `title` for a browser that never runs ui.js. The
    # whole time clause is one msgid (`at %(at)s`), so the instant is interpolated inside it rather
    # than glued to a translated preposition.
    assert f'data-tip="at {base.isoformat()}, 0 requests"' in strips[0]
    assert f'title="at {base.isoformat()}, 0 requests"' in strips[0]
    assert f'data-tip="at {(base + timedelta(minutes=1)).isoformat()}, 3 requests, 1 fault, ' \
        f'latency 120 ms"' in strips[1]
    # Singular forms, and a route gap named as its own slice (#234's vocabulary).
    assert '1 request, 1 unsupported route"' in strips[2]
    # Each strip spans its whole slot so the hover target is the minute, not a few pixels of bar.
    for strip in strips:
        assert 'y="0"' in strip and f'width="{600 / 3:.1f}"' in strip


def test_graph_tip_omits_the_time_only_when_the_bucket_carries_no_stamp():
    """A hand-built series (tests, and any caller without `minute`) still gets a usable tooltip."""
    from buncha_ai.admin.web import _graph_tip

    assert _graph_tip(None, {"count": 7, "errors": 0, "unsupported": 0,
                             "avg_latency_ms": None}) == "7 requests"
    assert _graph_tip(None, {"count": 1, "errors": 0, "unsupported": 0,
                             "avg_latency_ms": None}) == "1 request"


# --------------------------------------------------------------------------- the served scripts
def test_both_graph_renderers_draw_the_strips_and_the_shared_tooltip_drives_the_highlight():
    """The hover wiring is pinned in all three files that make it work (#120 follow-up).

    `dashboard.js` redraws the graph from the poll, so it must draw the same strips the server-side
    SVG does — otherwise the first poll would silently delete every hover target. `ui.js` is the
    single tooltip implementation (#219), and its half here is the bookkeeping: a graph strip that
    is open keeps its highlight through the 5 s redraw, and clears it when the tooltip closes.
    """
    with TestClient(app) as c:
        _login(c)
        js = c.get("/static/dashboard.js").text
        assert 'class="graph-hover"' in js, "the polled redraw must keep the hover strips"
        assert '"at "' in js and '" requests"' in js, "the strip's tip must name time and count"
        assert "data-tip" in js and "title" in js, (
            "the prose rides in data-tip for the shared tooltip and title for the no-JS path"
        )

        ui = c.get("/static/ui.js").text
        assert "graph-hover-open" in ui, "the open-strip highlight is ui.js's bookkeeping"


# --------------------------------------------------------------------------- endpoint
def test_minute_series_counts_a_route_gap_as_unsupported_not_as_an_error():
    """#234: an engine's "no such route" answer leaves the fault bucket on its own.

    The dashboard graph draws the two in different colours, so the bucket split is what keeps a
    chat-only host being asked for speech from reading as engine trouble on the live timeline.
    """
    _ensure_schema()
    uid = _ensure_user(f"gap-{uuid.uuid4().hex[:8]}", "pw-gap-123")
    sid = _seed_server(uid, "gap-owner")
    floor = _anchor().replace(second=0, microsecond=0)
    _seed_logs([
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor - timedelta(minutes=4), "status": 404, "latency_ms": 20.0,
         "error_class": "unsupported_endpoint"},
        # #231's second gap class rides the same rule, even though its status is a success.
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor - timedelta(minutes=5), "status": 200, "latency_ms": 30.0,
         "error_class": "unsupported_error_body"},
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor - timedelta(minutes=6), "status": 500, "latency_ms": 700.0,
         "error_class": "upstream_5xx"},
    ])
    by_minute = {b["minute"]: b for b in _minute_series(uid)}
    for offset, want in ((4, 1), (5, 1)):
        b = by_minute[floor - timedelta(minutes=offset)]
        assert (b["count"], b["errors"], b["unsupported"]) == (1, 0, want), offset
    faulted = by_minute[floor - timedelta(minutes=6)]
    assert (faulted["count"], faulted["errors"], faulted["unsupported"]) == (1, 1, 0)


def test_dashboard_endpoint_payload_totals_and_live_state():
    admin_id = _ensure_admin()
    sid = _seed_server(admin_id, "live-dash")
    try:
        async def _prime() -> None:
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(Server, sid)
                sched = scheduler_registry.get(row)
                sched.active = 2
                sched.queued = 3

        asyncio.run(_prime())
        floor = _anchor().replace(second=0, microsecond=0)
        _seed_logs([
            {"user_id": admin_id, "server_id": sid, "model_requested": "m",
             "ts": floor + timedelta(seconds=2), "status": 200, "latency_ms": 150.0},
        ])
        with TestClient(app) as c:
            anon = c.get("/admin/api/v1/analytics/dashboard")
            assert anon.status_code == 401  # auth is required like every admin surface
            _login(c)
            clamp = c.get("/admin/api/v1/analytics/dashboard?minutes=5")
            assert clamp.status_code == 422  # window clamped to 10..360 minutes
            r = c.get("/admin/api/v1/analytics/dashboard")
            assert r.status_code == 200
            data = r.json()
            assert set(data) == {"servers", "totals", "backlog", "realtime", "series"}
            # Only this test's server is active (conftest tombstones leftovers), so the
            # server list and the summed totals can be asserted exactly.
            assert [s["id"] for s in data["servers"]] == [sid]
            mine = data["servers"][0]
            assert mine["active"] == 2 and mine["queued"] == 3  # live scheduler state
            # #763: `yours` is not derived from `active` — `_prime` wrote the counter directly, so no
            # account holds anything here, and the account-scoped figure stays a zero.
            assert data["totals"] == {"active": 2, "queued": 3, "realtime": 0, "yours": 0}
            # #314: `queued` counts machines, the backlog counts waiters per model. Nothing waits
            # here — `_prime` sets the counter without queueing — so the reader reports an empty list
            # rather than inventing a row for a server that has a queue counter only.
            assert data["backlog"] == []
            series = data["series"]
            assert len(series) == 60
            assert all(set(b) == {"minute", "count", "errors", "unsupported",
                                  "avg_latency_ms"} for b in series)
            datetime.fromisoformat(series[0]["minute"])
            datetime.fromisoformat(series[-1]["minute"])
            # The seeded request (ts built on this test's `floor`) must land in the polled
            # series. Admins see every row, so other tests' recent rows may add on top.
            assert any(b["minute"] == floor.isoformat() and b["count"] >= 1 for b in series)
    finally:
        scheduler_registry.drop(sid)


def test_the_poll_answers_in_the_language_of_the_page_that_asked():
    """#537: the payload carries badge *words*, so the API request has to resolve a locale too.

    `status_label`, `status_note` and the disable pair come from the same functions the templates call,
    and those read `i18n.current_locale` — a context var only ``render()`` used to set. On this route it
    kept its default, so a page in another language painted its own words and then had English written
    over them by the first refresh. The assertions compare against the shipped catalog's own entries
    rather than typed-out translations, which is what keeps a guard from quoting last week's flavour.
    """
    degraded_note = ("degraded: the health monitor cannot reach this engine, so it is excluded from"
                     " routing")
    admin_id = _ensure_admin()
    sid = _seed_server(admin_id, "live-words")

    async def _take_out_of_rotation() -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(Server, sid)
            row.status = models.ServerStatus.degraded
            row.enabled = False
            session.add(row)
            await session.commit()

    asyncio.run(_take_out_of_rotation())
    words = i18n.load_catalog(i18n.PSEUDO_LOCALE).singular
    with TestClient(app) as c:
        _login(c)
        plain = c.get("/admin/api/v1/analytics/dashboard").json()["servers"][0]
        assert plain["status"] == "degraded", "the stored enum value is not a word (#115)"
        assert plain["status_label"] == "unreachable"
        assert plain["status_note"] == degraded_note
        assert plain["disable_label"] == "disabled"

        asked = c.get("/admin/api/v1/analytics/dashboard?lang=pir").json()["servers"][0]
        assert asked["status"] == "degraded", "the CSS class and the diagnostic stay English"
        assert asked["status_label"] == words["unreachable"]
        assert asked["status_note"] == words[degraded_note]
        assert asked["disable_label"] == words["disabled"]
        assert asked["status_label"] != "unreachable", "the payload answered the default locale"


# --------------------------------------------------------------------------- SSR page
def test_dashboard_ssr_renders_live_tiles_graph_and_cells():
    admin_id = _ensure_admin()
    sid = _seed_server(admin_id, "ssr-live")
    floor = _anchor().replace(second=0, microsecond=0)
    _seed_logs([
        {"user_id": admin_id, "server_id": sid, "model_requested": "m",
         "ts": floor + timedelta(seconds=2), "status": 200, "latency_ms": 100.0},
        {"user_id": admin_id, "server_id": sid, "model_requested": "m",
         "ts": floor + timedelta(seconds=3), "status": 502, "error_class": "upstream_5xx"},
    ])
    with TestClient(app) as c:
        _login(c)
        body = c.get("/").text
        # Live tiles, the graph element + a real SVG, the enhancement note, and the per-server
        # cell hooks that dashboard.js refreshes.
        assert 'id="live-active-total"' in body and "Requests in flight" in body
        assert 'id="live-queued-total"' in body and "Requests queued" in body
        assert 'id="hour-graph"' in body and "<svg" in body and "graph-error" in body
        assert "peak " in body  # the label row is part of the server-rendered graph
        # The hover strips (#120 follow-up): served in the markup, prose in `data-tip` (the shared
        # tooltip's source) and mirrored in `title` for the no-JS path. The count is not asserted
        # exactly — an admin's graph carries every row in the shared test database — so the shape
        # is: time, count, and the seeded 502's fault named in the same minute's strip.
        assert 'class="graph-hover"' in body
        assert re.search(r'class="graph-hover"[^>]*data-tip="at [^"]+, \d+ requests?, 1 fault[^"]*"', body)
        assert f'id="live-active-{sid}"' in body and f'id="live-status-{sid}"' in body
        assert 'src="/static/dashboard.js"' in body
        # The note promising auto-refresh stays hidden until dashboard.js unhides it —
        # a no-JS visitor is not promised live updates.
        assert '<p class="muted" id="live-note" hidden>' in body
    with TestClient(app) as anon:
        landing = anon.get("/").text
        assert "Requests in flight" not in landing  # anonymous visitors keep the landing page


def test_dashboard_ssr_renders_the_token_group():
    """#201: output and total tokens are rendered next to cached/uncached input.

    Seeded under a fresh non-admin account so the tiles describe only these rows — the
    dashboard scopes a non-admin's summary to their own activity.
    """
    uname = f"tokens-{uuid.uuid4().hex[:8]}"
    uid = _ensure_user(uname, "pw-tokens-123")
    sid = _seed_server(uid, "ssr-tokens")
    floor = _anchor().replace(second=0, microsecond=0)
    _seed_logs([
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor + timedelta(seconds=2), "status": 200, "latency_ms": 100.0,
         "prompt_tokens": 12000, "completion_tokens": 3400, "cached_tokens": 200},
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor + timedelta(seconds=3), "status": 200, "latency_ms": 80.0,
         "prompt_tokens": 8000, "completion_tokens": 600},  # cached not reported (#159 NULL)
    ])
    with TestClient(app) as c:
        _login_as(c, uname, "pw-tokens-123")
        body = c.get("/").text
    for label in ("Input (24h)", "Cached input (24h)", "Uncached input (24h)", "Output (24h)",
                  "Total tokens (24h)"):
        assert label in body
    # #112 separators, and each value paired with its own tile: in 20,000 / cached 200 /
    # uncached 19,800 (the NULL row contributes no cached) / out 4,000 / total 24,000.
    assert _tile_value(body, "Input (24h)") == "20,000"
    assert _tile_value(body, "Cached input (24h)") == "200"
    assert _tile_value(body, "Uncached input (24h)") == "19,800"
    assert _tile_value(body, "Output (24h)") == "4,000"
    assert _tile_value(body, "Total tokens (24h)") == "24,000"
    # The recent-activity table carries the same numbers per row (#112's "In / Out tok" cell).
    assert ">In / Out tok</th>" in body
    assert "12,000 / 3,400" in body and "8,000 / 600" in body


def test_the_dashboard_tiles_pluralise_round_and_compact_at_their_edges():
    """#917: the tile is the glance, not the measurement — a count label follows its count,
    the ms figures read whole at the tile, and a token figure at or above a million abbreviates.

    One seeded row under a fresh account so every windowed figure is exactly this test's: a
    count of one must read singular, an average of 100.6 must read 101, a prompt total of
    700 million must read 700M, and the empty TTFT window must render the em dash rather
    than crash the rounding filter. The exact token figure stays in the recent-activity
    table and the request log — this test only pins what the tile itself shows.
    """
    uname = f"tiles-{uuid.uuid4().hex[:8]}"
    uid = _ensure_user(uname, "pw-tiles-123")
    sid = _seed_server(uid, "ssr-tiles")
    floor = _anchor().replace(second=0, microsecond=0)
    _seed_logs([
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": floor + timedelta(seconds=2), "status": 200, "latency_ms": 100.6,
         "prompt_tokens": 700_000_000, "completion_tokens": 0},
    ])
    with TestClient(app) as c:
        _login_as(c, uname, "pw-tiles-123")
        body = c.get("/").text
    # One request in the window: the count tile reads singular; the plural form is nowhere.
    assert "Request (24h)" in body and "Requests (24h)" not in body
    # The live tiles sit at zero, which is plural — the #917 report's "1 Requests queued".
    assert "Requests in flight" in body and "Requests queued" in body
    # Whole ms at the tile: the one sample is 100.6, so the average rounds to 101.
    assert _tile_value(body, "Avg latency (ms)") == "101"
    # No TTFT sample in the window: the tile says so, it does not round a None.
    assert _tile_value(body, "Avg TTFT (ms)") == "—"
    # At or above a million the tile abbreviates to one decimal, and the full figure + unit is on hover.
    assert _tile_value(body, "Input (24h)") == "700M"
    assert 'title="Full figure: 700,000,000 tokens"' in body
    assert 'title="Full figure: 100.6 ms"' in body
    # Below the ceiling the comma-separated figure stays — 0 reads 0, not 0.0M.
    assert _tile_value(body, "Cached input (24h)") == "0"


def _recent_table(body: str) -> str:
    """The Recent activity table on its own. An assertion about whose name a row prints has to be
    about that row: the page header also prints the viewer's own username (#120)."""
    start = body.index("Recent activity")
    return body[start:body.index("</table>", start)]


# --------------------------------------------------------------------------- identities (#679)
def test_the_dashboard_names_the_account_and_the_key_behind_a_row():
    """#679: "recent requests should say user/key" — on the page an operator actually lives on.

    The request log has named the account and the key for a while. The dashboard's twelve rows named
    the model and the machine and nothing else, so the same attempt read as two different questions
    depending on which page was open, and "which of my keys is this" needed a click per row.

    The second half is what could go wrong quietly. A row with no account is not a row with a blank
    identity: keyless traffic (#208) and the router's own pre-warm (#334) have nobody to name, and an
    em dash there reads as "the router did not record who" rather than as the fact that no credential
    was ever presented. Both are labelled with the same words the request log uses, which is why this
    page renders through `_request_row` instead of composing its own cells.
    """
    uname = f"dashid-{uuid.uuid4().hex[:8]}"
    uid = _ensure_user(uname, "pw-dashid-123")
    key = f"dashkey-{uuid.uuid4().hex[:8]}"
    kid = _seed_key(uid, key)
    sid = _seed_server(uid, "dashid-srv")
    floor = _anchor()
    _seed_logs([
        {"user_id": uid, "key_id": kid, "server_id": sid, "model_requested": "dash-a",
         "ts": floor, "status": 200, "latency_ms": 40.0},
        {"user_id": None, "server_id": sid, "model_requested": "dash-b",
         "auth_source": "anonymous", "ts": floor + timedelta(seconds=1),
         "status": 200, "latency_ms": 30.0},
    ])
    with TestClient(app) as c:
        _login_as(c, uname, "pw-dashid-123")
        body = c.get("/").text
    table = _recent_table(body)
    assert ">User</th>" in table and ">Key</th>" in table
    assert "dash-a" in table and uname in table
    # The key cell is the label and the id, the same pairing the request log prints, because two
    # keys can share a label and an operator quoting one needs to know which.
    assert f"{key} <span class=\"muted\">#{kid}</span>" in table
    # The keyless row is not this account's — a non-admin's list is their own traffic, so a row with
    # no account can only be read where the whole ledger is visible. That is also why the labelling
    # matters there rather than nowhere.
    with TestClient(app) as c:
        _login(c)
        admin_table = _recent_table(c.get("/").text)
    assert "dash-b" in admin_table and "anonymous" in admin_table


def test_a_strangers_request_is_not_named_on_the_dashboard():
    """The dashboard answers "who" for the viewer's own rows, and never for anyone else's (#206).

    The columns #679 adds are the first identity this page has ever printed, so the privacy question
    is asked here rather than assumed. It is answered by the page's scope, not by a mask: a stranger's
    request that landed on the viewer's engine is *load* and belongs on the request log with its
    identity withheld, while this page lists the viewer's own account only — so there is no stranger
    row to mask and no name to withhold. An administrator, who reads every account (#194), sees both.
    """
    # Names this test also asserts on. The page prints every one of them, so a token the test looks
    # for must not be a substring of a name it generates: the first version of this test seeded models
    # named `priv-a` and `priv-b` under usernames spelled `dashpriv-<hex>`, and a username whose random
    # suffix happened to start with `b` contained `priv-b` — the privacy assertion then tripped on the
    # viewer's own name, about one run in sixteen (#841). Model names here carry a dash and a word the
    # name generator can never spell.
    uname = f"dashown-{uuid.uuid4().hex[:8]}"
    uid = _ensure_user(uname, "pw-dashown-123")
    own = f"dashown-key-{uuid.uuid4().hex[:8]}"
    stranger = f"dashother-key-{uuid.uuid4().hex[:8]}"
    stranger_name = f"dashother-acct-{uuid.uuid4().hex[:8]}"
    own_id = _seed_key(uid, own)
    s_uid = _ensure_user(stranger_name, "pw-dashother")
    s_id = _seed_key(s_uid, stranger)
    # The server belongs to the viewer, so the stranger's row is their load: it is on the ledger,
    # on the request log, and deliberately nowhere on this page.
    sid = _seed_server(uid, "dashown-srv")
    floor = _anchor()
    _seed_logs([
        {"user_id": uid, "key_id": own_id, "server_id": sid, "model_requested": "own-model",
         "ts": floor, "status": 200, "latency_ms": 20.0},
        {"user_id": s_uid, "key_id": s_id, "server_id": sid, "model_requested": "other-model",
         "ts": floor + timedelta(seconds=1), "status": 200, "latency_ms": 20.0},
    ])
    with TestClient(app) as c:
        _login_as(c, uname, "pw-dashown-123")
        body = c.get("/").text
    table = _recent_table(body)
    assert "own-model" in table and own in table and uname in table
    assert "other-model" not in table, "a stranger's attempt appeared as the viewer's"
    assert stranger not in table and stranger_name not in table
    assert "another user" not in table, "the page masked a row its scope should not have listed"

    with TestClient(app) as c:
        _login(c)
        admin_table = _recent_table(c.get("/").text)
    assert f"{own} <span class=\"muted\">#{own_id}</span>" in admin_table
    assert f"{stranger} <span class=\"muted\">#{s_id}</span>" in admin_table
    assert uname in admin_table and stranger_name in admin_table


# --------------------------------------------------------------------------- realtime sessions (#270)
def test_the_dashboard_shows_live_realtime_sessions_per_key():
    """A realtime session is not scheduler state: an idle socket holds no slot and queues nothing,
    so the two tiles beside it can read 0 while a key is holding several sockets open on the fleet.
    The payload and the SSR page both show that load per key — which is also the answer to
    "which key do I revoke".
    """
    admin_id = _ensure_admin()
    name = f"rt-live-{uuid.uuid4().hex[:8]}"
    key_id = _seed_key(admin_id, name)
    reset_live_sessions()
    try:
        session_opened(key_id, "127.0.0.1")
        session_opened(key_id, "127.0.0.1")
        with TestClient(app) as c:
            _login(c)
            data = c.get("/admin/api/v1/analytics/dashboard").json()
            assert data["totals"]["realtime"] == 2
            assert [r["key_id"] for r in data["realtime"]] == [key_id]
            row = data["realtime"][0]
            assert row["key_name"] == name and row["sessions"] == 2
            assert row["owner"] == ADMIN_USER

            body = c.get("/").text
            assert _tile_value(body, "Realtime sessions") == "2"
            assert 'id="live-realtime-keys" hidden' not in body  # there is something to list
            assert f"{name} (2)" in body
            assert 'src="/static/dashboard.js"' in body  # the poll refreshes both
    finally:
        reset_live_sessions()


def test_a_viewer_sees_only_their_own_keys_realtime_sessions():
    """#206's rule applied to the new figure: the identity behind a load number is withheld, so a
    foreign key's sessions are dropped from the rows rather than masked — a non-admin's tile counts
    only what their own keys are holding, and says so in its label."""
    admin_id = _ensure_admin()
    uname = f"rt-viewer-{uuid.uuid4().hex[:8]}"
    uid = _ensure_user(uname, "pw-rt-123")
    foreign = f"rt-foreign-{uuid.uuid4().hex[:8]}"
    own = f"rt-own-{uuid.uuid4().hex[:8]}"
    foreign_id, own_id = _seed_key(admin_id, foreign), _seed_key(uid, own)
    _seed_server(uid, "rt-viewer-server")
    reset_live_sessions()
    try:
        session_opened(foreign_id, "127.0.0.1")
        session_opened(own_id, "127.0.0.1")
        session_opened(own_id, "127.0.0.1")
        with TestClient(app) as c:
            _login(c)
            admin = c.get("/admin/api/v1/analytics/dashboard").json()
            assert admin["totals"]["realtime"] == 3
            assert len(admin["realtime"]) == 2
            assert {r["key_id"] for r in admin["realtime"]} == {foreign_id, own_id}
            # busiest first, so the tile and the list agree about who to look at
            assert admin["realtime"][0]["key_id"] == own_id

        with TestClient(app) as c:
            _login_as(c, uname, "pw-rt-123")
            mine = c.get("/admin/api/v1/analytics/dashboard").json()
            assert mine["totals"]["realtime"] == 2
            assert [r["key_id"] for r in mine["realtime"]] == [own_id]
            body = c.get("/").text
            assert _tile_value(body, "Realtime sessions from your keys") == "2"
            assert foreign not in body
    finally:
        reset_live_sessions()


def test_the_dashboard_payload_is_empty_of_realtime_state_when_nothing_is_open():
    """The tile and the per-key line exist without sessions — a zero, not a missing figure, and no
    empty list pretending to be load."""
    _ensure_admin()
    reset_live_sessions()
    with TestClient(app) as c:
        _login(c)
        data = c.get("/admin/api/v1/analytics/dashboard").json()
        assert data["realtime"] == [] and data["totals"]["realtime"] == 0
        body = c.get("/").text
        assert _tile_value(body, "Realtime sessions") == "0"
        assert 'id="live-realtime-keys" hidden' in body


# --------------------------------------------------------------------------- #762: the unsupported tile links to the request log
def test_the_unsupported_tile_links_to_the_request_log_filtered_to_gap_rows():
    """#762: the dashboard's Unsupported routes tile is a link to /requests?error_class=unsupported,
    which shows the gap rows (#234) so an operator can see which routes were refused and on which
    servers, rather than only the count."""
    _ensure_admin()
    uid = _ensure_user(f"gap-link-{uuid.uuid4().hex[:8]}", "pw-gap-link")
    sid = _seed_server(uid, "gap-link-owner")
    _seed_logs([
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": utcnow() - timedelta(minutes=5), "status": 404, "latency_ms": 20.0,
         "error_class": "unsupported_endpoint", "gap_reason": "never_tried"},
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": utcnow() - timedelta(minutes=6), "status": 200, "latency_ms": 30.0,
         "error_class": "unsupported_error_body", "gap_reason": "known"},
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": utcnow() - timedelta(minutes=7), "status": 500, "latency_ms": 700.0,
         "error_class": "upstream_5xx"},
    ])
    with TestClient(app) as c:
        _login(c)
        body = c.get("/").text
        # The tile is a link to the filtered request log.
        assert 'href="/requests?error_class=unsupported"' in body
        assert "Unsupported routes (24h)" in body
        # The link carries the stat-link class so the whole tile is the click target.
        assert 'class="stat-link"' in body


def test_requests_page_filters_by_error_class_unsupported():
    """#762: /requests?error_class=unsupported shows only the gap rows (#234), not every error."""
    _ensure_admin()
    uid = _ensure_user(f"gap-filter-{uuid.uuid4().hex[:8]}", "pw-gap-filter")
    sid = _seed_server(uid, "gap-filter-owner")
    _seed_logs([
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": utcnow() - timedelta(minutes=5), "status": 404, "latency_ms": 20.0,
         "error_class": "unsupported_endpoint", "gap_reason": "never_tried"},
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": utcnow() - timedelta(minutes=6), "status": 200, "latency_ms": 30.0,
         "error_class": "unsupported_error_body", "gap_reason": "known"},
        {"user_id": uid, "server_id": sid, "model_requested": "m",
         "ts": utcnow() - timedelta(minutes=7), "status": 500, "latency_ms": 700.0,
         "error_class": "upstream_5xx"},
    ])
    with TestClient(app) as c:
        _login(c)
        body = c.get("/requests?error_class=unsupported").text
        # The filter indicator is present.
        assert "Filtered by error class:" in body
        assert "unsupported" in body
        # Only the gap rows are shown: the two gap rows appear, and the 5xx row's data is absent.
        # The string "upstream_5xx" appears in the column header tooltip, so check the data cells
        # specifically: the gap_reason values "never_tried" and "known" appear only on gap rows.
        assert "never_tried" in body
        assert ">known<" in body or "known</span>" in body
        # The 5xx row's latency (700) should not appear as a data value in the table.
        # (700 could appear elsewhere, so check the specific pattern: a td with 700.)
        import re
        assert not re.search(r'<td>700</td>', body), "the 5xx row should not be listed"
