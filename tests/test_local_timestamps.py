"""Local-time timestamp display (#40).

The server renders every timestamp as ``<time class="ts" datetime="<ISO-UTC>">`` with a UTC
fallback, and ships a script that rewrites each to the viewer's local time. These tests assert
the server side of that contract: the machine-readable UTC attribute (with an explicit offset) is
present in the rendered pages, and the localization script ships in the file #281 moved it into
(``/static/base.js``) rather than in the page.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ClientKey, RequestLog, User, utcnow
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

# An ISO-8601 stamp carrying an explicit UTC offset, e.g. 2026-10-16T12:36:27.888534+00:00.
ISO_UTC = re.compile(r'datetime="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^"]*\+00:00"')


def _seed() -> str:
    """Ensure the bootstrap admin exists and log one recent request attributed to them.

    Returns the unique model tag so the test can find its own row among any other seeded rows.
    """
    tag = uuid.uuid4().hex[:10]
    model = f"ts-{tag}"

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)

            key = ClientKey(
                user_id=admin.id, name=f"ts-key-{tag}", key_hash=hash_token(generate_client_key()),
                key_prefix="sk-lr-ts",
            )
            session.add(key)
            await session.commit()
            await session.refresh(key)

            session.add(RequestLog(
                ts=utcnow(), model_requested=model, model_resolved=model,
                user_id=admin.id, key_id=key.id, server_id=None, status=200,
                latency_ms=120, prompt_tokens=5, completion_tokens=7,
            ))
            await session.commit()

    asyncio.run(_go())
    return model


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_request_log_emits_localizable_utc_timestamps():
    _seed()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/requests?window=1")
        assert page.status_code == 200
        # A machine-readable UTC stamp the browser can localize, plus the localization script. #281
        # moved that script out of `base.html` into /static/base.js — the page's job is the attribute,
        # the file's job is the wiring, so each is asserted where it now lives.
        assert 'class="ts" datetime="' in page.text
        assert ISO_UTC.search(page.text), "expected an ISO-8601 UTC datetime attribute"
        assert 'querySelectorAll("time.ts")' in c.get("/static/base.js").text


def test_dashboard_and_keys_pages_localize_timestamps():
    _seed()
    with TestClient(app) as c:
        _login(c)
        dash = c.get("/")
        assert dash.status_code == 200
        assert 'class="ts" datetime="' in dash.text
        assert ISO_UTC.search(dash.text)

        keys = c.get("/keys")
        assert keys.status_code == 200
        # The "Created" column is a localizable <time> element too.
        assert 'class="ts" datetime="' in keys.text
        assert ISO_UTC.search(keys.text)


def test_utc_fallback_text_remains_for_no_js():
    _seed()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/requests?window=1")
        # The <time> element still carries human-readable UTC text (used when JS is disabled).
        m = re.search(r'<time class="ts" datetime="[^"]+">(\d{2}-\d{2} \d{2}:\d{2}:\d{2})</time>', page.text)
        assert m, "expected a UTC fallback text node inside the <time> element"


def test_the_request_detail_page_keeps_the_zone_with_the_time_it_names():
    """#549: the fallback text and the `UTC` that names it are rewritten together.

    `static/base.js` replaces a `time.ts` element's **text content** with the viewer's local time and puts the
    ISO instant in its `title`. A `UTC` printed outside the element is the one part of the cell the rewrite
    leaves, so the page used to show a reader in UTC+8 their own local time labelled UTC. Inside the element,
    the marker goes with the digits it qualifies, which is what every other page's timestamp already does.
    """
    _seed()
    with TestClient(app) as c:
        _login(c)
        listing = c.get("/requests?window=1")
        link = re.search(r'href="(/requests/\d+)"', listing.text)
        assert link, "the seeded request is not linked from the log"
        detail = c.get(link.group(1))
        assert detail.status_code == 200
        assert re.search(r'<time class="ts" datetime="[^"]+">\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC</time>',
                         detail.text), "expected the UTC marker inside the <time> element the script rewrites"
        assert " UTC</td>" not in detail.text, "the marker is outside the element again"
