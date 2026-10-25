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

from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectMode,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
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
