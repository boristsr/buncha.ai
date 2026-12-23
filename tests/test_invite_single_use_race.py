"""#947: one invite code redeems as many accounts as it says, and never one more.

Sign-up read the code, compared `use_count` with `max_uses`, created the account and committed, and only
afterwards did `invite.use_count += 1` on a Python int with a second commit. Nothing in that sequence is
atomic, and the `await hash_password_async` in front of it is a deliberate ~50 ms window: two concurrent
`POST /signup` requests with one `max_uses=1` code both read `use_count == 0`, both created active
accounts, and both wrote 1. Last writer wins, and the code issued once had admitted two accounts.

That matters because the code is the admission control, not a convenience: with `allow_public_signup` off
it is the only way in, and with `signup_auto_approve` off an account appears without an administrator
reading it (§10.4). One leaked single-use code yielding N accounts bypasses the rule the setting exists to
enforce, and the count beside each code on the Users page becomes a figure that lies.

Pinned here, in this order:

* **four concurrent sign-ups against one `max_uses=1` code create one account** — one `303`, the rest
  refused, `use_count == 1`, one `InviteUse` row, one `used_by`;
* **the losing requests say the ordinary sentence** ("That invite code has already been used"), because a
  lost race is not an error state to report differently: the applicant needs another code, not a stack
  trace;
* **a multi-use code is claimed, not disabled** — three concurrent arrivals take its three uses and a
  fourth is refused, so the fix bounds the count instead of closing the door after one use;
* **an expired code refuses and spends nothing**, which is the `expires_at` term the claim carries;
* **one ordinary sign-up still works end to end** — the redemption is recorded and the new account can
  sign in, which is the assertion that stops "atomic" from being achieved by breaking the write.

The concurrency is driven with `asyncio.gather` over separate `httpx.AsyncClient`s rather than threads:
the window the defect sits in is between two awaits inside the request handler, so it needs two handlers
running in one loop, which is what the real deployment has. The hasher is replaced with a slow one in the
racy tests so the window is where the arrivals land instead of being a few milliseconds that a test passes
by luck.

One check here is not about the race: the claim this file exists to test was first written with the session
method SQLModel deprecates, which only `make tycheck` notices, so the last test guards that idiom too
(#1001).
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from buncha_ai.admin import web as web_module
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import InviteCode, InviteUse, User, utcnow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- helpers
async def _mint_code(*, max_uses: int) -> str:
    """Issue a code the way an administrator does, and return the secret it shows once."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await client.get("/login")
        r = await client.post(
            "/login",
            data={"username": ADMIN_USER, "password": ADMIN_PASS,
                  "csrf_token": client.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.text
        r = await client.post("/admin/api/v1/invite-codes",
                              json={"max_uses": max_uses, "expires_in_days": 1})
        assert r.status_code == 201, r.text
        return r.json()["code"]


async def _sign_up(code: str, username: str) -> tuple[int, str]:
    """One sign-up at the door the exploit uses: `/signup`, form-encoded, no credential."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await client.get("/signup")
        r = await client.post(
            "/signup",
            data={"username": username, "password": "passw0rd123", "code": code,
                  "email": f"{username}@example.com",
                  "csrf_token": client.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        return r.status_code, r.text


async def _race(code: str, count: int) -> list[tuple[int, str]]:
    """Release `count` sign-ups at the same instant, each with its own session and CSRF token."""
    prefix = f"inv947{uuid.uuid4().hex[:10]}"
    return list(await asyncio.gather(*[_sign_up(code, f"{prefix}-{i}") for i in range(count)]))


def _slow_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """Widen the window the defect sits in, so the test measures the code rather than scheduling.

    The vulnerable sequence is *check the code → await the hash → create the account → write the count*.
    Under the suite's settings that await is a few milliseconds; a test could pass it without the fix by
    arriving late. A quarter-second placeholder hash puts the window where the concurrent arrivals are,
    and nothing else about the request changes — no test here signs in with a hash this produces.
    """
    async def fake(password: str) -> str:
        await asyncio.sleep(0.25)
        return f"placeholder-{len(password)}"

    monkeypatch.setattr(web_module, "hash_password_async", fake)


async def _invite(code: str) -> tuple[int, int, int]:
    """The code as stored: `use_count`, `used_by`, and how many `InviteUse` rows name it."""

    async def _go() -> tuple[int, int, int]:
        async with get_session_factory()() as session:
            row = (await session.exec(select(InviteCode).where(InviteCode.code == code))).first()
            assert row is not None, "the code is gone"
            uses = (await session.exec(select(InviteUse).where(InviteUse.code == code))).all()
            return row.use_count, row.used_by or 0, len(uses)

    return await _go()


async def _account_count(prefix: str) -> int:
    async with get_session_factory()() as session:
        return len((await session.exec(
            select(User).where(User.username.like(f"{prefix}%")))).all())


# --------------------------------------------------------------------------- the exploit
async def test_concurrent_signups_cannot_redeem_one_single_use_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = await _mint_code(max_uses=1)
    _slow_hash(monkeypatch)
    prefix = f"inv947a{uuid.uuid4().hex[:10]}"

    results = await asyncio.gather(
        *[_sign_up(code, f"{prefix}-{i}") for i in range(4)]
    )

    admitted = [s for s, _ in results if s == 303]
    assert len(admitted) == 1, f"the code admitted {len(admitted)} accounts: {[s for s, _ in results]}"
    assert all(s == 422 for s, _ in results if s != 303), [s for s, _ in results]

    use_count, used_by, use_rows = await _invite(code)
    assert use_count == 1, use_count
    assert use_rows == 1, "the ledger of redemptions does not match the count"
    assert used_by != 0, "the code never recorded who it admitted"
    assert await _account_count(prefix) == 1, "accounts exist for a redemption that was never granted"


async def test_the_losing_request_says_the_code_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal has to be the sentence a spent code already gets, not a 500 or a blank form.

    A lost race is an ordinary outcome for the applicant: the code is gone and whoever issued it has to
    hand them another. The wording the pre-check uses is the one that must come back here, so the page
    cannot tell two indistinguishable situations apart.
    """
    code = await _mint_code(max_uses=1)
    _slow_hash(monkeypatch)
    prefix = f"inv947w{uuid.uuid4().hex[:10]}"

    results = await asyncio.gather(
        *[_sign_up(code, f"{prefix}-{i}") for i in range(2)]
    )
    refusals = [text for status, text in results if status == 422]
    assert refusals, "nothing refused the second arrival"
    assert all("already been used" in text for text in refusals), refusals[:1]


async def test_a_multi_use_code_is_claimed_not_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fix has to bound the count, not close the code after one use.

    A deployment issues `max_uses: 50` for a campaign, so making the race safe by allowing a single
    redemption would break the feature. This pins the boundary from the other side: three simultaneous
    arrivals take the three uses, the fourth is refused, and every admission is recorded.
    """
    code = await _mint_code(max_uses=3)
    _slow_hash(monkeypatch)

    results = await _race(code, 4)

    assert sum(1 for s, _ in results if s == 303) == 3, [s for s, _ in results]
    assert sum(1 for s, _ in results if s == 422) == 1, [s for s, _ in results]
    use_count, _, use_rows = await _invite(code)
    assert use_count == 3, use_count
    assert use_rows == 3, "a redemption happened without a row saying who"


async def test_an_expired_code_refuses_and_spends_nothing() -> None:
    """The claim carries the expiry, so one statement cannot admit an expired code and burn a use."""
    code = await _mint_code(max_uses=1)

    async def _expire() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(InviteCode).where(InviteCode.code == code))).first()
            assert row is not None
            row.expires_at = utcnow() - timedelta(days=1)
            session.add(row)
            await session.commit()

    await _expire()

    prefix = f"inv947e{uuid.uuid4().hex[:10]}"
    status, text = await _sign_up(code, f"{prefix}-1")
    assert status == 422, text
    assert "expired" in text
    assert await _account_count(prefix) == 0
    assert (await _invite(code))[0] == 0, "an expired code spent a redemption"


async def test_one_ordinary_signup_still_creates_a_signable_account() -> None:
    """Control: the atomic claim must not break the single applicant the feature exists for."""
    code = await _mint_code(max_uses=1)
    username = f"inv947ok{uuid.uuid4().hex[:8]}"

    status, text = await _sign_up(code, username)
    assert status == 303, text

    use_count, used_by, use_rows = await _invite(code)
    assert (use_count, use_rows) == (1, 1), (use_count, use_rows)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await client.get("/login")
        r = await client.post(
            "/login",
            data={"username": username, "password": "passw0rd123",
                  "csrf_token": client.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        assert r.status_code == 303, f"the account the code admitted cannot sign in: {r.text}"
        me = await client.get("/admin/api/v1/me")
        assert me.json()["username"] == username and me.json()["is_admin"] is False

    assert used_by != 0
    assert await _account_count(username) == 1


# --------------------------------------------------------------------------- the session idiom
#: Names this repo binds a SQLModel `AsyncSession` to. Scoped by name on purpose: `conn.execute(text(...))`
#: is correct, load-bearing code in `schema_gate.py`, `restore_preflight.py`, `db.py`, and
#: `monitor/ledger_reader.py`, and SQLAlchemy Core / DBAPI connections have no `exec()` to move to.
_SESSION_NAMES = ("session", "db", "async_session")


def test_a_sqlmodel_session_never_calls_the_deprecated_execute() -> None:
    """#1001: this file's own claim used `session.execute`, and only one of the three gates saw it.

    #947's conditional `UPDATE` was written with the session method SQLModel deprecates, so
    `make tycheck` fails on devnext's tip while `make lint` and `make typecheck` both pass — and
    `.github/workflows/checks.yml` runs all three, so every later PR inherits a red gate. mypy does not
    model the deprecation, which is why the second witness lives here rather than in the type checker.

    The fix is `session.exec()`, which is what the rest of this repo already does for a write:
    `routing/pins.py::clear_persisted` and `monitor/retention.py` both read `result.rowcount` off an
    `exec()` result, which is the only reason this file's claim needs the object back.
    """
    root = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai"
    pattern = re.compile(rf"\b({'|'.join(_SESSION_NAMES)})\.execute\(")
    offenders = [
        f"{path.relative_to(root)}:{lineno}: {line.strip()}"
        for path in sorted(root.rglob("*.py"))
        for lineno, line in enumerate(path.read_text().splitlines(), start=1)
        if pattern.search(line)
    ]
    assert not offenders, (
        "SQLModel deprecates `execute()` on its sessions and `ty` fails the build on it: use "
        f"`exec()`, as `routing/pins.py` does. Offenders:\n{chr(10).join(offenders)}"
    )
