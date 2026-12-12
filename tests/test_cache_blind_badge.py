"""#706: an engine that reports no input caching says so, in a badge the operator can read.

The maintainer's ask, from the 2026-12-11 feedback dump: "Add warnings on badges for specific
engines such as LM studio where it doesn't properly report input caching". LM Studio's Chat
Completions door answers with no cache field at all (#437), so every cached-ratio reading on such
a box is blind — a warm cache and an empty one are indistinguishable — and nothing in the UI said
so. #209/#210 found the same blindness from the routing side (the thrash regime gate can never
fire on a host whose engine never confesses a cache).

The badge is derived from measured rows, not from a per-engine flag: `prefill_measured > 0` with
`prefill_cached_reported == 0` over the window. That rule has three edges this file pins — a cold
server (nothing measured) carries no badge, an engine that reports a cache on any measured row
does not, and the badge travels through the same roll-up the pages render, so the card and the
shared stats table cannot disagree.

#206's visibility ruling is pinned too: the flag is a boolean about the engine rather than a
windowed figure, so a grantee keeps it — like `status` and the engine tag, it describes the
machine rather than the traffic — and the tooltip quotes no windowed count.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import re
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59996"

# One msgid shared by the Servers card badge and the shared stats-table badge, so the catalog
# answers both. The label and the tooltip are what a reader sees; the tooltip's first sentence is
# the ticket's acceptance wording.
LABEL = "cache blind"
TOOLTIP_HEAD = "Cached-ratio readings are blind on this engine"


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


async def _seed() -> dict:
    """Three servers with controlled prefill rows, plus a grantee account.

    * `blind` — measured prefills, engine never reports a cached count: the LM Studio shape.
    * `reporting` — measured prefills with cached counts on every row: the oMLX/Strata shape.
    * `cold` — no measured prefill at all: a server the window has never seen serve a request.

    A grantee user shares `blind` with `share_scope="specific"` but owns nothing, so the #206
    visibility ruling can be read from its own page rather than inferred.
    """
    # A uuid, not `id(asyncio.current_task())`. That first draft used the current task's object
    # id as the suffix, and a CPython object id is only unique among *live* objects: once a task
    # is collected its id is handed out again, so two `_seed()` calls in one process can produce
    # the same suffix and the second insert dies on `UNIQUE constraint failed: user.username`.
    # Whether that happened depended on which test files ran first and whether the allocator had
    # reused the address — the failure appeared in a full-suite run and never in this file alone.
    suffix = uuid4().hex[:12]
    admin_name, admin_pass = f"cb-admin-{suffix}", "cbadminpass1"
    grantee_name, grantee_pass = f"cb-grantee-{suffix}", "cbgranteepass1"
    models = {"blind": f"cb-blind-{suffix}", "reporting": f"cb-reporting-{suffix}",
              "cold": f"cb-cold-{suffix}"}

    async def _go() -> dict:
        await _ensure_tables()
        factory = get_session_factory()
        now = utcnow()
        async with factory() as s:
            admin = User(
                username=admin_name, password_hash=hash_password(admin_pass),
                is_admin=True, is_active=True,
            )
            grantee = User(
                username=grantee_name, password_hash=hash_password(grantee_pass),
                is_admin=False, is_active=True,
            )
            s.add(admin)
            s.add(grantee)
            await s.flush()

            servers: dict[str, Server] = {}
            for kind in ("blind", "reporting", "cold"):
                srv = Server(
                    owner_id=admin.id, name=f"cb-{kind}-{suffix}",
                    connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                )
                s.add(srv)
                await s.flush()
                servers[kind] = srv
                s.add(ServerModel(
                    server_id=srv.id, model_id=models[kind], status=ModelStatus.ready,
                ))
                await s.flush()

                def log(srv, model, *, cached, n=3):
                    for _ in range(n):
                        s.add(RequestLog(
                            key_id=None, user_id=admin.id, auth_source="key",
                            server_id=srv.id, model_requested=model, model_resolved=model,
                            status=200, prompt_tokens=1_000, ttft_ms=250,
                            completion_tokens=500, latency_ms=1_200, cached_tokens=cached,
                            streamed=True, ts=now - timedelta(seconds=30),
                        ))

                if kind == "blind":
                    # The engine reports a prompt count two orders of magnitude below the prompt
                    # and never a cached count — #437's shape, exactly.
                    log(srv, models["blind"], cached=None)
                elif kind == "reporting":
                    # Every measured row confesses its cache; the figure is comparable.
                    log(srv, models["reporting"], cached=250)
                # `cold` gets no rows at all: nothing measured, no verdict either way.

            # #206: the grantee may *use* blind's models but owns nothing, and the roll-up must
            # not mistake their window for the owner's.
            servers["blind"].share_scope = ShareScope.specific
            s.add(ServerUser(server_id=servers["blind"].id, user_id=grantee.id))

            await s.commit()
        return {"admin": (admin_name, admin_pass), "grantee": (grantee_name, grantee_pass),
                "models": models, "ids": {k: v.id for k, v in servers.items()},
                "grantee_id": grantee.id}

    return await _go()


async def _rollup(user_id: int | None = None, *, is_admin: bool = False) -> dict:
    """The roll-up rows the three pages render, keyed by server name."""
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as s:
        rows = await analytics.server_rollup(
            s, since=utcnow() - timedelta(hours=24), user_id=user_id, is_admin=is_admin,
        )
    return {r["name"]: r for r in rows}


def _badge(html: str, sid: int) -> dict | None:
    """The card's cache-blind badge element, or None when the card renders none.

    Bounded to one card on purpose, the same way `_card_badge` does in
    `test_disabled_server_badge.py`: a slice that ran to the end of the page would let a badge on
    a later card pass this card's assertion.

    The card is located by walking its own `class="card server-card server-row"` opening tag
    rather than by searching for the `#<id>` marker. That first draft found the marker's *first*
    occurrence on the page, which is no longer the card: `_server_stats.html` renders the same
    `name <span class="muted">#id</span>` pair in the stats table, and that table sits above the
    cards, so the slice was taken around a `<tr>` that has no badge and the locator returned None
    for a badge that was rendering correctly. The card's own opening tag is unique per server and
    is not repeated anywhere else on the page, so slicing from it cannot land on the table.
    """
    marker = 'class="card server-card server-row"'
    start = -1
    while True:
        nxt = html.find(marker, start + 1)
        if nxt == -1:
            return None  # no card for this server at all
        # The end of this card is the next card's opening tag, or the page's end.
        end = html.find(marker, nxt + 1)
        card = html[nxt:end if end != -1 else len(html)]
        # Only this server's card: the `#<id>` marker is inside it, and no other card's is.
        if f'<span class="muted">#{sid}</span>' in card:
            break
        start = nxt
    j = card.find(LABEL)
    if j < 0:
        return None
    open_start = card.rfind("<span", 0, j)
    attrs = card[open_start:card.find(">", j) + 1]
    title = re.search(r'title="([^"]*)"', attrs)
    return {
        "title": html_lib.unescape(title.group(1)) if title else None,
        "warn": "tag-warn" in attrs,
    }


# ------------------------------------------------------------------------ the roll-up derivation


def test_the_blind_flag_is_derived_from_measured_rows_not_a_hard_coded_engine():
    """The three-way rule: measured-but-silent is blind, reported is not, cold is neither."""
    asyncio.run(_seed())
    rows = asyncio.run(_rollup(is_admin=True))
    blind = next(r for r in rows.values() if "cb-blind" in r["name"])
    reporting = next(r for r in rows.values() if "cb-reporting" in r["name"])
    cold = next(r for r in rows.values() if "cb-cold" in r["name"])
    assert blind["engine_cache_blind"] is True
    assert reporting["engine_cache_blind"] is False
    assert cold["engine_cache_blind"] is False, "an absent reading is not a blind one"


def test_the_flag_travels_the_roll_up_contract_and_stays_out_of_the_windowed_masking():
    """#206's ruling, pinned at the contract level: not a windowed figure, so not masked."""
    assert "engine_cache_blind" in analytics.PER_SERVER_STATS
    from buncha_ai.monitor.analytics import WINDOWED_SERVER_FIELDS
    assert "engine_cache_blind" not in WINDOWED_SERVER_FIELDS


def test_a_grantee_keeps_the_engine_verdict_though_not_the_owner_counts():
    """#206: the flag is not a windowed figure, so it survives the masking for a grantee.

    The verdict is per-window, not per-engine: the speed report is scoped to the viewer's own
    traffic, so a grantee with no traffic of their own reads `prefill_measured == 0` and the flag
    stays False. What #206 decides is whether the *field itself* is masked — and it is not in
    `WINDOWED_SERVER_FIELDS`, so a grantee with their own measured-but-silent traffic would keep
    the verdict while the counts behind it are None.
    """
    seed = asyncio.run(_seed())
    rows = asyncio.run(_rollup(user_id=seed["grantee_id"]))
    blind = next(r for r in rows.values() if "cb-blind" in r["name"])
    # The grantee sees the row (it is shared to them) and the field is present and unmasked.
    assert blind["engine_cache_blind"] is False  # their own window is empty, not blind
    assert "engine_cache_blind" in blind  # the field travels, unlike the windowed counts
    assert blind["requests"] is None, "the windowed counts are the owner's and stay hidden"


# ------------------------------------------------------------------------ the pages render it


def test_the_servers_card_carries_the_amber_badge_and_the_reporting_server_does_not():
    seed = asyncio.run(_seed())
    admin_name, admin_pass = seed["admin"]
    with TestClient(app) as client:
        _login(client, admin_name, admin_pass)
        page = client.get("/servers")
        assert page.status_code == 200
        ids = seed["ids"]
        blind = _badge(page.text, ids["blind"])
        assert blind is not None, "the blind engine's card must carry the badge"
        assert blind["warn"], "the badge is amber (a warning), not red (a refusal)"
        assert TOOLTIP_HEAD in (blind["title"] or ""), "the tooltip must open with the acceptance wording"
        assert _badge(page.text, ids["reporting"]) is None
        assert _badge(page.text, ids["cold"]) is None


def test_the_shared_stats_table_carries_the_badge_on_every_page_that_renders_it():
    """Dashboard, Servers and Analytics share `_server_stats.html`; the badge travels with it."""
    seed = asyncio.run(_seed())
    admin_name, admin_pass = seed["admin"]
    with TestClient(app) as client:
        _login(client, admin_name, admin_pass)
        for path in ("/", "/analytics", "/servers"):
            page = client.get(path)
            assert page.status_code == 200, path
            assert LABEL in page.text, f"{path} renders the shared stats table without the badge"
            # The tooltip is rendered once per page (the shared table), not per card.
            assert TOOLTIP_HEAD in page.text, f"{path} renders the label without the tooltip"


def test_the_badge_tooltip_quotes_no_windowed_count():
    """#206: the grantee keeps the conclusion, so the tooltip must stay free of owner figures."""
    seed = asyncio.run(_seed())
    admin_name, admin_pass = seed["admin"]
    with TestClient(app) as client:
        _login(client, admin_name, admin_pass)
        page = client.get("/servers")
        badge = _badge(page.text, seed["ids"]["blind"])
        assert badge is not None
        title = badge["title"] or ""
        assert TOOLTIP_HEAD in title
        for digit in re.findall(r"\d[\d,]*", title):
            # The only numbers the tooltip may carry are ticket numbers, not windowed counts.
            assert digit in ("706", "437", "209", "210"), f"tooltip quotes a windowed figure: {digit}"


# ------------------------------------------------------------------------ the catalog wiring


def test_the_label_and_tooltip_are_catalog_wired():
    """#537's rule for this project: a badge word a template writes is a catalog id, not prose."""
    seed = asyncio.run(_seed())
    admin_name, admin_pass = seed["admin"]
    with TestClient(app) as client:
        _login(client, admin_name, admin_pass)
        page = client.get("/servers")
        badge = _badge(page.text, seed["ids"]["blind"])
        assert badge is not None
        assert LABEL in page.text and TOOLTIP_HEAD in page.text
    # The English catalog answers both ids — the pir catalog must not fall back to English for
    # them, which `test_a_shipped_catalog_is_finished_or_says_where_it_stands` already holds.
    po = (Path(__file__).parent.parent
          / "packages/router/src/buncha_ai/locale/pir/messages.po")
    text = po.read_text(encoding="utf-8")
    assert f'msgid "{LABEL}"' in text, "the label is not in the catalog — author it"
    # The tooltip is one long msgid, written across continuation lines; match its opening.
    tooltip_present = re.search(r'"Cached-ratio readings are blind on this engine', text)
    assert tooltip_present, "the tooltip is not in the catalog — author it"
