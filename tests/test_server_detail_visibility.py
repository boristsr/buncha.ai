"""#206: a server shared with you stays routable but stops describing its owner.

`GET /admin/api/v1/servers/{foreign_id}` already refuses outright (`_get_owned` → 404), yet the
analytics and dashboard surfaces answered the same questions for a grantee: how many slots the
engine allows (`max_concurrent`), what is running on it right now (`active`, `queued`,
`serving_model`), how fast and how healthy it is (the live EWMAs), whether its single-model gate
is set, and which user owns it. #141 refuses letting a non-owner *change* any of that; this is
the read side of the same rule.

One rule — `analytics.sees_server_detail()` (owner-or-admin) — trims every row, and a withheld
figure arrives as ``None`` rather than ``0`` so an unknown load cannot read as an idle engine.
What a grantee keeps: that the server exists, its name and id, and whether the health monitor
reaches it (#115) — everything needed to route to it, nothing needed to profile it. #194 moved
its connect mode behind the same rule, and the degraded retry timestamp with it: how the router
reaches someone's engine, and when their next probe runs, is host-side detail.

#489 reversed one clause of #206: the owner's *username* is shown to a grantee, on the reasoning
that a grantee spends that machine's capacity and may want to know whose, and an account unwilling
to be identified to the people it shares with need not share. The name and nothing beside it —
`owner_id` and every operating figure above stay withheld, which is what most of this suite checks.

#979 is about the **word on the chip**, which is a different question from what a viewer may read: both
kinds of foreign row used to say `shared`, and `_visible_servers` filters only for a non-admin, so an
administrator sees every server in the fleet whatever its owner shares. A machine registered
`share_scope: owner` with no grant rows was therefore labelled as shared on the Dashboard, the Servers
table and Analytics — the shape `_seed` above could never produce, which is why this suite held the bug.
The chip now states the viewer's relationship: no chip on the owner's row, `shared` on a grantee's (their
foreign row exists *because* something shares it), and the owner's name on an admin's, through the message
id `model_params.html` already prints for that statement so the two pages cannot name one fact two ways.
`_seed_private` is the fixture that can say "shared" wrongly.

Seeded state: `peer-srv` is owned by the non-admin `peer`, shared to `grant` only, with live
scheduler/metrics state (3 active, 7 queued, batching `peer-secret-model`) and traffic from both
`peer` and `grant` in the window — so a withheld number has a real value behind it, and a
non-empty one is proof of withholding rather than of an empty table.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import os
import re
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import i18n, models
from buncha_ai.admin.web import _iso_utc
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    ModelAccessMode,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.routing.startability import START_LOADABLE, START_RESIDENT
from buncha_ai.security import hash_password
from buncha_ai.tunnel.protocol import AgentBuild
from buncha_ai.tunnel.registry import registry

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

OWNER_ONLY = (
    # #489 took `owner` off this list: a grantee reads the username of the account that shares a
    # machine with them. `owner_id` stays — the numeric key is an admin's handle, not a fact a
    # grantee acts on.
    "connect_mode", "node_type", "max_concurrent", "single_model_mode", "serving_model",
    "owner_id", "active", "queued",
    "ewma_ttfb_ms", "ewma_latency_ms", "ewma_tps", "error_rate_1h",
    # #470: which models the engine has loaded, and what a load would cost, is the same question as
    # `serving_model` answered one step earlier — so it travels with the load figures, not with the
    # health a grantee needs in order to route to the machine.
    "startability",
)
WINDOWED = (
    "requests", "served", "errors", "unsupported", "error_rate", "prompt_tokens",
    "completion_tokens",
    # #752: whose chain reads failed here is a statement about the machine's traffic like every other
    # windowed count, so it is withheld with them — `*`, never a 0 claiming nobody asked.
    "relay_failures",
    "avg_queue_wait_ms", "avg_ttft_ms", "avg_latency_ms", "pin_hit_rate", "warm_ready_rate",
    "prefill_tps", "decode_tps", "output_tps", "speed_samples",
    # #216: the sample counts behind each rate are an aggregate of the owner's traffic too, so
    # they are withheld with the rates rather than leaking how much someone else has served.
    "speed_decode_samples", "speed_output_samples",
)
# The live scheduler/metrics state planted on the shared server: what a grantee must not read.
SECRET_MODEL = "peer-secret-model"
LIVE = {"active": 3, "queued": 7}


def _pw(username: str) -> str:
    return f"{username}-pw-1234"


def _ensure_admin() -> int:
    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _mk_user(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            user = User(username=username, password_hash=hash_password(_pw(username)))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    return asyncio.run(_go())


def _seed(tag: str) -> dict:
    """`peer-srv`, owned by `peer`, shared to `grant`, plus traffic from both of them."""
    admin_id = _ensure_admin()
    peer = _mk_user(f"peer-{tag}")
    grant = _mk_user(f"grant-{tag}")
    _mk_user(f"out-{tag}")  # exists to prove a server not shared with you is absent entirely
    name = f"peer-srv-{tag}"

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=peer, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", status=ServerStatus.online,
                max_concurrent=8, single_model_mode=True, share_scope=ShareScope.specific,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
            assert sid is not None
            session.add(ServerUser(server_id=sid, user_id=grant))

            # Two served rows for the owner and one for the grantee, so the windowed aggregates
            # are non-empty for whoever is allowed to see them.
            for i, uid in enumerate((peer, peer, grant)):
                session.add(RequestLog(
                    ts=utcnow() - timedelta(minutes=i), model_requested=name,
                    model_resolved=name, user_id=uid, server_id=sid, status=200,
                    latency_ms=900.0, ttft_ms=120.0, queue_wait_ms=50.0, prompt_tokens=1000,
                    completion_tokens=100, streamed=True, pin_state="hit", model_status="ready",
                ))
            await session.commit()
            return sid

    sid = asyncio.run(_go())

    # In-memory runtime state, exactly as the dispatcher would leave it: this is the registry data
    # `server_status` reads, and the part no DB window scoping ever covered.
    async def _live() -> None:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, sid)
            assert srv is not None
            sched = scheduler_registry.get(srv)
            sched.active = LIVE["active"]
            sched.queued = LIVE["queued"]
            sched.current_model = SECRET_MODEL
        # #470: the startability projection for the same machine, so a withheld `startability` is
        # withheld and not merely empty — the same proof the live figures above are held to.
        scheduler_registry.load_states.note(sid, SECRET_MODEL, START_RESIDENT)
        scheduler_registry.load_states.note(sid, "peer-cold-model", START_LOADABLE)
        rt = metrics_registry.get(sid)
        rt.update(latency_ms=900.0, ttfb_ms=120.0, tps=42.0)
        rt.update(latency_ms=500.0, ttfb_ms=80.0, ok=False)

    asyncio.run(_live())
    return {
        "sid": sid, "name": name, "admin": admin_id, "outsider": f"out-{tag}",
        "peer": f"peer-{tag}", "grant": f"grant-{tag}", "peer_id": peer, "grant_id": grant,
    }


def _seed_private(tag: str) -> dict:
    """`lonely-srv`, owned by `lonely` and offered to nobody — `share_scope: owner`, no grant rows.

    #979's fixture: the row an admin sees and a grantee cannot. The existing `peer-srv` is shared to
    `grant`, so on an admin's table its `shared` chip happened to be true — which is why the bug survived
    every test here. A server with no grant rows is the only shape that can say "shared" wrongly.
    """
    admin_id = _ensure_admin()
    lonely = _mk_user(f"lonely-{tag}")
    _mk_user(f"nosy-{tag}")
    name = f"lonely-srv-{tag}"

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=lonely, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", status=ServerStatus.online,
                max_concurrent=4, share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
            assert sid is not None
            return sid

    return {"sid": asyncio.run(_go()), "name": name, "admin": admin_id,
            "lonely": f"lonely-{tag}", "nosy": f"nosy-{tag}"}


def _login_viewer(client: TestClient, info: dict, key: str) -> None:
    """Log one of the seeded non-admins in: "peer" (the owner), "grant" (the grantee), "outsider"."""
    _login_as(client, info[key], _pw(info[key]))


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _status_rows(user_id: int | None, is_admin: bool, sid: int) -> dict:
    async def _go() -> list[dict]:
        factory = get_session_factory()
        async with factory() as session:
            return await analytics.server_status(session, user_id=user_id, is_admin=is_admin)

    return next(s for s in asyncio.run(_go()) if s["id"] == sid)


def _rollup(user_id: int | None, is_admin: bool, sid: int) -> dict:
    async def _go() -> list[dict]:
        factory = get_session_factory()
        async with factory() as session:
            return await analytics.server_rollup(
                session, since=utcnow() - timedelta(hours=24), user_id=user_id,
                is_admin=is_admin, min_samples=3,
            )

    return next(s for s in asyncio.run(_go()) if s["id"] == sid)


def _stats_row(html: str, sid: int) -> list[str]:
    """The shared per-server table's `<td>` cells for a server id, as normalised text."""
    start = html.index('<table class="data server-stats">')
    segment = html[start:html.index("</table>", start)]
    i = segment.index(f'<span class="muted">#{sid}</span>')
    row = segment[segment.rfind("<tr>", 0, i):segment.index("</tr>", i)]
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]


# --------------------------------------------------------------------------- the read-side rule
def test_grantee_gets_no_operating_detail_but_does_read_the_owner_name():
    """#206's withheld set, plus #489's one reversal of it.

    Everything about how the machine is configured and how loaded it is stays the owner's. The
    username does not: a grantee is spending that capacity, and the maintainer's ruling was that an
    account unwilling to be identified to the people it shares with need not share.
    """
    info = _seed(uuid.uuid4().hex[:8])
    row = _status_rows(info["grant_id"], False, info["sid"])
    assert row["owned"] is False
    for key in OWNER_ONLY:
        assert row[key] is None, key
    # Withheld, not zeroed: 0 active would read as an idle engine, which is a claim about it.
    assert row["max_concurrent"] is None and row["active"] is None and row["queued"] is None
    # What a grantee keeps — enough to route to the server, not enough to profile it.
    assert row["name"] == info["name"] and row["status"] == "online"
    assert row["owner"] == info["peer"], "#489: whose machine, is the grantee's to know"
    # #194: how the router reaches the engine (direct vs a tunnel agent) is the owner's setup.
    assert row["connect_mode"] is None


def test_owner_and_admin_keep_every_figure():
    info = _seed(uuid.uuid4().hex[:8])
    owner = _status_rows(info["peer_id"], False, info["sid"])
    assert owner["owned"] is True
    assert owner["active"] == LIVE["active"] and owner["queued"] == LIVE["queued"]
    assert owner["max_concurrent"] == 8 and owner["single_model_mode"] is True
    assert owner["serving_model"] == SECRET_MODEL and owner["owner"] == info["peer"]
    assert owner["ewma_ttfb_ms"] is not None and owner["error_rate_1h"] is not None
    # #194 withheld from a grantee, kept for the owner and for an admin who runs the fleet.
    assert owner["connect_mode"] == "direct"

    admin = _status_rows(info["admin"], True, info["sid"])
    assert admin["owned"] is True  # an admin runs the fleet, so an admin owns every row's detail
    assert admin["serving_model"] == SECRET_MODEL and admin["owner"] == owner["owner"]
    assert admin["connect_mode"] == "direct"


def test_rollup_withholds_the_whole_windowed_set_from_a_grantee():
    """A grantee's own traffic on a shared server must not become a partially-measured row."""
    info = _seed(uuid.uuid4().hex[:8])
    grantee = _rollup(info["grant_id"], False, info["sid"])
    for key in WINDOWED + OWNER_ONLY:
        assert grantee[key] is None, key

    owner = _rollup(info["peer_id"], False, info["sid"])
    assert owner["requests"] == 3 and owner["prompt_tokens"] == 3000
    # 1,000 prompt tokens in 120 ms of TTFT → 8,333 prefill tok/s, one rate per request.
    assert owner["prefill_tps"] == 8333.3 and owner["speed_samples"] == 3


def test_live_and_dashboard_rest_return_the_trimmed_rows():
    info = _seed(uuid.uuid4().hex[:8])
    with TestClient(app) as c:
        _login_viewer(c, info, "grant")
        rows = c.get("/admin/api/v1/analytics/live").json()
        row = next(s for s in rows if s["id"] == info["sid"])
        assert row["owned"] is False
        for key in OWNER_ONLY:
            assert row[key] is None, key
        payload = c.get("/admin/api/v1/analytics/dashboard").json()
        # The server carries 3 active and 7 queued in the registry; a grantee's tiles sum only
        # the servers they own, so the withheld row contributes nothing. `yours` (#763) is 0 here
        # because this test wrote the scheduler's counters directly — no account holds a slot, and
        # the account figure is not derived from the server one.
        assert payload["totals"] == {"active": 0, "queued": 0, "realtime": 0, "yours": 0}
        assert next(s for s in payload["servers"] if s["id"] == info["sid"])["active"] is None

    with TestClient(app) as c:
        _login_viewer(c, info, "peer")
        totals = c.get("/admin/api/v1/analytics/dashboard").json()["totals"]
        # The owner sees their machine's load and still reports no request of their own (#763):
        # "requests in flight on your servers" and "your requests in flight" are different questions,
        # and the second one is answered by who made the request, not by who owns the engine.
        assert totals == {"active": LIVE["active"], "queued": LIVE["queued"],
                          "realtime": 0, "yours": 0}


# --------------------------------------------------------------------------- the pages
def test_dashboard_page_gives_a_grantee_no_capacity_load_or_model():
    info = _seed(uuid.uuid4().hex[:8])
    with TestClient(app) as c:
        _login_viewer(c, info, "grant")
        html = c.get("/").text

    cells = _stats_row(html, info["sid"])
    assert cells[1] == "online"                      # health is shared: you route to it, you may know it is up
    assert cells[2] == "not shown to you"            # 3 / 7 of 8 are not the grantee's to read
    assert cells[3] == "not shown to you"            # nor which model it is batching
    # #230: the withheld windowed cells read `*`, not the em dash that means "nothing in the window
    # to measure". One glyph carrying both statements was the complaint this closes. #489 merged the
    # two failure columns and #752 added the route-level one beside them, so the withheld run is nine
    # cells wide and still runs to the row's last column: a grantee neither loses a windowed figure
    # nor gains one.
    assert cells[4:13] == ["*"] * 9
    assert "—" not in "".join(cells)                 # nothing on this row is left reading two ways
    assert SECRET_MODEL not in html
    # #489 reversed #206's clause about the name: a grantee may know whose machine they route to.
    assert f'shared · {info["peer"]}' in html
    assert "who shares it with you" in html and "stay its owner's" in html
    assert "not shown to you" in html
    # #230's distinction, after #895: the paragraph that explained it below the table is one line, and
    # the two statements it used to make side by side are now made where the figures are — the legend
    # names both markers, and every cell that hides something says what it hides and why.
    assert "<strong>*</strong> is a figure kept from you" in html
    assert "It is withheld, not zero" in html
    assert "how busy someone else's engine is" in html
    # #120: the status cell keeps its id so the live poll still refreshes it; the load cells have
    # no ids to refresh, so dashboard.js cannot paint a number into them.
    assert f'id="live-status-{info["sid"]}"' in html
    assert f'id="live-active-{info["sid"]}"' not in html
    assert f'id="live-queued-{info["sid"]}"' not in html
    assert 'id="live-active-total">0<' in html and "Requests in flight on your servers" in html


def test_the_owner_and_admin_pages_read_the_same_row_in_full():
    info = _seed(uuid.uuid4().hex[:8])
    with TestClient(app) as c:
        _login_viewer(c, info, "peer")
        owner_html = c.get("/").text
    owner = _stats_row(owner_html, info["sid"])
    assert owner[2] == "3 / 7 of 8"
    assert SECRET_MODEL in owner[3] and "single-model" in owner[3]
    assert owner[4] == "3" and owner[5].startswith("0 ")
    # Nothing in the owner's row is withheld — the only "not shown to you" is the legend.
    assert all("not shown to you" not in cell for cell in owner)

    with TestClient(app) as c:
        _login_as(c, ADMIN_USER, ADMIN_PASS)
        admin_html = c.get("/").text
    admin = _stats_row(admin_html, info["sid"])
    # Every figure an admin reads about a foreign server is the owner's own view of it. Since #489
    # the grantee's tag names the owner too; #979 is what still separates the two tags — the words.
    assert admin[1:] == owner[1:]
    assert f'owned by {info["peer"]}' in admin[0]
    assert "shared" not in admin[0], admin[0]  # an admin is granted nothing, so nothing says "shared"
    assert "shared" not in owner[0]
    # The tag's tooltip describes the viewer: an admin is told they read the row in full, a grantee
    # that the name is shared and the numbers are not. Checked in the raw markup — a tooltip is an
    # attribute, and _stats_row strips tags.
    assert "Owned by" in admin_html and "not shown here" not in admin_html


def test_a_server_not_shared_with_the_viewer_is_absent_entirely():
    info = _seed(uuid.uuid4().hex[:8])
    with TestClient(app) as c:
        _login_viewer(c, info, "outsider")
        html = c.get("/").text
    assert info["name"] not in html
    assert f'#{info["sid"]}' not in html


def test_an_admin_reading_a_server_nobody_shares_is_not_told_it_is_shared():
    """#979: the chip said `shared` for every foreign row, including ones offered to nobody.

    `analytics._visible_servers` filters only for a non-admin, so an administrator sees every server in
    the fleet whatever its owner shares. With one word for both kinds of foreign row, a machine registered
    `share_scope: owner` — no grant rows, refused to every other account — carried the same label as a
    genuinely shared one, and the maintainer read the whole fleet that way: "Any other user server labels
    are shared even if they're not actually set up for sharing." The chip now states the viewer's
    relationship: an owner gets nothing, a grantee gets `shared`, an admin gets who owns it.
    """
    info = _seed_private(uuid.uuid4().hex[:8])
    with TestClient(app) as c:
        _login_as(c, ADMIN_USER, ADMIN_PASS)
        dash = c.get("/").text
        servers = c.get("/servers").text

    assert info["name"] in dash            # the admin's table really does hold the whole fleet
    assert f"owned by {info['lonely']}" in _stats_row(dash, info["sid"])[0]
    assert "shared" not in _stats_row(dash, info["sid"])[0]
    # The Servers page renders the same macro above its cards, so the two pages cannot say two things
    # about one machine (#204's rule, which is why the chip lives in the shared partial at all).
    assert "shared" not in _stats_row(servers, info["sid"])[0]

    # The owner's own row carries no ownership chip: it is theirs, and #206 gives them every figure.
    with TestClient(app) as c:
        _login_viewer(c, info, "lonely")
        own = _stats_row(c.get("/").text, info["sid"])[0]
    assert "shared" not in own and "owned by" not in own

    # A stranger sees no row at all, so there is nothing on their page to mislabel either way.
    with TestClient(app) as c:
        _login_viewer(c, info, "nosy")
        html = c.get("/").text
    assert info["name"] not in html


def test_analytics_page_hides_the_per_server_numbers_of_a_foreign_server():
    info = _seed(uuid.uuid4().hex[:8])
    with TestClient(app) as c:
        _login_viewer(c, info, "grant")
        html = c.get("/analytics?window=24").text
    # #230: withheld, and never a dash. #489 merged the two failure columns and #752 added the
    # route-level column; the run of withheld cells is nine wide, and it still reaches the row's last
    # column, which is the point.
    assert _stats_row(html, info["sid"])[4:13] == ["*"] * 9

    with TestClient(app) as c:
        _login_viewer(c, info, "peer")
        owner_html = c.get("/analytics?window=24").text
    assert _stats_row(owner_html, info["sid"])[4] == "3"


# --------------------------------------------------------------------------- the Servers page
VISIBLE_MODEL = "peer-visible-model"
HIDDEN_MODEL = "peer-hidden-model"
GONE_MODEL = "peer-gone-model"
CTX = "262144"          # the owner's context length, rendered raw by the full table
OWNER_FAIL = "upstream_5xx"


def _seed_models(info: dict) -> None:
    """The owner's operational detail about this server's models: load state, context,
    capabilities, cost, a tombstoned discovery and one recent failure."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, info["sid"])
            assert srv is not None
            srv.model_access_mode = ModelAccessMode.blocklist
            srv.model_selection_json = f'["{HIDDEN_MODEL}"]'
            session.add(ServerModel(
                server_id=info["sid"], model_id=VISIBLE_MODEL, status=ModelStatus.ready,
                context_length=int(CTX), capabilities_json='{"tools": true}',
                cost_in_per_mtok=2.5, cost_out_per_mtok=10.0,
            ))
            session.add(ServerModel(
                server_id=info["sid"], model_id=HIDDEN_MODEL, status=ModelStatus.unloaded,
                context_length=8192,
            ))
            session.add(ServerModel(server_id=info["sid"], model_id=GONE_MODEL,
                                    deleted_at=utcnow()))
            session.add(RequestLog(
                ts=utcnow() - timedelta(minutes=3), model_requested=VISIBLE_MODEL,
                user_id=info["peer_id"], server_id=info["sid"], status=502,
                error_class=OWNER_FAIL, latency_ms=42.0,
            ))
            await session.commit()

    asyncio.run(_go())


def _rows_text(page: str, start: str) -> str:
    """Text of the first table at or after `start`, tags stripped and entities unescaped.

    Scoping an assertion to one table keeps it from being satisfied by a legend or a privacy note
    elsewhere on the page, and unescaping undoes Jinja's autoescape of the mask label's apostrophe
    (`another user&#39;s key`) so the test can name it the way a reader sees it.
    """
    i = page.index(start)
    segment = page[i:page.index("</table>", i)]
    return html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", segment)))


def _card(html: str, sid: int) -> str:
    """One server card's markup, so an assertion cannot be satisfied by another server — or by
    the per-server stats table above the cards, which prints the same `#id`."""
    i = html.index(f'</strong> <span class="muted">#{sid}</span>')  # the card's head line
    start = html.rindex('class="card server-card server-row"', 0, i)
    end = html.find('class="card server-card server-row"', i)  # the next card, if any
    return html[start:end if end != -1 else len(html)]


def test_a_grantees_servers_page_shows_ids_and_routability_only():
    info = _seed(uuid.uuid4().hex[:8])
    _seed_models(info)
    with TestClient(app) as c:
        _login_viewer(c, info, "grant")
        html = c.get("/servers").text
    card = _card(html, info["sid"])
    # What they need to send a request: the ids the router will dispatch, and which are hidden.
    assert VISIBLE_MODEL in card and HIDDEN_MODEL in card
    assert "routable" in card and "hidden" in card
    assert "Models you can route to" in card
    assert f'shared · {info["peer"]}' in card           # #489: the name is the grantee's to know
    # #194: not even how the router reaches that engine — direct or a tunnel agent is host-side
    # detail, and routing needs neither.
    assert "direct" not in card and "tunnel" not in card
    # ...and the owner's username now appears on the card (#489), which is why the assertions
    # around it are about the operating detail — engine URL, wiring, load — rather than identity.
    # Everything that describes how the owner runs and prices the engine.
    for leak in (CTX, "8192", "<td>tools</td>", "$/Mtok", "Load state", "Capabilities",
                 "Tok/s avg", GONE_MODEL, "Recent errors", OWNER_FAIL, "single-model"):
        assert leak not in card, leak


def test_the_owner_keeps_the_full_model_table_and_error_log():
    info = _seed(uuid.uuid4().hex[:8])
    _seed_models(info)
    with TestClient(app) as c:
        _login_viewer(c, info, "peer")
        html = c.get("/servers").text
    card = _card(html, info["sid"])
    # The labels are pinned with their closing tag, not the whole element: #219 gave every column
    # header a `title`, and pinning the element would pin the tooltip attribute too.
    assert ">Load state</th>" in card and ">Capabilities</th>" in card
    assert CTX in card and "<td>tools</td>" in card and "$/Mtok" in card
    assert GONE_MODEL in card and "may be available later" in card   # the owner's discovery history
    assert "Recent errors (24h)" in card and OWNER_FAIL in card
    assert "single-model" in card                          # the owner chose the gate (#98)
    assert "· shared</span>" not in card                    # their own server is not "shared to them"

    # An admin runs the fleet: same detail, plus the owner's name so they can act on it.
    with TestClient(app) as c:
        _login_as(c, ADMIN_USER, ADMIN_PASS)
        admin_html = c.get("/servers").text
    admin_card = _card(admin_html, info["sid"])
    assert "Recent errors (24h)" in admin_card and CTX in admin_card


# --------------------------------------------------------------------------- the agent's own report (#626)
class _ReportedConn:
    """The two attributes `registry.agent_build` reads, with no websocket or agent behind them.

    Deliberately not a `TunnelConnection`: the point of the read is that it is a plain per-connection
    value, so a stub that is only those attributes is the honest fixture, and it cannot accidentally
    inherit behaviour a real connection has.
    """

    def __init__(self, server_id: int, build: AgentBuild) -> None:
        self.server_id = server_id
        self.closed = False
        self.agent_build = build


REPORTED = AgentBuild(source="baked", version="0.2.0", commit="1c85d6b", image_version="dev-1c85d6b")


def test_an_agents_reported_build_is_the_owners_to_see_and_nobody_elses() -> None:
    """#626: which build the agent container runs is host-side detail, so it follows #194's rule.

    A grantee spends somebody else's machine and is told the machine exists, is online, and whose it is.
    What is running on it — the same class as its connect mode, its routes and its per-model capabilities —
    describes how the owner runs their host, and a build string is a useful map of that for anyone who is
    already there. The owner and the fleet administrator both keep the tag, and the tag's tooltip is what
    tells them what it is worth: the host wrote it, the router cannot prove it.

    The tag is also rendered in the two authored catalogs, because those entries were written by hand: a
    `%(build)s` placeholder that went missing or mistyped turns the tag into an empty string or a
    ValueError, and an English-only assertion would sail past both. One client throughout, re-logged-in per
    view — each fresh `TestClient` runs the app's lifespan, and this suite has no reason to pay for it
    four times (#354).
    """
    info = _seed(uuid.uuid4().hex[:8])
    conn = _ReportedConn(info["sid"], REPORTED)
    asyncio.run(registry.register(conn))
    try:
        with TestClient(app) as c:
            _login_viewer(c, info, "peer")
            owner_card = _card(c.get("/servers").text, info["sid"])
            assert "agent dev-1c85d6b" in owner_card
            assert "cannot prove it" in owner_card, "the tag no longer says the value is the host's own claim"

            for locale, rendered in (("pir", "her agent be runnin' dev-1c85d6b"),
                                     ("zh-Hans", "代理 dev-1c85d6b")):
                c.cookies.set(i18n.LOCALE_COOKIE, locale)
                card = _card(c.get("/servers").text, info["sid"])
                assert rendered in card, f"{locale}: {card[:120]!r}"
            c.cookies.clear()

            _login_viewer(c, info, "grant")
            grantee_card = _card(c.get("/servers").text, info["sid"])
            assert "dev-1c85d6b" not in grantee_card, "a build string about somebody else's host leaked"
            assert "agent version" not in grantee_card

            _login_as(c, ADMIN_USER, ADMIN_PASS)
            assert "agent dev-1c85d6b" in _card(c.get("/servers").text, info["sid"])
    finally:
        registry.unregister(info["sid"], conn)


def test_a_build_that_stopped_being_connected_is_not_shown_as_running() -> None:
    """No tunnel, no report: the card goes silent rather than displaying the build from last hour.

    This is the difference between the agent's build and a stored column, and it is the property that
    makes the tag trustworthy during a fleet upgrade — the exact moment it gets read. A value that
    outlived its connection would say "this host is on the new image" about a host whose agent has been
    down since before the upgrade, which is a worse answer than no answer.
    """
    info = _seed(uuid.uuid4().hex[:8])
    conn = _ReportedConn(info["sid"], REPORTED)
    asyncio.run(registry.register(conn))
    try:
        with TestClient(app) as c:
            _login_viewer(c, info, "peer")
            assert "agent dev-1c85d6b" in _card(c.get("/servers").text, info["sid"])
            conn.closed = True
            assert "dev-1c85d6b" not in _card(c.get("/servers").text, info["sid"])
    finally:
        conn.closed = False
        registry.unregister(info["sid"], conn)


# --------------------------------------------------------------------------- the retry schedule
def _make_degraded(server_id: int) -> str:
    """Hold the shared engine unreachable with a backoff time, and return the timestamp exactly
    as the card renders it (`iso_utc`), so the assertion cannot be satisfied by a lucky guess."""

    async def _go() -> str:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            srv.status = ServerStatus.degraded
            srv.backoff_until = utcnow() + timedelta(minutes=7)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return _iso_utc(srv.backoff_until)

    return asyncio.run(_go())


def test_when_a_degraded_foreign_engine_is_probed_again_is_the_owners_business():
    """#194: a degraded badge is shared — a grantee has to know that a server they route to is
    unreachable — but the retry time is the health monitor's schedule for someone else's machine."""
    info = _seed(uuid.uuid4().hex[:8])
    stamp = _make_degraded(info["sid"])

    with TestClient(app) as c:
        _login_viewer(c, info, "grant")
        card = _card(c.get("/servers").text, info["sid"])
    assert "unreachable" in card                       # the state itself stays shared (#115)
    assert "the health monitor cannot reach this engine" in card
    assert "next probe" not in card and stamp not in card

    with TestClient(app) as c:
        _login_viewer(c, info, "peer")
        assert f"(next probe after {stamp})" in _card(c.get("/servers").text, info["sid"])

    with TestClient(app) as c:
        _login_as(c, ADMIN_USER, ADMIN_PASS)
        assert f"(next probe after {stamp})" in _card(c.get("/servers").text, info["sid"])


# --------------------------------------------------------------------------- the request log
GUEST_KEY = "grant-private-key"
GUEST_IP = "203.0.113.7"


def _seed_guest_request(info: dict) -> None:
    """A request the grantee made on the owner's server, under their own key and address: the
    owner must see that it happened and what it cost, without seeing who or which key did it."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            key = ClientKey(user_id=info["grant_id"], name=GUEST_KEY,
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-xyz")
            session.add(key)
            await session.commit()
            await session.refresh(key)
            session.add(RequestLog(
                ts=utcnow() - timedelta(minutes=5), model_requested=info["name"],
                model_resolved=info["name"], user_id=info["grant_id"], key_id=key.id,
                server_id=info["sid"], status=200, latency_ms=321.0, ttft_ms=44.0,
                prompt_tokens=60, completion_tokens=12, client_ip=GUEST_IP,
            ))
            await session.commit()

    asyncio.run(_go())


def test_a_server_owner_sees_other_tenants_load_but_not_their_identity():
    info = _seed(uuid.uuid4().hex[:8])
    _seed_guest_request(info)

    with TestClient(app) as c:
        _login_viewer(c, info, "peer")          # the server's owner
        req_html = c.get("/requests").text
        ana_html = c.get("/analytics?window=24").text

    log = _rows_text(req_html, '<table class="data request-log">')
    assert GUEST_IP in log                          # the address is how you diagnose a server
    assert "another user's key" in log and "another user" in log
    assert GUEST_KEY not in log and info["grant"] not in log
    assert "another user · 1 account(s)" in _rows_text(ana_html, "<h2>By user</h2>")
    assert "another user's key · 1 key(s)" in _rows_text(ana_html, "<h2>By API key</h2>")
    assert "another user" in _rows_text(ana_html, "<h2>By user</h2>")
    assert GUEST_KEY not in ana_html and info["grant"] not in ana_html

    # The same over REST, so an agent cannot read what the page hides.
    with TestClient(app) as c:
        _login_viewer(c, info, "peer")
        rows = c.get("/admin/api/v1/analytics/requests?window=24h").json()
        users = c.get("/admin/api/v1/analytics/users?window=24h").json()
        keys = c.get("/admin/api/v1/analytics/keys?window=24h").json()
    # Two of the four rows in the owner's window are the grantee's (the seeded one and the keyed
    # one): both are load for the owner, neither may say who made it.
    foreign = [r for r in rows if r["masked"]]
    assert len(foreign) == 2 and all(r["key_id"] is None for r in foreign)
    assert {r["username"] for r in users} == {info["peer"], analytics.OTHER_USER}
    # The owner's seeded rows carry no key, so they stay the anonymous row they always were; only
    # the grantee's keyed traffic is folded into the mask.
    assert {r["key_name"] for r in keys} == {analytics.OTHER_KEY, None}

    # The owner's own rows are never masked, and their own key label still shows.
    own = [r for r in rows if not r["masked"]]
    assert len(own) == 2 and all(r["username"] == info["peer"] for r in own)


def test_an_admin_and_the_account_itself_still_see_the_names():
    info = _seed(uuid.uuid4().hex[:8])
    _seed_guest_request(info)

    with TestClient(app) as c:
        _login_as(c, ADMIN_USER, ADMIN_PASS)
        admin = _rows_text(c.get("/requests").text, '<table class="data request-log">')
    assert GUEST_KEY in admin and info["grant"] in admin
    assert "another user" not in admin            # an admin runs the fleet, so it names everyone

    with TestClient(app) as c:
        _login_viewer(c, info, "grant")
        own = _rows_text(c.get("/requests").text, '<table class="data request-log">')
    assert GUEST_KEY in own and info["grant"] in own
    assert "another user's key" not in own        # their own rows are never masked
