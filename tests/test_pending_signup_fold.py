"""#968: a queued signup request reserves its username in every case, as every other name does.

§6.5's rule (#677) is that `Alice` and `alice` are one name — a second spelling is the shadowing the
ticket names, not a different account. `admin/name_checks.py` applies it to live users, servers and
virtual pools, and the #958 guide says the account doors share it. The check against the **pending
queue** did not: it compared `PendingSignup.username == username`, so a case variant queued beside the
request it collides with.

What is checked here is that one shape, and nothing else about the queue: the folded refusal, its
unchanged wording, a different name still being accepted, the approval door being folded on a row that
already exists (the state the queue check prevents but a pre-existing deployment can hold), and the two
censuses and the guide sentence that keep a second comparison from appearing.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from html import unescape as html_unescape
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import func
from sqlmodel import select

from buncha_ai.admin.name_checks import pending_signup_by_name
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import PendingSignup, User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "packages/router/src/buncha_ai"

PENDING_SENTENCE = "already pending approval"


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, "sign-in failed, so the Users page cannot be tested"


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _errors(client: TestClient, path: str) -> str:
    """Every error flash and inline form error on a page, joined for a substring check."""
    page = client.get(path).text
    out = []
    for match in re.finditer(r'class="flash flash-error"[^>]*>(.*?)</(?:ul|div)>', page, re.S):
        out.append(html_unescape(re.sub(r"<[^>]+>", " ", match.group(1))))
    out += re.findall(r'class="field-error[^"]*"[^>]*>(.*?)</', page)
    return " | ".join(re.sub(r"\s+", " ", text).strip() for text in out)


def _signup(client: TestClient, username: str):
    """The sign-up form's answer. A refusal re-renders `/signup` with its sentences in the body."""
    client.get("/signup")
    return client.post(
        "/signup",
        data={"username": username, "password": "a-passw0rd-long-enough",
              "email": f"{username}@example.com", "code": "", "csrf_token": _csrf(client)},
        follow_redirects=False,
    )


def _pending_rows(spelling: str) -> list[PendingSignup]:
    """The queue as one spelling sees it.

    Folded on purpose: this fixture counts *rows*, and the fold is the thing under test, so it must not
    double as the tool that observes it.
    """
    async def _go() -> list[PendingSignup]:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(
                select(PendingSignup).where(
                    func.lower(PendingSignup.username) == spelling.lower()
                )
            )).all()

    return asyncio.run(_go())


def _queue_request(username: str) -> int:
    """A pending row written directly, for the states the queue check now refuses to create."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = PendingSignup(username=username, email=None,
                                password_hash=hash_password("a-passw0rd-long-enough"))
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _live_account(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = User(username=username, password_hash=hash_password("a-passw0rd-long-enough"))
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the fold on the queue
def test_a_second_spelling_of_a_queued_request_is_refused() -> None:
    """The finding: `alice` after `Alice` used to queue, so two rows named one account."""
    base = "fold" + uuid.uuid4().hex[:8]
    with TestClient(app) as client:
        first = _signup(client, base)
        assert first.status_code == 303, "the first request should have been queued"
        assert [row.username for row in _pending_rows(base)] == [base], (
            "the queue does not keep the spelling the applicant typed"
        )

        again = _signup(client, base.upper())
        assert again.status_code == 422, again.text
        assert PENDING_SENTENCE in again.text, again.text
        assert len(_pending_rows(base)) == 1, "a case variant was queued beside its own collision"


def test_the_refusal_is_the_sentence_applicants_already_read() -> None:
    """No new wording: the exact-match refusal and the folded one tell the applicant the same thing."""
    base = "word" + uuid.uuid4().hex[:8]
    with TestClient(app) as client:
        assert _signup(client, base).status_code == 303
        r = _signup(client, base.capitalize())
        assert r.status_code == 422, r.text
        assert "A signup request for that username is already pending approval." in r.text, r.text


def test_an_unrelated_name_is_still_accepted_beside_a_queued_one() -> None:
    """The guard must not become a lock: a different username queues normally."""
    base = "pair" + uuid.uuid4().hex[:8]
    other = "pair" + uuid.uuid4().hex[:8]
    with TestClient(app) as client:
        assert _signup(client, base).status_code == 303
        assert _signup(client, other).status_code == 303
        assert len(_pending_rows(base)) == 1
        assert len(_pending_rows(other)) == 1


def test_the_helper_finds_a_queued_name_in_any_case() -> None:
    """`pending_signup_by_name()` is the rule, so it folds whatever spelling was stored."""
    base = "helper" + uuid.uuid4().hex[:8]
    _queue_request(base.capitalize())

    async def probe(spelling: str) -> bool:
        factory = get_session_factory()
        async with factory() as session:
            return await pending_signup_by_name(session, spelling) is not None

    assert asyncio.run(probe(base.lower())) is True
    assert asyncio.run(probe(base.upper())) is True
    assert asyncio.run(probe(base)) is True


def test_approving_a_queued_request_collides_with_a_live_account_in_any_case() -> None:
    """The approval door is folded on its own, for a row the queue check can no longer create.

    A deployment can already hold `Alice` queued beside a live `alice` — that is exactly what the
    byte-exact queue comparison allowed before this fix — so the door that turns a row into an account
    has to refuse it, and #958's ruling is that a refused approval leaves the row in place.
    """
    base = "appr" + uuid.uuid4().hex[:8]
    pending_id = _queue_request(base.capitalize())
    _live_account(base.lower())
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/users/pending/{pending_id}/approve",
                        data={"csrf_token": _csrf(client)}, follow_redirects=False)
        assert r.status_code == 303
        assert "already taken" in _errors(client, "/users")
        assert _pending_rows(base), "a refused approval deleted the applicant's request"


# --------------------------------------------------------------------------- the drift censuses
def test_the_queue_is_compared_with_the_fold_and_not_with_bytes() -> None:
    """No module may compare a queued username byte-for-byte again (#962's drift shape)."""
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "name_checks.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "PendingSignup.username ==" in text:
            offenders.append(path.name)
    assert offenders == [], f"exact-case queue comparisons outside name_checks.py: {offenders}"


def test_every_name_the_signup_form_checks_is_folded() -> None:
    """The form asks the three questions through the module that owns the rule, not inline."""
    text = (SRC / "admin/web.py").read_text(encoding="utf-8")
    start = text.index("async def signup_submit(")
    end = text.find("\n@router.", start + 1)
    body = text[start:end]
    for call in ("account_name_taken(", "email_taken(", "pending_signup_by_name("):
        assert call in body, f"the signup door no longer asks {call}"


# --------------------------------------------------------------------------- the docs
def test_the_guide_says_the_queue_folds() -> None:
    security = (REPO / "docs" / "security.md").read_text(encoding="utf-8")
    assert "#968" in security
