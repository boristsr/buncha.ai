"""#247, part C: the session epoch — one lever that signs every browser out.

A signed-out browser used to need a secret rotation, which meant either killing sessions by hand or
leaving them alive because the rotated secret was still accepted. The epoch rides in every session
cookie and is checked on every read, so bumping it refuses cookies whose signature is still valid.
Covers the payload and its refusal rules, the admin action on the Settings page and the REST route,
`LLM_ROUTER_SESSION_EPOCH` at startup, and the credentials that must *not* be affected: client keys,
admin API tokens, and the `Setting` rows a settings reset wipes.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.auth.serializers import session_serializer
from llm_router.auth.session_epoch import bump_session_epoch, current_epoch, ensure_session_epoch
from llm_router.auth.sessions import SESSION_COOKIE, create_session_token, read_session_cookie
from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import ClientKey, KeyPriority, Setting, User

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- harness
@contextlib.contextmanager
def _session_epoch(value: str | None):
    """Set `LLM_ROUTER_SESSION_EPOCH` for the next boot, restoring it afterwards."""
    settings = get_settings()
    previous = settings.session_epoch
    settings.session_epoch = value or ""
    try:
        yield
    finally:
        settings.session_epoch = previous


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


def _epoch() -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            return await current_epoch(session)

    return asyncio.run(_go())


async def _client_key(user_id: int) -> str:
    from llm_router.auth.tokens import generate_client_key, hash_token

    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"key-{uuid.uuid4().hex[:8]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/settings")
    return client.cookies.get("lr_csrf")


def _admin_token(client: TestClient) -> str:
    created = client.post("/admin/api/v1/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}"})
    assert created.status_code == 201, created.text
    return created.json()["token"]


# --------------------------------------------------------------------------- the cookie's payload
def test_a_session_cookie_carries_the_epoch_it_was_issued_under():
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            epoch = await current_epoch(session)
            token = create_session_token(7, epoch)
            payload = session_serializer().loads(token)
            assert payload["ep"] == epoch
            # #276: the payload also carries the router's own issue stamp, which is what the
            # account's session cut-off is compared against. Itsdangerous's signature timestamp is
            # whole seconds, so a cookie minted in the same second as a password change would look
            # exactly as old as the cut-off and be refused.
            assert isinstance(payload["iat"], float)
            uid, issued_at = await read_session_cookie(token, epoch)
            assert uid == 7
            assert issued_at.timestamp() == payload["iat"]

    asyncio.run(_go())


def test_a_cookie_on_another_epoch_is_refused_though_its_signature_is_valid():
    """The point of the epoch: a valid signature is not enough after a global sign-out."""
    token = create_session_token(7, 3)
    assert session_serializer().loads(token)["uid"] == 7  # still signed, still verifiable
    assert asyncio.run(read_session_cookie(token, 4)) is None
    resolved = asyncio.run(read_session_cookie(token, 3))
    assert resolved is not None and resolved[0] == 7


def test_a_cookie_from_before_the_epoch_existed_is_refused():
    """Upgrading introduces the epoch: a payload without one stops working, which is the safe way
    to fail — an instance cannot keep serving sessions it can no longer invalidate."""
    legacy = session_serializer().dumps({"uid": 7})
    assert asyncio.run(read_session_cookie(legacy, 0)) is None


def test_bumping_the_epoch_invalidates_a_live_session():
    admin = asyncio.run(_admin_id())
    async def _go() -> tuple[int, int]:
        factory = get_session_factory()
        async with factory() as session:
            before = await current_epoch(session)
            token = create_session_token(admin, before)
            resolved = await read_session_cookie(token, before)
            assert resolved is not None and resolved[0] == admin
            after = await bump_session_epoch(session)
            assert await read_session_cookie(token, after) is None
            return before, after

    before, after = asyncio.run(_go())
    assert after == before + 1


# --------------------------------------------------------------------------- the admin surfaces
def test_the_admin_action_signs_every_browser_out_and_leaves_the_caller_signed_out_too():
    admin = asyncio.run(_admin_id())
    with TestClient(router_app) as client:
        _login(client)
        before = _epoch()
        stale = create_session_token(admin, before)  # another browser, holding a live cookie
        r = client.post("/settings/session-epoch", data={"csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"  # not back to Settings: the caller is signed out
        assert client.get("/admin/api/v1/me").status_code == 401  # the acting admin too
        other = TestClient(router_app)
        other.cookies.set(SESSION_COOKIE, stale)
        assert other.get("/admin/api/v1/me").status_code == 401
        assert _epoch() == before + 1
        page = client.get("/login").text
        assert "signed out" in page.lower()
        # And signing back in works: the fresh cookie carries the new epoch.
        _login(client)
        assert client.get("/admin/api/v1/me").status_code == 200


def test_the_rest_route_reports_and_bumps_the_epoch_for_scripts():
    admin = asyncio.run(_admin_id())
    with TestClient(router_app) as client:
        _login(client)
        token = _admin_token(client)
        bearer = {"authorization": f"Bearer {token}"}
        before = client.get("/admin/api/v1/session-epoch", headers=bearer)
        assert before.status_code == 200
        assert before.json()["epoch"] == _epoch()
        bumped = client.post("/admin/api/v1/session-epoch", headers=bearer)
        assert bumped.status_code == 200
        assert bumped.json() == {"epoch": before.json()["epoch"] + 1, "browsers_signed_out": True}
        assert _epoch() == bumped.json()["epoch"]
        # A browser session issued before the bump is now refused...
        stale = TestClient(router_app)
        stale.cookies.set(SESSION_COOKIE, create_session_token(admin, before.json()["epoch"]))
        assert stale.get("/admin/api/v1/me").status_code == 401
        # ...while the admin API token that performed the bump still authenticates: the epoch
        # governs browser sessions, not bearer credentials.
        assert client.get("/admin/api/v1/me", headers=bearer).status_code == 200


def test_a_client_key_still_works_after_a_global_sign_out():
    """Inference must keep flowing when browsers are signed out — that is the whole separation."""
    admin = asyncio.run(_admin_id())
    raw = asyncio.run(_client_key(admin))
    with TestClient(router_app) as client:
        _login(client)
        client.post("/settings/session-epoch", data={"csrf_token": _csrf(client)},
                    follow_redirects=False)
        r = client.post(
            "/v1/chat/completions", headers={"authorization": f"Bearer {raw}"},
            json={"model": f"none-{uuid.uuid4().hex[:8]}",
                  "messages": [{"role": "user", "content": "hi"}]},
        )
    assert r.status_code == 404  # model_not_found: the key authenticated, there is simply no model
    assert "authentication" not in r.text.lower()


def test_a_settings_reset_does_not_reset_the_epoch():
    """Why the epoch is its own table: `reset_runtime_settings()` deletes every `Setting` row."""
    before = _epoch()
    with TestClient(router_app) as client:
        _login(client)
        client.post("/settings/session-epoch", data={"csrf_token": _csrf(client)},
                    follow_redirects=False)
        bumped = _epoch()
        _login(client)
        r = client.post("/settings/reset", data={"csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303
    assert bumped == before + 1
    assert _epoch() == bumped
    async def _no_epoch_row() -> None:
        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.exec(select(Setting))).all()
        assert not any(row.key == "session_epoch" for row in rows)

    asyncio.run(_no_epoch_row())


def test_the_settings_page_shows_the_epoch_and_the_sign_out_action():
    with TestClient(router_app) as client:
        _login(client)
        page = client.get("/settings").text
    assert "Browser sessions" in page
    assert "Sign every browser out now" in page
    assert "Client keys, admin API tokens and tunnel agent connections" in page
    assert f"<code>{_epoch()}</code>" in page


# --------------------------------------------------------------------------- startup: LLM_ROUTER_SESSION_EPOCH
def test_an_unchanged_environment_does_not_sign_anyone_out_at_boot():
    with _session_epoch(None):
        before = _epoch()
        with TestClient(router_app):
            pass
        assert _epoch() == before


def test_a_new_epoch_value_in_the_environment_signs_everyone_out_at_boot():
    with _session_epoch(f"rotation-{uuid.uuid4().hex[:8]}"):
        before = _epoch()
        with TestClient(router_app) as app:
            stale = TestClient(router_app)  # boots too, with the same env — so it bumps as well
            stale.cookies.set(SESSION_COOKIE, create_session_token(1, before))
            assert stale.get("/admin/api/v1/me").status_code == 401
            assert app.get("/login").status_code == 200  # the sign-out does not break the UI itself
            assert _epoch() >= before + 1


def test_restarting_with_the_same_epoch_value_changes_nothing():
    value = f"rotation-{uuid.uuid4().hex[:8]}"
    with _session_epoch(value):
        first = _epoch()
        with TestClient(router_app):
            pass
        assert _epoch() == first + 1
        second = _epoch()
        with TestClient(router_app):
            pass
        assert _epoch() == second  # already applied: a reboot is not another sign-out
        # Changing the value is a new sign-out — which is how a second rotation forces one.
        with _session_epoch(f"next-{uuid.uuid4().hex[:8]}"):
            with TestClient(router_app):
                pass
            assert _epoch() == second + 1


def test_ensure_session_epoch_only_applies_a_value_it_has_not_seen():
    async def _go() -> list[int]:
        factory = get_session_factory()
        seen: list[int] = []
        async with factory() as session:
            seen.append(await ensure_session_epoch(session, None))
            seen.append(await ensure_session_epoch(session, "value-one"))
            seen.append(await ensure_session_epoch(session, "value-one"))
            seen.append(await ensure_session_epoch(session, "value-two"))
        assert seen == [seen[0], seen[0] + 1, seen[0] + 1, seen[0] + 2]
        return seen

    asyncio.run(_go())
