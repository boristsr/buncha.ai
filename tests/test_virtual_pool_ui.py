"""Virtual-model pool editor UI (#36).

The pool is now a per-model item list rather than a plain textarea: each model has a ✕ remove
button, can be dragged to reorder (list order == routing priority), and is highlighted when its
server/model is offline or unknown. The visible list is the source of truth; a hidden textarea
mirrors it in list order so the existing server-side handler (which parses `entries` line by line)
is unchanged.

These tests exercise the server-rendered side: the per-item controls, the offline / unknown
highlight (driven by resolve_candidates_full, reusing the #32 503-vs-404 distinction), the ordered
hidden textarea, and that a shared (read-only) profile renders without edit controls.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _ensure_schema():
    with TestClient(app):
        yield


# --------------------------------------------------------------------------- seeding helpers
def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _make_user(username: str, password: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            u = User(username=username, password_hash=hash_password(password),
                     is_admin=False, is_active=True)
            s.add(u)
            await s.commit()
            await s.refresh(u)
            return u.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int, scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, share_scope=scope)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=server_id, model_id=model_id))
            await s.commit()

    asyncio.run(_go())


def _set_status(server_id: int, status: ServerStatus) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            srv.status = status
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _seed_profile(owner_id: int, name: str, entries: list[str],
                  scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            p = VirtualProfile(owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                               entries_json=json.dumps([{"model": m} for m in entries]),
                               share_scope=scope)
            s.add(p)
            await s.commit()
            await s.refresh(p)
            return p.id

    return asyncio.run(_go())


def _cleanup(server_ids: list[int], profile_ids: list[int], user_ids: list[int]) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for sid in server_ids:
                for sm in (await s.exec(select(ServerModel).where(ServerModel.server_id == sid))).all():
                    await s.delete(sm)
                srv = await s.get(Server, sid)
                if srv:
                    await s.delete(srv)
            for pid in profile_ids:
                p = await s.get(VirtualProfile, pid)
                if p:
                    await s.delete(p)
            for uid in user_ids:
                u = await s.get(User, uid)
                if u:
                    await s.delete(u)
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- web helpers
def _login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": username, "password": password,
                                    "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303


def _virtual_html(client: TestClient) -> str:
    return client.get("/virtual").text


def _css() -> str:
    with TestClient(app) as c:
        css = c.get("/static/style.css").text
    assert css, "the stylesheet is not served"
    return css


def _rule(css: str, selector: str) -> str:
    m = re.search(re.escape(selector) + r" \{([^}]*)\}", css)
    assert m, f"the {selector} rule is gone from the stylesheet"
    return m.group(1)


def _item_class(html: str, model: str) -> str | None:
    """The extra classes on a rendered pool item ("" for a plain live item), or None if absent."""
    m = re.search(r'<li class="pool-item([^"]*)"[^>]*data-model="' + re.escape(model) + '"', html)
    return m.group(1) if m else None


# --------------------------------------------------------------------------- tests
def test_pool_renders_per_model_items_with_controls():
    """Each pool entry becomes a draggable item with a ✕ remove button and a hidden ordered textarea."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    live = _seed_server(f"live-{tag}", admin)
    _seed_model(live, f"ok-{tag}")
    pid = _seed_profile(admin, f"mix-{tag}", [f"live-{tag}/ok-{tag}"])
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)

        model = f"live-{tag}/ok-{tag}"
        assert _item_class(html, model) == ""                       # live item: no offline/unknown class
        assert f'data-model="{model}"' in html
        assert 'draggable="true"' in html
        assert 'aria-label="Remove ' in html                        # per-model ✕ button
        # #70: touch/keyboard-safe reorder buttons on every editable row.
        assert 'class="pool-move pool-move-up"' in html
        assert 'class="pool-move pool-move-down"' in html
        assert 'aria-label="Move ' in html
        assert 'name="entries" class="pool-data" hidden' in html   # hidden mirror textarea
        assert "data-pool-list" in html
    finally:
        _cleanup([live], [pid], [])


def test_the_model_picker_is_searchable_and_still_submits_the_select():
    """#711: the picker filters the catalogue as you type, and the `<select>` stays the control.

    A pool over a long catalogue was a scroll-and-squint: the only way to reach `qwen3-32b` in a list
    of two hundred ids was to find it by eye. The picker now carries a search box that filters the
    already-rendered catalogue by case-insensitive substring, ranked exact, then prefix, then
    substring — the order `_share_candidates()` ranks usernames in (#241), because an id is a slug an
    operator half-remembers.

    What this pins is the half the server owns, because the filtering itself is `pool-editor.js`'s:
    the box exists, the catalogue is still rendered as the select's options for it to filter, and the
    select is still what a browser without JavaScript submits. A search box that replaced the select
    would satisfy the ask and break the no-JS path, so the two are asserted together.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    srv = _seed_server(f"srch-{tag}", admin)
    for name in (f"qwen3-32b-{tag}", f"gemma-4-{tag}", f"qwen2-7b-{tag}"):
        _seed_model(srv, name)
    pid = _seed_profile(admin, f"srchpool-{tag}", [])
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)

        # The search box, labelled and wired to the list it controls.
        assert 'class="model-search"' in html
        assert 'type="search"' in html
        assert "Search models…" in html
        assert 'aria-label="Search models to add to the pool"' in html
        assert "data-model-picker" in html
        # The match count is a live region, so a screen reader hears how many ids answered.
        assert "data-model-match-count" in html
        assert 'aria-live="polite"' in html

        # The catalogue is still the select's options: that is what the filter reads, and what a
        # no-JS browser submits. Every seeded id is offered, placeholder first — and offered as the
        # prefixed `server/model` id, which is what a pool entry may pin to one server (#99's
        # availability filter is why only available models appear at all).
        assert '<select class="model-add"' in html
        for name in (f"qwen3-32b-{tag}", f"gemma-4-{tag}", f"qwen2-7b-{tag}"):
            assert f'value="srch-{tag}/{name}"' in html
        assert 'value="">Add a known model…</option>' in html

        # The typed-id box survives: the search narrows *known* models, and an id the router has
        # never seen is still addable. That is the escape hatch the empty-match message points at.
        assert 'class="model-add-custom"' in html
        assert "or type a model id" in html
    finally:
        _cleanup([srv], [pid], [])


def test_the_search_box_is_absent_when_no_model_is_known():
    """No catalogue means nothing to search, so the box is not rendered rather than rendered inert.

    An operator with no servers yet sees the typed-id path and the "no models discovered" line. A
    search box over an empty list would be a control that can only ever say "no matches", which is
    the shape #671's greyed fields were about: a control that promises an action the page cannot take.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    pid = _seed_profile(admin, f"empty-{tag}", [])
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)
        # Other tests seed models for this admin, so assert on the page's own empty-state copy and
        # that the picker's scaffolding is present only alongside a catalogue.
        if "No models discovered on your servers yet" in html:
            assert 'class="model-search"' not in html
            assert "data-model-match-count" not in html
        else:
            assert 'class="model-search"' in html
    finally:
        _cleanup([], [pid], [])


def test_the_picker_client_filters_without_an_endpoint_and_ranks_like_the_server():
    """#711's client half: the filter reads the rendered options, and ranks them the way #241 does.

    The catalogue is already on the page, so a search here must not grow a round trip — the same
    argument #102 made for the user picker, arrived at from the other direction (that one needed an
    endpoint because a router may hold hundreds of users; this one does not, because the model list
    is already rendered for the select). Two things are worth pinning in the served source: that no
    fetch appears, and that the ranking is exact, then prefix, then substring, because that order is
    what puts the id the operator can see at the top of a two-hundred-model list.
    """
    with TestClient(app) as c:
        body = c.get("/static/pool-editor.js").text

    assert "function rankModel(model, q)" in body
    assert "if (id === q) return 0" in body            # exact first, like _share_candidates() (#241)
    assert "if (id.indexOf(q) === 0) return 1" in body  # then prefix
    assert "if (id.indexOf(q) !== -1) return 2" in body  # then substring
    assert "return -1" in body                          # and nothing else matches at all

    # The catalogue comes from the select's own options, not from a request.
    assert "sel.options" in body
    # No endpoint: this filter is over what the page already rendered.
    assert "fetch(" not in body, "the model search grew a round trip it does not need"

    # Choosing a match writes the select, which is what makes the Add button record a *known* model
    # rather than a typed one — the distinction `addModel`'s second argument carries.
    assert "sel.value = model" in body
    # The select stops being a second control once the script runs, but it is a *mirror*, not a
    # removal: the class is added by the script and never by the template, so a browser without the
    # script still has the dropdown to submit. Asserting the template side is what keeps that true.
    assert "is-filtered" in body
    # The list closes on a blur delayed past the mousedown that picks a match, or picking one would
    # never land: the click fires after the list is already gone.
    assert "mousedown" in body
    # And an id with no match is not a dead end — the typed box takes it.
    assert "model-add-custom" in body


def test_the_template_never_hides_the_dropdown_itself():
    """#711's no-JS path: the mirror class comes from the script, so a page without it keeps a dropdown.

    The search box is the control a scripted browser sees, and two ways to pick one model id side by
    side is the confusion #671 was about — so the script collapses the select. If the *template* were
    the one to hide it, a browser that never ran the script would get a page with a search box that
    does nothing and a dropdown that is not there: the ask satisfied, the form broken. The class is
    therefore JS's to add, and this is the assertion that says so.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    srv = _seed_server(f"mirror-{tag}", admin)
    _seed_model(srv, f"kept-{tag}")
    pid = _seed_profile(admin, f"mirrorpool-{tag}", [])
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)
        # A catalogue is present, so the search box is rendered too: this is the page where the two
        # controls would collide if the template hid either one.
        assert 'class="model-search"' in html
        assert "is-filtered" not in html, (
            "the template hid the dropdown; a browser without the script would have neither control"
        )
        # The dropdown and its options are still served, which is what the script mirrors and what a
        # no-JS submit carries.
        assert '<select class="model-add"' in html
        assert f'value="mirror-{tag}/kept-{tag}"' in html
    finally:
        _cleanup([srv], [pid], [])


def test_offline_and_unknown_entries_are_highlighted():
    """A model cached only on a degraded server is flagged offline; an unknown id is flagged unknown."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    live = _seed_server(f"live-{tag}", admin)
    dead = _seed_server(f"dead-{tag}", admin)
    _seed_model(live, f"ok-{tag}")
    _seed_model(dead, f"gone-{tag}")
    _set_status(dead, ServerStatus.degraded)                        # known but unavailable → offline
    entries = [f"live-{tag}/ok-{tag}", f"dead-{tag}/gone-{tag}", f"ghost-{tag}"]
    pid = _seed_profile(admin, f"mix-{tag}", entries)
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)

        assert _item_class(html, f"live-{tag}/ok-{tag}") == ""          # live → no flag
        assert _item_class(html, f"dead-{tag}/gone-{tag}") == " is-offline"
        assert _item_class(html, f"ghost-{tag}") == " is-unknown"
        assert "status-offline" in html                                  # red badge on the offline item
        assert "status-degraded" in html                                 # amber badge on the unknown item

        # The hidden textarea holds the pool in list order (the submit contract is unchanged).
        areas = re.findall(
            r'<textarea name="entries" class="pool-data" hidden>(.*?)</textarea>', html, re.S
        )
        assert "\n".join(entries) in areas
    finally:
        _cleanup([live, dead], [pid], [])


def test_readonly_shared_profile_has_no_edit_controls():
    """A profile shared to another user renders as a read-only list: no ✕ buttons, no drag handles."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    viewer_pw = "viewerpassw0rd"
    viewer = _make_user(f"viewer-{tag}", viewer_pw)
    srv = _seed_server(f"ro-{tag}", admin, ShareScope.all)          # shared to everyone
    _seed_model(srv, f"m-{tag}")
    pid = _seed_profile(admin, f"ro-{tag}", [f"ro-{tag}/m-{tag}"], ShareScope.all)
    try:
        with TestClient(app) as c:
            _login(c, f"viewer-{tag}", viewer_pw)
            html = _virtual_html(c)

        assert "pool-readonly" in html                               # read-only list variant
        assert 'class="pool-remove"' not in html                    # no per-model remove buttons
        assert 'draggable="true"' not in html                       # not reorderable by a non-owner
        # Server-rendered reorder buttons (class="pool-move …") are absent; the shared script text
        # still mentions the class names, so match the attribute form the server emits.
        assert 'class="pool-move' not in html
        assert f'ro-{tag}/m-{tag}' in html                          # the pool is still visible
    finally:
        _cleanup([srv], [pid], [viewer])


def test_deleted_profiles_render_badged_in_collapsed_section():
    """#168 gap 2: the web page keeps tombstones visible.

    A deleted pool lands in its own badged, collapsed section below the live cards
    (the #95 server-page design) — never as a live card: the name, id, and pool stay
    recognizable, but no edit form, share picker, or delete form is rendered for it.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    name = f"g2web-{tag}"
    pid = _seed_profile(admin, name, [f"g2wm-{tag}"])
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)
            assert f'action="/virtual/{pid}"' in html              # live editable card first
            r = c.post(f"/virtual/{pid}/delete",
                       data={"csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
            assert r.status_code == 303

            html = _virtual_html(c)
            assert 'class="deleted-profiles"' in html              # the tombstone section exists
            assert "Deleted profiles (" in html
            assert f"<strong>{name}</strong>" in html              # badged by name…
            assert f'<span class="id-tag">#{pid}</span>' in html  # …and id, still recognizable
            assert 'status-offline">deleted' in html              # the deleted badge
            # Immutable: no form is ever rendered for a tombstone.
            assert f'action="/virtual/{pid}"' not in html
            assert f'action="/virtual/{pid}/delete"' not in html
    finally:
        _cleanup([], [pid], [])


# --------------------------------------------------------------------------- #916: the card contains, spaces, and says less
def test_the_profiles_page_contains_its_content_at_the_longest_model_id():
    """#916 overflow regression: at the longest model id the seed offers, the row, both add
    controls, the toggle and the hint stay inside the card.

    Pinned as a contract, not a rendering (`test_tablet_layout.py` states the same rule): the
    containment lives on the container, not per row. `.pool` is a flex item of the card's form, and
    a flex item's default `min-width: auto` lets its min-content — one long id in a `.pool-item`
    row — prop the whole form wider than the card, so every child laid out past the card's edge.
    `min-width: 0` on the container lets the row shrink and `.pool-model`'s `overflow-wrap:
    anywhere` wraps the id; measured in a browser at 1440 px with the ticket's id seeded, the
    card's scrollWidth equals its clientWidth and no element escapes it.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    long_id = f"box-anon/qwen3.8-flash-next-unsloth-ud-iq4_xs-{tag}"
    live = _seed_server(f"long-{tag}", admin)
    _seed_model(live, long_id.split("/", 1)[1])
    pid = _seed_profile(admin, f"long-{tag}", [f"box-anon/{long_id.split('/', 1)[1]}"])
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)

        public = f"box-anon/{long_id.split('/', 1)[1]}"
        assert f'data-model="{public}"' in html                     # the long row rendered
        assert "min-width: 0" in _rule(_css(), ".pool")             # the container may shrink…
        assert "overflow-wrap: anywhere" in _rule(_css(), ".pool-model")  # …and the id wraps
    finally:
        _cleanup([live], [pid], [])


def test_the_stacked_profile_cards_carry_a_row_gap():
    """#916: stacked profile cards are a list, and the list carries the gap between them.

    The page's rhythm is the `<h2>`; N cards under one h2 stacked flush without a rule of their
    own. Structurally the cards sit inside one `.card-list` wrapper, and the stylesheet gives that
    list a row gap.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    pids = [_seed_profile(admin, f"gap-{tag}-{i}", []) for i in range(2)]
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)

        assert html.count('class="card-list"') == 1                 # one list, not a per-card margin
        assert "gap:" in _rule(_css(), ".card-list")                # the list carries the gap
    finally:
        _cleanup([], pids, [])


def test_the_pool_hint_is_two_sentences_and_the_re_ranking_moves_behind_a_disclosure():
    """#916: the maintainer's ruling is that the cards carry too much prose — the actionable core
    stays on two sentences and the rest moves behind the #144 disclosure shape.

    The cut is re-pinned where it now lives (#815's rule, so a cut is not a deletion): the core
    still says order decides the first choice for preferred_order/custom, that any/fastest re-rank and that an
    avoided machine goes last whatever the strategy, and how to reorder and remove; the disclosure
    body still says the warm-model / free-slots / live-Tok/s mechanism and the ruling that order
    chooses who is tried first among the machines that can answer.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    pid = _seed_profile(admin, f"prose-{tag}", [])
    try:
        with TestClient(app) as c:
            _login(c)
            html = _virtual_html(c)

        m = re.search(r'<small class="hint">([^<]*Pool order decides[^<]*)</small>', html)
        assert m, "the pool hint is gone"
        hint = m.group(1)
        sentences = [s for s in re.split(r"(?<=[.!?])\s+", hint.strip()) if s]
        assert len(sentences) <= 2, f"the pool hint is {len(sentences)} sentences: {hint!r}"
        for kept in ("first choice", "`preferred_order` and `custom`", "re-rank", "avoiding",
                     "Drag to reorder", "removes just that model"):
            assert kept in hint, f"the cut dropped the core point {kept!r}"

        d = re.search(r'<details class="stats-more">\s*<summary>([^<]*)</summary>\s*<p[^>]*>([^<]*)</p>',
                      html)
        assert d, "the re-ranking explanation did not move behind a disclosure"
        assert d.group(1) == "How pool re-ranking works"
        for moved in ("warm model", "free slots", "tokens per second",
                      "tried first among the machines that can answer"):
            assert moved in d.group(2), f"the disclosure lost {moved!r}"
    finally:
        _cleanup([], [pid], [])
