"""#159: the request log shows unreported token counts as a dash, not a fabricated zero.

A NULL prompt/completion pair ("the engine did not report usage") must read differently from a
reported 0 in the request-log table — the same unknown-vs-zero contract the cached/uncached
columns already keep (#66). The template used to render both as "0" via `(x or 0) | nsep`.

Rows are seeded directly under unique model ids, so each page assertion is scoped to its own
row and independent of what else the shared test log holds.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, RequestLog, User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed_token_rows() -> dict:
    """Two 200 rows under a dedicated key: one with usage entirely unreported, one reporting a
    genuine 0 on both sides."""
    tag = uuid.uuid4().hex[:10]
    unknown_model = f"tok-none-{tag}"
    zero_model = f"tok-zero-{tag}"

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:
                # A file that seeds before app startup must create the bootstrap admin itself
                # (see test_admin_number_format): startup skips it once any user exists.
                admin = User(
                    username=ADMIN_USER,
                    password_hash=hash_password(ADMIN_PASS),
                    is_admin=True,
                )
                session.add(admin)
                await session.commit()
            user = User(username=f"tok-user-{tag}", password_hash=hash_password("passw0rd123"))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            key = ClientKey(
                user_id=user.id, name=f"tok-key-{tag}", key_hash=hash_token(generate_client_key()),
                key_prefix="sk-lr-tok",
            )
            session.add(key)
            await session.commit()
            common = {"user_id": user.id, "key_id": key.id, "status": 200,
                      "latency_ms": 222, "ttft_ms": 11, "queue_wait_ms": 5}
            # Usage unreported: prompt/completion/cached all NULL. Cached is seeded to 7 so the
            # cached/uncached column renders "7 / …" — the only dash-pair left in the row is
            # then the In/Out token column.
            session.add(RequestLog(
                ts=utcnow(), model_requested=unknown_model, model_resolved=unknown_model,
                cached_tokens=7, **common,
            ))
            # A genuine reported 0 on both sides.
            session.add(RequestLog(
                ts=utcnow(), model_requested=zero_model, model_resolved=zero_model,
                prompt_tokens=0, completion_tokens=0, **common,
            ))
            await session.commit()

    asyncio.run(_go())
    return {"unknown": unknown_model, "zero": zero_model}


def test_request_log_dashes_unreported_tokens_and_keeps_real_zeros():
    seed = _seed_token_rows()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/requests?window=1").text

        # Scope to each seeded row: its model id is unique, and its cells follow in markup order.
        # The search starts at the request-log table, because #764's Model dropdown lists every model
        # in the window as an `<option>` before the table does.
        table = page.index('class="data request-log"')
        row = page[page.index(seed["unknown"], table):][:600]
        assert "— / —" in row  # In/Out: NULL renders as a dash...
        assert "0 / 0" not in row  # ...never as a fabricated zero
        assert "7 /" in row  # the seeded cached value keeps its own rendering

        row = page[page.index(seed["zero"], table):][:600]
        assert "0 / 0" in row  # a reported 0 is still a 0
