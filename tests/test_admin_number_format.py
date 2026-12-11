"""#112: thousands separators on the dense admin tables (analytics / dashboard / request log).

The `nsep` filter semantics are tested directly, then on a real SSR row: one request seeded
under a dedicated API key, so its per-key analytics row — and its request-log row — show the
exact comma-formatted values regardless of what other tests left in the log.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.web import _nsep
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


def _seed_big_number() -> dict:
    """One 200 request with five- to seven-digit values under a dedicated key."""
    tag = uuid.uuid4().hex[:10]
    model = f"fmt{tag}"
    key_name = f"fmtkey-{tag}"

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
                # See test_admin_errors: a file that seeds before app startup must create the
                # bootstrap admin itself — startup would otherwise skip it once any user exists.
                admin = User(
                    username=ADMIN_USER,
                    password_hash=hash_password(ADMIN_PASS),
                    is_admin=True,
                )
                session.add(admin)
                await session.commit()
            user = User(username=f"fmt-user-{tag}", password_hash=hash_password("passw0rd123"))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            key = ClientKey(
                user_id=user.id, name=key_name, key_hash=hash_token(generate_client_key()),
                key_prefix="sk-lr-fmt",
            )
            session.add(key)
            await session.commit()
            session.add(RequestLog(
                ts=utcnow(), model_requested=model, model_resolved=model,
                user_id=user.id, key_id=key.id, status=200,
                latency_ms=123456, ttft_ms=1234, queue_wait_ms=5678,
                prompt_tokens=1234567, completion_tokens=9001, cached_tokens=0,
            ))
            await session.commit()

    asyncio.run(_go())
    return {"model": model, "key_name": key_name}


def test_nsep_filter_semantics():
    assert _nsep(None) == "—"
    assert _nsep(0) == "0"
    assert _nsep(999) == "999"
    assert _nsep(1000) == "1,000"
    assert _nsep(1234567) == "1,234,567"
    assert _nsep(1_000_000_000) == "1,000,000,000"
    # Floats keep the analytics-rounded value readable: separators on, noise and trailing zeros off.
    assert _nsep(3039.5) == "3,039.5"
    assert _nsep(0.5) == "0.5"
    assert _nsep(123456.0) == "123,456"
    assert _nsep(2500.05) == "2,500.05"
    # Large floats stay positional (no scientific notation creeping into a table cell).
    assert _nsep(1e12) == "1,000,000,000,000"


def test_nsep_never_prints_more_than_its_rounding_rule():
    """#682: no displayed number carries more precision than the rule allows.

    The maintainer's report was a screenshot: a prefill-rate card reading ``1,434,779.6000000001``
    beside five neighbours reading one decimal each. The value was already rounded to one decimal
    upstream — `monitor/analytics._mean` has done `round(x, 1)` since the day it was written — and
    `nsep`'s ten-decimal format then *padded the binary artifact back out*, because 1,434,779.6 is
    not exactly representable and `.10f` prints what is actually stored rather than what was meant.

    So the rule is a ceiling, and this test is the ceiling: **no float may render more than
    `NSEP_DECIMALS` decimals**, at any magnitude, and a value that was rounded upstream must print
    at the precision it was rounded to. Written as a sweep over magnitudes rather than as one
    assertion on the reported number, because the defect was magnitude-dependent — 0.30000000000000004
    prints as `0.3` under the old code too, and only a large value exposed the padding.
    """
    from buncha_ai.admin.web import _NSEP_DECIMALS

    # The reported value, and the shape of every figure the analytics rounds to one decimal.
    assert _nsep(1434779.6) == "1,434,779.6"
    assert _nsep(23973.1) == "23,973.1"
    assert _nsep(16957.5) == "16,957.5"
    # The ratios the analytics rounds to three decimals keep all three.
    assert _nsep(0.9047619047) == "0.9048"  # four decimals: deeper than any ratio, by design
    # Binary noise is gone at every magnitude, not only the one that was reported.
    assert _nsep(0.1 + 0.2) == "0.3"

    for exponent in range(-1, 13):
        magnitude = 10.0 ** exponent
        for frac in (0.1, 0.3, 0.6, 0.6000000000000001, 1.0 / 3.0):
            value = magnitude * frac
            rendered = _nsep(value)
            if "." not in rendered:
                continue  # a whole number carries no decimals to violate
            decimals = len(rendered.partition(".")[2].replace(",", ""))
            assert decimals <= _NSEP_DECIMALS, (
                f"{value!r} rendered as {rendered!r} — {decimals} decimals, past the "
                f"{_NSEP_DECIMALS}-decimal rule"
            )


def test_nsep_does_not_call_a_sub_ceiling_value_zero():
    """A value too small for the ceiling prints at its own precision instead of collapsing (#682).

    The ceiling is four decimals, and a stored price is only bounded by `ge=0.0`
    (`schemas/admin.py`), so $0.000012/Mtok is legal. Rounding that to the ceiling gives `0.0000`,
    which renders as `0` — and a zero in a price column reads as *free*, which is the exact
    misreading #217's `money` filter was written to prevent. So below the ceiling the filter spends
    its decimals on showing the value is not zero.
    """
    assert _nsep(0.000012) == "0.000012"
    assert _nsep(1e-7) == "0.0000001"
    assert _nsep(-0.00004) == "-0.00004"
    # And a genuine zero is still a zero, in either sign: "-0" in a column of counts is noise.
    assert _nsep(0.0) == "0"
    assert _nsep(-0.0) == "0"


def test_request_log_rows_and_analytics_key_row_show_separators():
    seed = _seed_big_number()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/requests?window=1").text
        # Scope to the seeded row: its model id is unique, and its cells follow in markup order.
        # #764's Model dropdown lists the same id as an `<option>` before the table does, so the
        # search starts at the table rather than at the first occurrence in the page.
        table = page.index('class="data request-log"')
        row = page[page.index(seed["model"], table):][:600]
        assert "1,234,567 / 9,001" in row  # In / Out tokens
        assert "5,678" in row and "1,234" in row and "123,456" in row  # wait / TTFT / total

        analytics_page = c.get("/analytics?window=1").text
        # The dedicated key's "By API key" row is seeded alone, so its formatted totals are exact.
        key_row = analytics_page[analytics_page.index(seed["key_name"]):][:600]
        assert "1,234,567" in key_row
        assert "9,001" in key_row
        assert "123,456" in key_row
