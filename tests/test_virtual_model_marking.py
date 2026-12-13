"""#760: a virtual model is marked two ways at once in the request log and the dashboard.

The 2026-12-13 ruling (comment 23310) decided the styling: a distinct text colour **and** an icon /
prefix, so the mark survives a colour-blind reader and a monochrome print, plus the inline
`profile → real-model` resolution in the list views where the resolution is the actionable fact.
The existing `.tag-*` chips keep naming states; this is a marking of what a thing *is*, so it gets
its own class beside them (#234's vocabulary is untouched).

The data half is the ticket's workable-without-a-decision half: `virtual_profile` is exposed in
`_request_row` (the one function that decides what a viewer may see about a row), and the list
views render the resolution from it.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, RequestLog, User, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

STYLE_CSS = Path(analytics.__file__).parents[1] / "static" / "style.css"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303), r.text


def _seed() -> dict[str, str]:
    """Three ledger rows under the bootstrap admin: a served virtual row, a plain row, and a
    refused virtual row (no resolved model yet). The ids are unique per run, so the assertions
    below can scope to them however the rest of the log looks."""
    tag = uuid.uuid4().hex[:10]
    served = {"profile": f"vm-prof-{tag}", "real": f"vm-real-{tag}"}
    plain = f"vm-plain-{tag}"
    refused = f"vm-refused-{tag}"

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
                # Same discipline as test_admin_number_format: a file that seeds before app
                # startup creates the bootstrap admin itself.
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True,
                )
                session.add(admin)
                await session.commit()
            await session.refresh(admin)
            key = ClientKey(
                user_id=admin.id, name=f"vmkey-{tag}", key_hash=hash_token(generate_client_key()),
                key_prefix="sk-lr-vm",
            )
            session.add(key)
            await session.commit()
            session.add_all([
                RequestLog(
                    ts=utcnow(), model_requested=served["profile"], model_resolved=served["real"],
                    virtual_profile=served["profile"],
                    user_id=admin.id, key_id=key.id, status=200, latency_ms=1200,
                ),
                RequestLog(
                    ts=utcnow(), model_requested=plain, model_resolved=plain,
                    virtual_profile=None,
                    user_id=admin.id, key_id=key.id, status=200, latency_ms=900,
                ),
                RequestLog(
                    ts=utcnow(), model_requested=refused, model_resolved=None,
                    virtual_profile=refused,
                    user_id=admin.id, key_id=key.id, status=503,
                    error_class="model_unavailable",
                ),
            ])
            await session.commit()

    asyncio.run(_go())
    return {"served_profile": served["profile"], "served_real": served["real"],
            "plain": plain, "refused": refused}


# --------------------------------------------------------------------------- the data half
def test_request_row_exposes_the_virtual_profile():
    """The ruling's data half: `virtual_profile` rides the one row shape every per-request
    surface reads, beside `model` and `model_resolved` — not behind a second join."""
    log = RequestLog(
        ts=utcnow(), model_requested="pool-a", model_resolved="real/b",
        virtual_profile="pool-a", status=200,
    )
    row = analytics._request_row(
        log, key_name=None, username=None, server_name=None,
        pinned_name=None, server_owner_id=None, user_id=None,
    )
    assert row["virtual_profile"] == "pool-a"
    assert row["model"] == "pool-a" and row["model_resolved"] == "real/b"

    plain = RequestLog(ts=utcnow(), model_requested="m", model_resolved="m", status=200)
    bare = analytics._request_row(
        plain, key_name=None, username=None, server_name=None,
        pinned_name=None, server_owner_id=None, user_id=None,
    )
    assert bare["virtual_profile"] is None  # NULL stays "not a virtual row", never ""


# --------------------------------------------------------------------------- the styling half
def test_the_stylesheet_carries_both_halves_of_the_mark():
    """Colour **and** glyph: the ruling marks a virtual model two ways at once so the mark
    survives monochrome print and colour-blind reading. A colour-only or glyph-only rule is a
    half-shipped ruling, and `.tag-*` stays a state chip — the marking is its own class."""
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert ".virtual-model" in css, "the marking needs its own class beside the .tag-* chips"
    assert "color: var(--virtual)" in css, "the mark is a distinct text colour, not a chip fill"
    assert "--virtual:" in css, "the colour is a theme token, so both palettes carry it"
    # The glyph half: a ::before on the same class, with content. The exact character is not
    # pinned — the ruling says "an icon or prefix", and the check is that a second marking
    # exists in the stylesheet rather than in the template's prose.
    before = css[css.index(".virtual-model::before"):]
    assert "content:" in before[:200]


def test_the_request_log_marks_and_resolves_the_virtual_rows():
    seed = _seed()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/requests?window=1").text
        # Scope to the table: #764's model dropdown lists the same ids as <option>s first.
        table = page[page.index('class="data request-log'):]

        # The served virtual row: marked name, then the inline resolution — the real model is
        # the actionable fact, so the ruling puts the arrow in the list view.
        assert 'class="virtual-model" title=' in table
        cell = table[table.index(seed["served_profile"]):]
        assert f'→ {seed["served_real"]}' in cell[:300], \
            "the list view carries the profile → real-model resolution inline"

        # The refused virtual row is marked too — it never resolved, so it carries no arrow.
        assert seed["refused"] in table
        marks = table.count('class="virtual-model"')
        assert marks == 2, f"exactly the two virtual rows are marked, got {marks}"

        # The plain row keeps its cell bare: the marking says what a thing is, and this is not.
        plain_cell = table[table.index(seed["plain"]):]
        assert "virtual-model" not in plain_cell[:200]


def test_the_dashboard_marks_the_virtual_row_too():
    """The ruling names the dashboard beside the request log: the same cell, the same mark."""
    seed = _seed()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/").text
        assert 'class="virtual-model" title=' in page
        assert f'→ {seed["served_real"]}' in page