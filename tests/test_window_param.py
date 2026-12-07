"""#463: a `window=` this API cannot honour is a 422 naming the value, not a silent 24 h.

`_WINDOW_HOURS` was a four-entry table (`1h`, `24h`, `7d`, `30d`), and a value outside it fell back to
24 hours. Bare numbers worked, so `window=24` was a day and `window=168` a week — but every other
spelling a name invites was the same day: `2h`, `3h`, `6h`, `12h`, `25h`, `abc`. Nothing in the
response said so; `window_start` was the only tell, and only for a reader already looking at it.

That is the failure #351 already forbids a few lines below for the `from`/`to` pair — "an agent driving
this API has to be told its question was not answered" — with the warning removed. Measured cost, from
the #446 session that logged this ticket: a block labelled 3 h was read as 3 h, and its counts were the
24 h ones — 95 enforcement holds and 21 `window-elapsed` declines, where the last 3 h contained 0 holds.
The conclusion available (holds continuing after a deploy) was wrong in kind, not in magnitude.

So the grammar is one function, `analytics.parse_window_hours`, beside `parse_period_bound` and with the
same contract: it raises `ValueError`, and each surface decides what that is — a 422 on the REST routes
(analytics and the model catalog, which had its own copy of the table), a CLI message for
`python -m scripts.thrash_report` (which had a third copy). Out-of-range bare numbers now raise as well:
`window=1000` answering 720 h is the same failure with the ceiling printed beside it.

What stays as it was: the SSR pages clamp their own `window` (#351's rule that a page cannot 422 at an
operator), and `scripts/queue_guard.py` keeps its deliberately wider table — it accepts `6h`, which the
API does not, because it never sends `window=`: it fetches by absolute `from`/`to` slices. That
divergence is written where the guard declares its table, so it reads as a choice rather than an accident.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import scripts.thrash_report as thrash_cli
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    ModelStatus,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics

REPO = Path(__file__).resolve().parents[1]
ADMIN_USER, ADMIN_PASS = "admin", "admin-pass-123"

NAMED = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}
# `2h`…`12h` are the spellings the parameter's own name invites; `25h` is a named-looking value past the
# table; `abc` and `1.5` are not hours at all; `0`, `-5` and `1000` are numbers outside the range the
# analytics ceiling documents (1 hour .. 30 days).
REJECTED = ["2h", "3h", "6h", "12h", "25h", "abc", "1.5", "0", "-5", "1000", ""]


def _login(client: TestClient) -> TestClient:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303, "the bootstrap admin must be signed in to read analytics"
    return client


def _seed_catalog() -> None:
    """One admin-owned server with one advertised model, so the catalog reaches its windowed speed read.

    `GET /model-catalog` returns an empty list before it looks at the window when the caller has no
    servers at all — so without a seeded row a bad `window=` would answer 200 and the guard below would
    be checking nothing.
    """
    tag = uuid.uuid4().hex[:8]

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None, "the bootstrap admin must exist before the catalog is seeded"
            srv = Server(owner_id=admin.id, name=f"window-{tag}", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:1", share_scope=ShareScope.owner)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            s.add(ServerModel(server_id=srv.id, model_id=f"win-{tag}", status=ModelStatus.ready))
            await s.commit()

    asyncio.run(_go())


def _start_of(window: str) -> datetime:
    """`window_start` from a windowed route, as an aware UTC instant."""
    r = _login(TestClient(app)).get(f"/admin/api/v1/analytics/speed?window={window}")
    assert r.status_code == 200, r.text
    stamp = datetime.fromisoformat(r.json()["window_start"])
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


# --------------------------------------------------------------------------- what is accepted

@pytest.mark.parametrize(("value", "hours"), sorted(NAMED.items()))
def test_a_named_window_reads_the_look_back_it_names(value: str, hours: int):
    """The four names mean what they say, and the response proves the length it honoured."""
    delta = utcnow().replace(tzinfo=UTC) - _start_of(value)
    assert abs(delta - timedelta(hours=hours)) < timedelta(minutes=5), (
        f"window={value} reached back {delta.total_seconds() / 3600:.2f} h"
    )


@pytest.mark.parametrize("hours", [1, 2, 6, 24, 168, 720])
def test_a_bare_number_of_hours_still_works(hours: int):
    """The documented "or a number of hours" half of the grammar is unchanged (#463 keeps it)."""
    delta = utcnow().replace(tzinfo=UTC) - _start_of(str(hours))
    assert abs(delta - timedelta(hours=hours)) < timedelta(minutes=5), (
        f"window={hours} reached back {delta.total_seconds() / 3600:.2f} h"
    )


def test_the_model_catalog_accepts_the_same_values_as_the_analytics_routes():
    """Two routes, one grammar: the catalog had its own copy of the table and answers the same way."""
    _seed_catalog()
    client = _login(TestClient(app))
    for value in [*sorted(NAMED), "24"]:
        r = client.get(f"/admin/api/v1/model-catalog?window={value}")
        assert r.status_code == 200, f"window={value}: {r.text}"


# --------------------------------------------------------------------------- what is refused

@pytest.mark.parametrize("value", REJECTED)
def test_an_unsupported_window_is_a_422_that_names_the_value(value: str):
    """The finding, guarded: no unlisted spelling reaches the 24 h default.

    Before #463 every one of these answered 200 with a day of history behind a label that said
    something else — the #446 measurement read a 3 h block this way and drew a wrong conclusion.
    """
    client = _login(TestClient(app))
    r = client.get(f"/admin/api/v1/analytics/speed?window={value}")
    assert r.status_code == 422, f"window={value!r} answered {r.status_code}: {r.text}"
    body = r.json()
    assert list(body) == ["detail"], f"a refusal is an error envelope, not a widened answer: {body}"
    detail = body["detail"]
    assert repr(value) in detail, f"the 422 does not name the value it rejected: {detail}"
    # The two reasons a value is refused say which one it is: the spelling is not hours, or the
    # number is outside the range the ceiling documents.
    assert ("unsupported window" in detail) ^ ("out of range" in detail), detail


@pytest.mark.parametrize("value", REJECTED)
def test_the_model_catalog_refuses_the_same_values(value: str):
    _seed_catalog()
    client = _login(TestClient(app))
    r = client.get(f"/admin/api/v1/model-catalog?window={value}")
    assert r.status_code == 422, f"window={value!r} answered {r.status_code}: {r.text}"
    assert repr(value) in r.json()["detail"]


def test_the_refusal_says_what_the_parameter_accepts():
    """An agent gets the grammar back, so it can re-ask rather than guess (#463's point)."""
    detail = _login(TestClient(app)).get("/admin/api/v1/analytics/speed?window=6h").json()["detail"]
    assert all(name in detail for name in NAMED), detail
    assert "720" in detail, f"the ceiling is part of the answer: {detail}"


def test_a_window_refusal_is_shaped_like_a_period_refusal():
    """The pair rule (#351) and the window rule (#463) are the same failure and answer the same way."""
    client = _login(TestClient(app))
    period = client.get("/admin/api/v1/analytics/summary?from=not-a-date")
    window = client.get("/admin/api/v1/analytics/summary?window=6h")
    assert period.status_code == window.status_code == 422
    assert "'not-a-date'" in period.json()["detail"]
    assert repr("6h") in window.json()["detail"]


# --------------------------------------------------------------------------- one grammar, three surfaces

def test_parse_window_hours_is_the_single_source_of_the_grammar():
    """The table and the fallback live in one function, and no surface keeps a private copy."""
    for value, hours in NAMED.items():
        assert analytics.parse_window_hours(value) == hours
    assert analytics.parse_window_hours("6") == 6
    assert analytics.parse_window_hours(" 7d ") == 168  # a name typed with stray space is still the name
    for value in REJECTED:
        with pytest.raises(ValueError):
            analytics.parse_window_hours(value)


def test_no_surface_redeclares_the_window_table():
    """Three files each had their own copy of this table; a fourth would drift exactly as #463 did.

    The canonical table is the one in `monitor/analytics.py`, so it is named as the file allowed to
    hold it rather than matched by a fragment of its path.
    """
    canonical = "packages/router/src/buncha_ai/monitor/analytics.py"
    pattern = re.compile(r"\{\s*\"1h\"\s*:\s*1\s*,\s*\"24h\"\s*:\s*24")
    copies = []
    roots = [(REPO / "packages" / "router" / "src" / "buncha_ai").rglob("*.py"),
             (REPO / "scripts").glob("*.py")]
    for paths in roots:
        for path in sorted(paths):
            relative = path.relative_to(REPO).as_posix()
            if relative == canonical:
                continue
            if pattern.search(path.read_text(encoding="utf-8")):
                copies.append(relative)
    assert copies == [], f"a second copy of the window table appeared in: {copies}"


def test_the_cli_refuses_what_the_api_refuses_with_the_same_words():
    """`python -m scripts.thrash_report --window 6h` gets the message, not a silent day.

    The CLI is a third surface with the same fallback, and its own docstring claimed "the same look-back
    grammar as the analytics API" while the API silently widened. Same ValueError text, reported as a
    command-line error.
    """
    for value in REJECTED:
        with pytest.raises(SystemExit) as raised:
            thrash_cli._since(value)
        message = str(raised.value)
        assert repr(value) in message, f"--window {value!r}: {message}"
        # The message says which half of the grammar the value failed: the spelling, or the range.
        assert ("1h/24h/7d/30d" in message) ^ ("out of range" in message), message

    # And the accepted half still works, still anchored on UTC rather than the machine's clock (#155).
    for value, hours in NAMED.items():
        start = thrash_cli._since(value)
        delta = utcnow() - (start if start.tzinfo is not None else start.replace(tzinfo=UTC))
        assert abs(delta - timedelta(hours=hours)) < timedelta(minutes=5), (
            f"--window {value} reached back {delta.total_seconds() / 3600:.2f} h"
        )


def test_the_cli_and_the_api_share_the_function_not_just_the_words():
    """A copy-pasted message would drift; the two surfaces call the same parser."""
    assert "parse_window_hours" in inspect.getsource(thrash_cli._since)
    from buncha_ai.admin import analytics as admin_analytics
    from buncha_ai.admin import models_catalog
    assert "parse_window_hours" in inspect.getsource(admin_analytics._since)
    assert models_catalog._since is admin_analytics._since, (
        "the catalog answers window= through the same converter as the analytics routes"
    )


# --------------------------------------------------------------------------- what deliberately stays

def test_the_pages_still_clamp_their_window_instead_of_refusing():
    """#351's rule for the SSR surface is untouched: a page cannot 422 at an operator.

    The page route takes `window` as an int and clamps it to 1 h .. 30 days, so `/analytics?window=9999`
    still renders — with the widened window stated in its own labels. #463 is about the REST surface an
    agent drives, where the widening was invisible.
    """
    asyncio.run(_ensure_schema())
    client = _login(TestClient(app))
    r = client.get("/analytics?window=9999")
    assert r.status_code == 200
    assert "last 720 hour" in r.text, "the page must state the window it actually read"


async def _ensure_schema() -> None:
    from sqlmodel import SQLModel

    from buncha_ai import models  # noqa: F401  (registers every table on SQLModel.metadata)

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


def test_the_guard_keeps_its_wider_window_and_says_why():
    """`scripts/queue_guard.py` accepts `6h`; the API does not; the divergence is written down.

    The guard never sends `window=` — it slices the window into absolute `from`/`to` fetches under the
    route's 500-row cap — so its extra named window is a fetch convenience and not a claim that the API
    takes it. Without that sentence the next reader "harmonises" the two and loses the 6 h read.
    """
    from scripts.queue_guard import parse_window

    assert parse_window("6h") == timedelta(hours=6)
    source = (REPO / "scripts" / "queue_guard.py").read_text(encoding="utf-8")
    assert "#463" in source, "the guard's wider table has to name the divergence it is"
