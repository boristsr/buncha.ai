"""#953: a chunked admin body used to be readable in whole by the routes that guard their own size.

`AdminBodyFloor` (#600) bounds every admin-surface body before FastAPI parses it, but it **exempted** the
routes that already answer a size refusal in their own shape — `/settings`, `/model-params/{row_id}`,
`/admin/api/v1/config*`, and the public forms — on the reasoning that their ceilings are tighter. Those
routes decided their ceiling from `announced_body_too_large()`, which reads one header:

```python
announced = request.headers.get("content-length")
```

`Transfer-Encoding: chunked` sends no `Content-Length`. So on the exempt paths the check was vacuous and
the handler then read everything: `await request.form()` on `/settings` and `/model-params/{row_id}`,
`await request.body()` on both config imports. The review's M3, and #448's measurement of what Starlette's
parser defaults cost — 546 MB resident for one 500-field post on a 3.5 GB box — is the failure mode.

The fix is not a second guard. The floor already reads a chunked body and stops at the ceiling; what it
lacked was a way to tell the route what it measured. It now reads every admin body, leaves
`buncha_admin_body_bytes` and `buncha_admin_body_over_ceiling` on the scope, and `body_too_large()` is the
helper those routes ask. Their sentences stay theirs; the read stops being open-ended.

The tests are at two levels because the claim is at two levels. The ASGI cases measure how many bytes the
request channel was actually pulled through — that is the memory claim, and no HTTP test can see it. The
route cases pin that the *wording* each route owns is still the answer (a 413 with the import detail, a
flash on the page) rather than the floor's generic envelope, and that a legitimate chunked form still
parses.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from starlette.requests import Request

from buncha_ai import models
from buncha_ai.admin.body_guard import (
    MAX_ADMIN_BODY_BYTES,
    MAX_PUBLIC_FORM_BYTES,
    MEASURED_BYTES_SCOPE_KEY,
    OVER_CEILING_SCOPE_KEY,
    AdminBodyFloor,
    body_too_large,
)
from buncha_ai.auth.flash import FLASH_COOKIE
from buncha_ai.auth.serializers import flash_serializer
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
CHUNK = 64 * 1024


def _stream(total: int):
    """A request body that cannot announce its length: what `Transfer-Encoding: chunked` delivers."""
    sent = 0
    while sent < total:
        n = min(CHUNK, total - sent)
        sent += n
        yield b"x" * n


def _scope(path: str, method: str = "POST", headers: list[tuple[bytes, bytes]] | None = None) -> dict:
    return {"type": "http", "method": method, "path": path, "headers": headers or [],
            "query_string": b""}


def _run_floor(path: str, total: int, method: str = "POST") -> dict[str, Any]:
    """Drive `AdminBodyFloor` directly and report what the request channel gave it.

    `pulled` is the memory claim: bytes taken from the sender. `body_len` is what the route behind the
    guard saw, which has to be the whole body for anything under the ceiling.
    """
    pulled = 0

    async def receive() -> dict[str, Any]:
        nonlocal pulled
        if pulled >= total:
            return {"type": "http.request", "body": b"", "more_body": False}
        n = min(CHUNK, total - pulled)
        pulled += n
        return {"type": "http.request", "body": b"x" * n, "more_body": True}

    seen: dict[str, Any] = {}

    async def downstream(scope: dict, rec: Any, send: Any) -> None:
        body = b""
        while True:
            message = await rec()
            if message["type"] != "http.request":
                break
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        seen["body_len"] = len(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def send(_message: dict) -> None:
        return None

    scope = _scope(path, method)
    asyncio.run(AdminBodyFloor(downstream)(scope, receive, send))
    seen["pulled"] = pulled
    seen["measured"] = scope.get(MEASURED_BYTES_SCOPE_KEY)
    seen["over"] = scope.get(OVER_CEILING_SCOPE_KEY)
    request = Request(scope, receive)
    seen["too_large"] = body_too_large(request)
    seen["too_large_public"] = body_too_large(request, MAX_PUBLIC_FORM_BYTES)
    return seen


# --------------------------------------------------------------------------- the floor reads the exempt paths
@pytest.mark.parametrize("path", ["/settings", "/model-params/7", "/admin/api/v1/config",
                                  "/admin/api/v1/config/account"])
def test_a_chunked_body_for_a_self_guarded_path_is_stopped_at_the_ceiling(path: str) -> None:
    """Eight megabytes posted with no length: at most the ceiling plus one chunk is ever read."""
    seen = _run_floor(path, 8 * 1024 * 1024)
    assert seen["over"] is True, path
    assert seen["pulled"] <= MAX_ADMIN_BODY_BYTES + CHUNK, (path, seen["pulled"])
    assert seen["too_large"] is True, path


def test_a_public_form_ceiling_is_measured_not_announced() -> None:
    """/login answers with its own 512 KB sentence, so it needs a measured size to answer with.

    1 MiB is over the public form's ceiling and under the floor's, so the floor must not answer it — the
    route's own wording is the better one — and `body_too_large` at the public limit must still be True.
    """
    over = _run_floor("/login", 1024 * 1024)
    under = _run_floor("/login", 200)
    assert over["over"] is False and over["measured"] == 1024 * 1024
    assert over["too_large"] is False
    assert over["too_large_public"] is True
    assert under["measured"] == 200
    assert under["too_large_public"] is False


def test_a_small_chunked_body_is_replayed_whole() -> None:
    """The replay is why a chunked form still parses: the route must see every byte, in order."""
    seen = _run_floor("/settings", 1_000)
    assert seen["over"] is False
    assert seen["body_len"] == 1_000


def test_an_announced_size_above_the_ceiling_still_refuses_before_any_byte() -> None:
    """#258's header path is untouched on a path the floor answers for."""
    pulled = 0

    async def receive() -> dict[str, Any]:
        nonlocal pulled
        pulled += CHUNK
        return {"type": "http.request", "body": b"x" * CHUNK, "more_body": True}

    async def downstream(scope: dict, rec: Any, send: Any) -> None:
        raise AssertionError("the handler must not run on a body the floor refused")

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    scope = _scope("/keys", headers=[(b"content-length", str(MAX_ADMIN_BODY_BYTES + 1).encode())])
    asyncio.run(AdminBodyFloor(downstream)(scope, receive, send))
    assert sent[0]["status"] == 413
    assert pulled == 0


def test_the_proxy_surface_is_still_the_floors_not_to_read() -> None:
    """The proxy surface is bounded by §7 inside `proxy/router.py:_read_body`, at a larger ceiling."""
    seen = _run_floor("/v1/chat/completions", 4 * 1024 * 1024)
    assert seen["measured"] is None
    assert seen["pulled"] == 4 * 1024 * 1024


# --------------------------------------------------------------------------- the routes, with their own sentences
def _ensure_admin_and_key() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            existing = (await session.exec(
                select(ClientKey).where(ClientKey.user_id == admin.id,
                                        ClientKey.key_prefix == "sk-lr-chnk"))).first()
            if existing is None:
                session.add(ClientKey(user_id=admin.id, name="chunk953",
                                      key_hash=hash_token(generate_client_key()),
                                      key_prefix="sk-lr-chnk"))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


def _flash_text(response: Any) -> str:
    """The sentence a redirect is carrying to the next page render, decoded from its signed cookie."""
    raw = response.cookies.get(FLASH_COOKIE)
    assert raw, "the refusal came back without a flash — the caller was told nothing"
    return str(flash_serializer().loads(raw)["text"])


def test_a_chunked_config_import_gets_the_import_detail_not_the_floors_envelope() -> None:
    """Both import doors keep their own 413 sentence (#258, #336) even for a body with no length."""
    _ensure_admin_and_key()
    with TestClient(app) as c:
        _login(c)
        admin_r = c.post("/admin/api/v1/config?format=json", content=_stream(3 * 1024 * 1024),
                         headers={"content-type": "application/json"})
        scoped_r = c.post("/admin/api/v1/config/account?format=json",
                          content=_stream(3 * 1024 * 1024),
                          headers={"content-type": "application/json"})
    assert admin_r.status_code == 413, admin_r.status_code
    assert "Config document exceeds" in admin_r.json()["detail"], admin_r.json()
    assert scoped_r.status_code == 413
    assert "Config document exceeds" in scoped_r.json()["detail"]


def test_a_chunked_settings_and_params_post_get_the_pages_flash() -> None:
    """Not the floor's JSON: these two redirect back with the form-limit sentence, as #258 wrote it."""
    _ensure_admin_and_key()
    with TestClient(app) as c:
        _login(c)
        settings = c.post("/settings", content=_stream(3 * 1024 * 1024), follow_redirects=False,
                          headers={"content-type": "application/x-www-form-urlencoded"})
        params = c.post("/model-params/1", content=_stream(3 * 1024 * 1024), follow_redirects=False,
                        headers={"content-type": "application/x-www-form-urlencoded"})
    assert settings.status_code == 303, settings.status_code
    # Each refusal is the flash this page renders, so it is read off the redirect's own cookie: one
    # cookie carries one payload, and a second post would overwrite the first before a follow-up GET
    # could show it. #258's form-limit wording, not the floor's generic JSON.
    assert "form limit" in _flash_text(settings), _flash_text(settings)
    follow = c.get(settings.headers["location"])
    assert "form limit" in follow.text, follow.text[:200]
    assert params.status_code == 303, params.status_code
    assert "form limit" in _flash_text(params), _flash_text(params)


def test_a_chunked_login_still_signs_in() -> None:
    """The guard read the body and handed it back, so a chunked form parses exactly like an announced one.

    This is the half that stops the fix from being a new way to break the panel: the same credentials
    arrive as several chunks with no `Content-Length`, and the answer is still a session.
    """
    _ensure_admin_and_key()
    with TestClient(app) as c:
        c.get("/login")
        body = (f"username={ADMIN_USER}&password={ADMIN_PASS}"
                f"&csrf_token={c.cookies.get('lr_csrf')}").encode()
        r = c.post("/login", content=iter([body[:40], body[40:], b""]),
                   headers={"content-type": "application/x-www-form-urlencoded"},
                   follow_redirects=False)
        assert r.status_code == 303, (r.status_code, r.text[:300])
        keys = c.get("/admin/api/v1/keys")
    assert keys.status_code == 200, keys.status_code
