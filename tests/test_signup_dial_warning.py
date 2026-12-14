"""#451, ruled 2026-12-13 option 1: opening registration is warned about where it is opened.

The ruling kept `allow_private_engine_urls` on — "I want this to be as simple as possible for the average
home lab enthusiast, so default to supporting lan is fine" — and put the control on the other half of the
pair: "We'll just put something in the security warnings about this when they open up registration."

So the exposure is a **combination**, and the warning has to read it as one:

| public signup | private engine URLs | the chain a stranger completes |
|---|---|---|
| on | on | sign up → (approval, or nothing) → register a `direct` server → discovery dials a LAN address →
         the health verdict and advertised model ids come back to that account |
| on | off | the dial tier refuses private addresses, so the oracle has no target |
| off | on | an account exists only because an operator issued an invite code or created it |

The card is asserted rather than the flash on purpose (#390's reason, on this card now): the flash a save
produces is gone on the next page load, and the setting stays open. A warning that follows the click and
not the state is a warning about the click.

Nothing here refuses a value or rewrites one — opening registration is the operator's decision about their
own box — so the assertions are about what the page says, and about its silence when the combination is
not there.
"""
from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

HEADLINE = "Opening signup opens this router's dialing as well."
APPROVAL_KEPT = "Auto-approve is off, so every new account waits for you on the Users page"
APPROVAL_GONE = "nothing stands between a visitor and that"


def _ensure_admin() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                ))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


@pytest.fixture(autouse=True)
def _defaults() -> None:
    """Runtime overrides are process state: hand the next test, and the next module, a clean slate."""
    yield
    asyncio.run(reset_runtime_settings())


def _signup_card(client: TestClient) -> str:
    """The Account signup card's own markup, so a warning elsewhere on the page cannot pass."""
    html = client.get("/settings").text
    start = html.index("<h2>Account signup</h2>")
    return html[start:html.index("</section>", start)]


def _switch(client: TestClient, **values: bool) -> None:
    assert client.put("/admin/api/v1/settings", json=values).status_code == 200


def test_the_default_ship_state_is_the_one_the_warning_exists_for():
    """Both halves are on out of the box, so this warning is not a corner case an operator stumbles into.

    `allow_public_signup` defaults True and `allow_private_engine_urls` defaults True; only
    `signup_auto_approve` is off, which is the control the ruling rests on. Asserting the defaults is what
    keeps the next test's wording honest: if a default moved, the sentence about approval would be lying.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        card = _signup_card(c)
    assert HEADLINE in card
    assert APPROVAL_KEPT in card
    assert APPROVAL_GONE not in card
    # It names what the router dials, in the words the operator sees on the posture card below the
    # signup card — #205's rule is that this page names settings by their display name, so the warning
    # cannot quote the raw key either.
    assert "dials private and loopback engine addresses" in card


def test_auto_approve_on_is_named_as_the_missing_human_check():
    """The worse half of the pair changes the sentence, because the remedy differs.

    With approval off the operator's own yes is what keeps a stranger out, so the card says that yes is
    the control. With it on there is no yes, and the card has to say so and name all three ways back.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        _switch(c, signup_auto_approve=True)
        card = _signup_card(c)
    assert HEADLINE in card
    assert APPROVAL_GONE in card
    assert APPROVAL_KEPT not in card
    for remedy in ("Close public signup", "turn auto-approve off"):
        assert remedy in card


def test_closing_signup_removes_the_warning():
    """An account that cannot exist cannot register a server, so the chain has no stranger in it.

    The absence is the assertion: a warning that stayed here would train an operator to ignore a real one.
    Invite codes pre-approve either way, but a code exists only because the operator issued one.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        _switch(c, allow_public_signup=False)
        card = _signup_card(c)
    assert HEADLINE not in card
    # The fields themselves are still editable — the warning leaving must not take the controls with it.
    assert "allow_public_signup" in card


def test_turning_the_private_dial_off_removes_the_warning():
    """The other half of the combination: with private addresses forbidden the oracle has no target.

    This is #277's revocation switch, so stored LAN engines have already left routing rather than being
    described as still dialable — which is why the card stops describing that risk.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        _switch(c, allow_private_engine_urls=False)
        card = _signup_card(c)
    assert HEADLINE not in card
    assert "allow_public_signup" in card


def test_the_warning_is_on_the_card_and_not_only_in_a_flash():
    """The state, not the click. A save's flash is gone on the next load; the setting is not (#390)."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        c.post("/settings", data={"csrf_token": c.cookies.get("lr_csrf"),
                                  "allow_public_signup": "true",
                                  "signup_auto_approve": "true",
                                  "allow_private_engine_urls": "true"})
        on_the_card = HEADLINE in _signup_card(c)
        again = c.get("/settings").text  # a plain load, with no flash left from the save
    assert on_the_card
    assert HEADLINE in again
