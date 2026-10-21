"""Selective-sharing picker (#65), scaled down by #102: a searchable picker whose candidates
never preload the user table.

The server still renders a plain checkbox fallback (`.user-picker-fallback`) so the form works
with no JavaScript, and `share_user_ids` remains the submitted contract (the web handlers are
unchanged). #102 narrowed what the fallback carries: the grantees (always, checked — a submit
must never silently drop them) plus at most CANDIDATE_LIMIT shortlisted candidates matching the
page's `?share_q=`. Further matches come from GET /users/search (JS picker) or, without JS, a
page-level GET search form that re-ranks every card's ≤5 shortlist server-side. These tests
assert the server-rendered side: the picker scaffolding and its data attributes, the shortlist
cap with its remaining count, the search endpoint's cap/rank/exclude behaviour, and that
existing grantees come back checked so the picker seeds them as chips.

#140 sharpened the scale fix into search-driven candidates: with no `share_q` a card renders no
candidate checkboxes at all (grantees + a remainder hint only), so the empty picker box lists
nobody; a search renders the closest matches, capped the same way, and the picker's search box
starts pre-filled from `share_q`.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import Server, User

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient, path: str = "/servers") -> str:
    client.get(path)
    return client.cookies.get("lr_csrf")


def _user_id_by_name(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _create_user(username: str) -> None:
    with TestClient(app) as c:
        _login(c)
        c.post("/users", data={"username": username, "password": "peerpassword",
                               "csrf_token": _csrf(c)})


def _seed_server_and_user(name: str, peer: str) -> None:
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": name, "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": peer, "password": "peerpassword",
                               "csrf_token": _csrf(c)})


def _server_id_by_name(name: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(Server).where(Server.name == name))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _card_window(html: str, server_name: str) -> str:
    """Slice of the rendered page covering exactly one live server card."""
    start = html.find(f"<strong>{server_name}</strong>")
    assert start != -1, f"card {server_name!r} not rendered"
    nxt = html.find('class="card server-card server-row"', start + 1)
    return html[start:nxt if nxt != -1 else len(html)]


def test_servers_page_renders_searchable_picker():
    _seed_server_and_user("picker-srv", "pickerpeer")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    # Picker scaffolding + the shared script that drives it.
    assert "data-share-picker" in html
    assert 'class="user-picker"' in html
    assert 'class="user-search"' in html
    assert "/static/share-picker.js" in html
    # #102: the picker knows its search endpoint, the card's exclusion owner and the remainder.
    assert 'data-users-endpoint="/users/search"' in html
    assert "data-owner-id=" in html
    assert "data-remaining=" in html
    # The no-JS fallback is still present. #140 changed what it carries with no share_q: with no
    # grantees and no query there are no candidate checkboxes at all — only the remainder hint —
    # so a card's DOM never scales with the user table. share_user_ids returns with a search.
    assert "user-picker-fallback" in html
    assert 'name="share_user_ids"' not in _card_window(html, "picker-srv")
    assert "available — search to list them" in html

    # The server-side search renders the matching peer into the shortlist as submitted
    # share_user_ids checkboxes, and the picker's box is pre-filled from share_q so JS users keep
    # seeing those matches after the chips are built.
    with TestClient(app) as c:
        _login(c)
        q_html = c.get("/servers", params={"share_q": "pickerpeer"}).text
    window = _card_window(q_html, "picker-srv")
    assert 'data-name="pickerpeer"' in window
    assert 'name="share_user_ids"' in window
    assert 'class="user-search" autocomplete="off" value="pickerpeer"' in window


def test_servers_page_marks_existing_grantee_checked():
    _seed_server_and_user("picker-grant", "grantpeer")
    sid = _server_id_by_name("picker-grant")
    peer = _user_id_by_name("grantpeer")
    with TestClient(app) as c:
        _login(c)
        c.post(
            f"/servers/{sid}",
            data={"name": "picker-grant", "engine_url": DEAD_ENGINE, "max_concurrent": "8",
                  "node_type": "auto", "share_scope": "specific", "share_user_ids": [peer],
                  "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        html = c.get("/servers").text

    # The granted peer comes back checked so the JS picker seeds it as a removable chip — and
    # grantees are always rendered, even though #102 narrowed the candidate shortlist.
    checked = f'value="{peer}"'
    idx = html.find(checked)
    assert idx != -1
    window = html[idx:idx + 200]
    assert "checked" in window


def test_fallback_shortlists_candidates_and_counts_the_rest():
    """#102: a card's fallback renders at most CANDIDATE_LIMIT (5) candidate checkboxes — not
    one per router user — with the remainder collapsing into a data-remaining hint."""
    _seed_server_and_user("cap102-srv", "cap102a")
    for name in ("cap102b", "cap102c", "cap102d", "cap102e", "cap102f"):
        _create_user(name)

    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers", params={"share_q": "cap102"}).text

    window = _card_window(html, "cap102-srv")
    assert window.count('name="share_user_ids"') == 5  # cap102a..e; cap102f is collapsed
    assert 'data-name="cap102f"' not in window
    assert 'data-remaining="1"' in window
    assert "+1 more user — search to list them" in window


def test_empty_query_lists_no_candidates_and_search_narrows():
    """#140: with no share_q a card renders zero candidate checkboxes — the DOM is grantees +
    a hint, whatever the user table's size — and a search narrows to the closest matches."""
    _seed_server_and_user("lazy140-srv", "lazy140a")
    for name in ("lazy140b", "lazy140c"):
        _create_user(name)

    with TestClient(app) as c:
        _login(c)
        plain = c.get("/servers").text
    window = _card_window(plain, "lazy140-srv")
    assert 'data-name="lazy140a"' not in window
    assert 'data-name="lazy140b"' not in window
    assert 'name="share_user_ids"' not in window       # no grantees, no candidates
    assert "available — search to list them" in window  # the remainder hint stands in for the list

    with TestClient(app) as c:
        _login(c)
        q_html = c.get("/servers", params={"share_q": "lazy140a"}).text
    window = _card_window(q_html, "lazy140-srv")
    assert 'data-name="lazy140a"' in window
    assert 'data-name="lazy140b"' not in window


def test_users_search_endpoint_caps_ranks_and_excludes():
    """The picker's search source: ≤ CANDIDATE_LIMIT users, closest first, exclusions honoured
    in both the list and the remaining count."""
    for name in ("cap102a", "cap102b", "cap102c", "cap102d", "cap102e", "cap102f",
                 "rank102a", "k.rank102b", "zzrank102c"):
        _create_user(name)

    with TestClient(app) as c:
        _login(c)

        r = c.get("/users/search", params={"q": "cap102"})
        assert r.status_code == 200
        data = r.json()
        assert [u["name"] for u in data["users"]] == [
            "cap102a", "cap102b", "cap102c", "cap102d", "cap102e",
        ]
        assert data["remaining"] == 1  # cap102f matched but is past the cap

        # Ranking tiers: starts-with → word-start ('.') → plain substring.
        r = c.get("/users/search", params={"q": "rank102"})
        assert [u["name"] for u in r.json()["users"]] == [
            "rank102a", "k.rank102b", "zzrank102c",
        ]

        # exclude (the picker sends the card's owner + current chips) drops users from both.
        ids = [_user_id_by_name(n) for n in
               ("cap102a", "cap102b", "cap102c", "cap102d", "cap102e")]
        data = c.get("/users/search", params={"q": "cap102", "exclude": ids}).json()
        assert [u["name"] for u in data["users"]] == ["cap102f"]
        assert data["remaining"] == 0

    # Login required — the endpoint is no more revealing than the picker on the page itself.
    with TestClient(app) as c:
        assert c.get("/users/search", params={"q": "cap102"}).status_code == 401


def test_no_js_search_is_page_level_not_nested_in_a_card():
    """Nested <form> is invalid HTML (browsers ignore the inner form tag), so the no-JS user
    search is a page-level GET form outside every card's POST form — and ?share_q= re-ranks the
    shortlists it feeds."""
    _seed_server_and_user("noscript-srv", "noscriptpeer")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers", params={"share_q": "noscriptpeer"}).text

    assert 'class="picker-noscript"' in html
    assert html.count('class="picker-noscript"') == 1
    form_at = html.find('class="picker-noscript"')
    assert 'name="share_q"' in html[form_at:form_at + 400]
    # Positioned between the create-server form and the first card: after that form closed and
    # before any card opens, so it is not nested inside a POST form.
    create_form_end = html.find("</form>", html.find('action="/servers"'))
    assert -1 != create_form_end < form_at
    assert form_at < html.find('class="card server-card')
    # The search the form drives feeds each card's shortlist: the peer re-appears in the card.
    window = _card_window(html, "noscript-srv")
    assert 'data-name="noscriptpeer"' in window


def test_virtual_page_renders_searchable_picker():
    _seed_server_and_user("picker-virtual", "virtualpeer")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/virtual").text

        assert "data-share-picker" in html
        assert 'class="user-picker"' in html
        assert 'class="user-search"' in html
        assert "/static/share-picker.js" in html
        assert "user-picker-fallback" in html
        assert 'data-users-endpoint="/users/search"' in html
        assert 'class="picker-noscript"' in html

        # #102: candidates shortlist; the server-side search renders the peer.
        q_html = c.get("/virtual", params={"share_q": "virtualpeer"}).text

    assert 'data-name="virtualpeer"' in q_html
