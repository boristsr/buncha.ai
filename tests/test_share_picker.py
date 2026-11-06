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
candidate checkboxes at all (grantees + a hint only), so the empty picker box lists nobody; a
search renders the closest matches, capped the same way, and the picker's search box starts
pre-filled from `share_q`.

#241 narrowed what that search may reveal, and the tests below pin the three rules: a query
shorter than MIN_SEARCH_LEN answers nobody and no count (a one- or two-character query was a
prefix drill that walked the user table out letter by letter), the further-match count is an
admin's figure so a normal owner's card carries `data-more` (a yes/no) and an empty
`data-remaining` instead, and ranking — exact match, then prefix, then substring — runs inside the
query, so the closest name is no longer bounded by the alphabetically-first 200 matches.
"""
from __future__ import annotations

import asyncio
import os
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, User
from llm_router.security import hash_password

# Long set (#354): 7.5 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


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


def _login_as(client: TestClient, username: str, password: str = "peerpassword") -> None:
    """Log a normal (non-admin) account in — a share picker has to work for a plain server owner."""
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"login failed for {username}"


def _owned_server(username: str, name: str) -> int:
    """A server owned by `username`, inserted directly (every create path assigns the caller)."""
    owner = _user_id_by_name(username)

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(owner_id=owner, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None
            return srv.id

    return asyncio.run(_go())


def _bulk_active_users(names: list[str]) -> None:
    """Insert accounts directly — one shared hash, one transaction — so a test can build a user
    table past a fetch window without hashing hundreds of passwords."""
    digest = hash_password("peerpassword")

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            for username in names:
                session.add(User(username=username, password_hash=digest, is_active=True))
            await session.commit()

    asyncio.run(_go())


def _drop_users(names: list[str]) -> None:
    """Remove what a test bulk-inserted, so the shared test database is left as it was found."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            await session.exec(delete(User).where(User.username.in_(names)))
            await session.commit()

    asyncio.run(_go())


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


# --------------------------------------------------------------------------- #241: what a search may reveal
def test_a_query_below_the_minimum_answers_nobody():
    """#241: one or two characters is a prefix drill, not a search. Below MIN_SEARCH_LEN the
    source answers no names and no count, so an account cannot walk the user table out letter by
    letter — and the page says the minimum instead of showing an empty result."""
    _seed_server_and_user("min241-srv", "min241peer")
    with TestClient(app) as c:
        _login(c)
        for q in ("s", "sh"):
            data = c.get("/users/search", params={"q": q}).json()
            assert data["users"] == [] and data["remaining"] is None
            assert data["truncated"] is False and data["reason"] == "too_short"
        # The minimum itself works: three characters searches again.
        names = [u["name"] for u in c.get("/users/search", params={"q": "min"}).json()["users"]]
        assert "min241peer" in names
        page = c.get("/servers", params={"share_q": "sh"}).text

    assert "A search needs at least 3 characters." in page
    assert 'data-name="min241peer"' not in _card_window(page, "min241-srv")


def test_the_further_match_count_is_an_admins_number():
    """#241: how many accounts a search could find is the size of the user base, so a normal
    owner's card answers a yes/no instead of a number, and the endpoint withholds `remaining`
    from them while an operator who runs the fleet still reads it."""
    _create_user("own241user")
    _owned_server("own241user", "count241-srv")
    for name in ("count241a", "count241b", "count241c", "count241d", "count241e", "count241f"):
        _create_user(name)

    with TestClient(app) as o:
        _login_as(o, "own241user")
        empty = _card_window(o.get("/servers").text, "count241-srv")
        assert 'data-remaining=""' in empty           # withheld, not zero
        assert 'data-more="true"' in empty            # there is somebody to find
        assert "Other users available — type a username to search" in empty
        assert "other user" not in empty              # no count to read off the card

        # A search past the shortlist says there is more, never how much.
        searched = _card_window(
            o.get("/servers", params={"share_q": "count241"}).text, "count241-srv"
        )
        assert searched.count('name="share_user_ids"') == 5
        assert 'data-name="count241f"' not in searched
        assert 'data-remaining=""' in searched and 'data-more="true"' in searched
        assert "More matching users — keep typing to narrow" in searched
        assert "+1 more" not in searched

        data = o.get("/users/search", params={"q": "count241"}).json()
        assert [u["name"] for u in data["users"]] == [
            "count241a", "count241b", "count241c", "count241d", "count241e",
        ]
        assert data["remaining"] is None and data["truncated"] is True
        assert o.get("/users/search", params={"q": ""}).json()["remaining"] is None

    with TestClient(app) as c:
        _login(c)  # an admin runs the fleet, so the count is theirs to read
        empty = _card_window(c.get("/servers").text, "count241-srv")
        assert re.search(r'data-remaining="\d+"', empty), "an admin lost the count"
        assert "available — search to list them" in empty
        data = c.get("/users/search", params={"q": "count241"}).json()
        assert data["remaining"] == 1 and data["truncated"] is True


def test_an_exact_username_match_is_listed_first():
    """#241: the account whose name you typed exactly is the one you mean, so it leads the
    shortlist ahead of names that merely start with or contain the query, and a case difference
    does not lose it."""
    for name in ("midexact241", "exact241son", "exact241"):
        _create_user(name)  # alphabetical insertion order, so rank is what re-orders them

    with TestClient(app) as c:
        _login(c)
        names = [u["name"] for u in c.get("/users/search", params={"q": "exact241"}).json()["users"]]
        assert names == ["exact241", "exact241son", "midexact241"]
        # Case-insensitive exact match, same tier.
        names = [u["name"] for u in c.get("/users/search", params={"q": "EXACT241"}).json()["users"]]
        assert names[0] == "exact241"


def test_the_closest_match_is_not_bounded_by_a_fetch_window():
    """#241's bound: ranking used to run on the alphabetically-first 200 matches, so the exact
    name could be missing while the count still read true. Ranking is now part of the query, so
    an exact match buried past the 200th alphabetical row is still returned first."""
    buried = [f"a{i:04d}buried241" for i in range(210)]  # all sort before the exact name
    _bulk_active_users(buried)
    try:
        _create_user("buried241")  # the exact match, alphabetically last of the matches
        with TestClient(app) as c:
            _login(c)
            data = c.get("/users/search", params={"q": "buried241"}).json()
        assert data["users"][0]["name"] == "buried241"
        assert len(data["users"]) == 5
        assert data["remaining"] == 210 - 4  # the rest of the matches, counted exactly
    finally:
        _drop_users(buried)


def test_the_picker_client_mirrors_the_minimum_and_the_countless_note():
    """The served picker script has to hold the same rules: it never fetches a query the endpoint
    refuses, an withheld count is not read as zero, and a truncated shortlist without a number
    still says so."""
    with TestClient(app) as c:
        js = c.get("/static/share-picker.js")
        assert js.status_code == 200
        body = js.text

    assert "MIN_SEARCH = 3" in body                    # mirrors MIN_SEARCH_LEN
    assert "q.length < MIN_SEARCH" in body             # no fetch, and no optimistic matches
    assert 'data-more' in body                         # the yes/no that replaces the count
    assert 'remainingSeed === null' in body            # withheld is not zero
    assert "More matching users — keep typing to narrow" in body
    assert "if (name === q) return 0" in body          # exact first, like the server's ranking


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
