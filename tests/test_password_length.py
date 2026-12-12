"""**#770: the password's maximum is the admin API's 256, and the three pages now enforce it too.**

`UserCreate.password` and `UserUpdate.password` carry `max_length=256` (`schemas/admin.py`). #246's
shared `account_rules.validate_username_password` checks only the minimum (`MIN_PASSWORD_LEN`), so
every page that creates or changes a credential accepted a value the same field's REST door refuses.
Measured with `secure_content/probe_credential_doors.py` — in-process app, throwaway data dir, no
engine, no live traffic:

| surface | password of 3000 characters | the same value on the door |
|---|---|---|
| Sign-up (`POST /signup`) | accepted — a `PendingSignup` row whose hash is that password | 422 `String should have at most 256 characters` |
| Users create (`POST /users`) | accepted — account created | 422 same words |
| Profile change (`POST /profile/password`) | accepted — hash replaced, and every other session revoked (#276) | `PATCH /admin/api/v1/users/{id}`: 422 same words |
| Sign-in (`POST /login`) | refused the way a wrong password is refused (401) — nothing to fix | — |

The fix is #756's `_form_length` reading the bound off the door model, so the number lives in one file
and a page cannot state a rule the API does not share.

What this is **not**, and why the tests below assert it rather than assume it:

- **Not a lockout.** An account created with an over-long password signed in with it, and a pending
  request holding one was approvable. The overflow produced nothing unusable, which is why #770 was
  logged as a divergence rather than as a break — the reason to implement it is the maintainer's rule
  for this family (#756, his words): refuse what is invalid, with no compatibility path.
- **Not password equivalence.** bcrypt truncates at 72 bytes, which would make `"n" * 3000` and
  `"n" * 100` the same credential; this build's hasher does not do that — signing in with a different
  long password sharing the first 72 bytes answers 401 — so the 256 bound is hygiene, not safety.
- **The Profile change is the one place it does bite.** A change there revokes every other session
  (#276), so a stored credential the API cannot rewrite would leave an account whose browser is
  stopped and no page that can put it right through the same door. The refusal test asserts the hash
  and the session epoch are untouched.
"""
from __future__ import annotations

import asyncio
import html as _html
import os
import re

from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import PendingSignup, User, utcnow
from buncha_ai.schemas.admin import UserCreate, UserUpdate

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# The door's own bound, read from the schema rather than typed in here: a test that hard-codes 256
# stops meaning anything the day the number moves.
def _door_max(model: type[BaseModel], field: str) -> int:
    """The maximum a door model states for a field, wherever pydantic keeps it: `Field(max_length=…)`
    lands in `FieldInfo.metadata`, not on the FieldInfo itself. Read from the schema so a bound that
    moves moves the schema and this file together, and a premise that disappears fails loudly."""
    for constraint in model.model_fields[field].metadata:
        max_length = getattr(constraint, "max_length", None)
        if max_length is not None:
            return int(max_length)
    raise AssertionError(f"{model.__name__}.{field} states no maximum — the premise of this file is gone")


MAX_PASSWORD = _door_max(UserCreate, "password")
TOO_LONG = "x" * (MAX_PASSWORD + 1)
JUST_INSIDE = "y" * MAX_PASSWORD
DOOR_SENTENCE = f"String should have at most {MAX_PASSWORD} characters"


def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf") or ""


def _field_errors(page: str) -> list[str]:
    """The inline hints the signup form puts beside its boxes (`<small class="field-error">`)."""
    return [re.sub(r"\s+", " ", _html.unescape(m.group(1))).strip()
            for m in re.finditer(r'class="field-error[^"]*"[^>]*>(.*?)</small>', page, re.S)]


def _flashes(page: str) -> str:
    """Every flash on the page. Profile renders its error list as a `<ul>` and the Users page as a
    `<div>`, so both shapes are read."""
    return " | ".join(re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
                      for m in re.finditer(r'class="flash flash-\w+"[^>]*>(.*?)</(?:div|ul)>',
                                           page, re.S))


def _count(model: type) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            return len((await session.exec(select(model))).all())

    return asyncio.run(_go())


def _admin_row() -> dict:
    async def _go() -> dict:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            return {"id": row.id, "hash": row.password_hash,
                    "epoch": row.sessions_invalidated_at}
    return asyncio.run(_go())


def test_both_door_models_state_the_same_maximum():
    """The pages borrow one bound from two schemas; if they ever disagree the borrow is a lie."""
    assert _door_max(UserUpdate, "password") == MAX_PASSWORD


def test_signup_refuses_a_password_the_door_refuses_and_creates_no_request():
    before = _count(PendingSignup)
    with TestClient(app) as client:
        client.get("/signup")
        r = client.post("/signup", data={"username": "probe-pw-signup", "password": TOO_LONG,
                                         "email": "pw-signup@example.com",
                                         "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 422, r.text[:300]
        assert DOOR_SENTENCE in _field_errors(r.text), _field_errors(r.text)
        assert _count(PendingSignup) == before


def test_signup_still_accepts_a_password_the_door_accepts():
    before = _count(PendingSignup)
    with TestClient(app) as client:
        client.get("/signup")
        r = client.post("/signup", data={"username": "probe-pw-ok", "password": JUST_INSIDE,
                                         "email": "pw-ok@example.com",
                                         "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303, r.text[:300]
        assert _count(PendingSignup) == before + 1


def test_the_users_form_refuses_a_password_the_door_refuses_and_creates_no_account():
    before = _count(User)
    with TestClient(app) as client:
        _login(client)
        r = client.post("/users", data={"username": "probe-pw-admin", "password": TOO_LONG,
                                        "email": "pw-admin@example.com", "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303, r.text[:300]
        page = client.get("/users").text
        assert DOOR_SENTENCE in _flashes(page), _flashes(page)
        assert _count(User) == before


def test_the_users_form_still_accepts_a_password_the_door_accepts():
    before = _count(User)
    with TestClient(app) as client:
        _login(client)
        r = client.post("/users", data={"username": "probe-pw-admin-ok", "password": JUST_INSIDE,
                                        "email": "pw-admin-ok@example.com",
                                        "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303, r.text[:300]
        assert _count(User) == before + 1


def test_a_password_change_past_the_bound_changes_nothing_and_revokes_nothing():
    """The lockout assertion: refusing must leave the account exactly as it was (#276's revocation
    runs only on a change that actually happened)."""
    admin = _admin_row()
    with TestClient(app) as client:
        _login(client)
        r = client.post("/profile/password", data={"current_password": ADMIN_PASS,
                                                   "new_password": TOO_LONG,
                                                   "confirm_password": TOO_LONG,
                                                   "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 422, r.text[:300]
        assert f"New password should have at most {MAX_PASSWORD} characters" in _flashes(r.text), \
            _flashes(r.text)
        assert "at least 8 characters" not in _flashes(r.text)

        after = _admin_row()
        assert after["hash"] == admin["hash"], "a refused change must not replace the credential"
        assert after["epoch"] == admin["epoch"], "a refused change must not sign anyone out"
        # And the account still opens: the refusal cost the reader nothing but a retry.
        again = TestClient(app)
        again.get("/login")
        assert again.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                          "csrf_token": again.cookies.get("lr_csrf")},
                          follow_redirects=False).status_code == 303


def test_a_password_change_inside_the_bound_still_works_and_signs_in():
    with TestClient(app) as client:
        _login(client)
        r = client.post("/profile/password", data={"current_password": ADMIN_PASS,
                                                   "new_password": JUST_INSIDE,
                                                   "confirm_password": JUST_INSIDE,
                                                   "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303, r.text[:300]
        assert "Password updated" in client.get("/profile").text
        assert client.post("/login", data={"username": ADMIN_USER, "password": JUST_INSIDE,
                                           "csrf_token": _csrf(client)},
                           follow_redirects=False).status_code == 303
        # Put the bootstrap credential back for the rest of the suite.
        async def _restore() -> None:
            async with get_session_factory()() as session:
                row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
                from buncha_ai.security import hash_password_async
                row.password_hash = await hash_password_async(ADMIN_PASS)
                row.sessions_invalidated_at = utcnow()
                session.add(row)
                await session.commit()

        asyncio.run(_restore())


def test_the_password_boxes_have_no_maxlength():
    """Deliberate: a browser `maxlength` **truncates** what is pasted rather than refusing it.

    The minimum is a `minlength` because a short password is refused the same way by both doors. The
    maximum is not, because an operator pasting a 3 000-character passphrase would get 256 characters
    stored and no message, and then be locked out of the account they believe they just made. The
    server refuses, and the page says which bound it refused.
    """
    with TestClient(app) as anon:
        page = anon.get("/signup").text
        boxes = re.findall(r'<input[^>]*name="password"[^>]*>', page)
        assert boxes, "/signup renders no password box — this check has stopped meaning anything"
        for box in boxes:
            assert "maxlength" not in box, f"/signup: {box}"

    with TestClient(app) as client:
        _login(client)
        for path in ("/users", "/profile"):
            page = client.get(path).text
            boxes = re.findall(r'<input[^>]*name="(?:password|new_password|confirm_password)"[^>]*>', page)
            assert boxes, f"{path} renders no password box — this check has stopped meaning anything"
            for box in boxes:
                assert "maxlength" not in box, f"{path}: {box}"


def test_the_rest_door_refuses_the_same_value_in_json():
    """#660's rule: the page and the API refuse the same value, and the API answers in its envelope."""
    with TestClient(app) as client:
        _login(client)
        admin = _admin_row()
        r = client.patch(f"/admin/api/v1/users/{admin['id']}", json={"password": TOO_LONG})
        assert r.status_code == 422, r.text[:200]
        assert DOOR_SENTENCE in r.text, r.text[:200]
