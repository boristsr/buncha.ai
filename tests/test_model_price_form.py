"""#661: a Costs-page price field that names no price is refused, never applied as an erase.

Measured on a throwaway router before the fix, against a row whose stored input price was `1.5`:

    POST /model-costs/1  cost_in='abc'   -> 303 "Cost updated."   stored 1.5 -> None   [ERASED]
    POST /model-costs/1  cost_in='1,5'   -> 303 "Cost updated."   stored 1.5 -> None   [ERASED]
    POST /model-costs/1  cost_in='€5'    -> 303 "Cost updated."   stored 1.5 -> None   [ERASED]
    POST /model-costs/1  cost_in='1e999' -> 303 "Cost updated."   stored 1.5 -> inf    [written]
    POST /model-costs/1  cost_in='nan'   -> 303 "Cost updated."   stored 1.5 -> 0.0    [written]

`_parse_cost` returned `None` for a blank field — #203's rule, blank means unpriced — and returned the
same `None` for a field it could not read. Its caller wrote all three columns and flashed success
whichever meaning arrived, so a typo **deleted a price the operator never asked to change**. `1,5` is
the spelling that will actually bite: a European-locale keyboard, and the server's answer is to drop
the price.

The non-finite half was quieter and worse. `routing/virtual.py:32` sums the stored floats into the cost
tie-breaker, so a row priced at `inf` wins every comparison its model appears in forever; `nan` arrived
as `0.0` because `max(0.0, float("nan"))` is `0.0`, turning a paid model into a free one — a billing
change under a green banner. The REST door took the same `inf` and answered `200` with a body reading
`"cost_in_per_mtok": null`, because pydantic serialises a non-finite float to `null` in JSON mode: the
row said infinity and every read of it said unset.

So every test here asserts the **stored value**, not the status code. A 303 and a success flash are
exactly what the bug produced.
"""
from __future__ import annotations

import asyncio
import html as _html
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel, ShareScope, User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# A price the operator set before the request, and the values that used to destroy it.
STORED = 1.5
JUNK = ["abc", "1,5", "\u20ac5", "5 dollars", "."]
NON_FINITE = ["inf", "-inf", "nan", "Infinity", "1e999"]


@pytest.fixture(autouse=True)
def _ensure_schema():
    with TestClient(app):
        yield


# --------------------------------------------------------------------------- helpers
def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/model-costs")
    return client.cookies.get("lr_csrf")


def _flashes(client: TestClient, path: str) -> list[tuple[str, str]]:
    """Every flash banner on the page the redirect landed on, as (category, text).

    Entities are unescaped because Jinja escapes the quoted value the refusal names, and a test for
    `"'abc'"` against `"&#39;abc&#39;"` would fail on a refusal that works.
    """
    html = client.get(path).text
    out = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>', html, re.S):
        text = _html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        out.append((match.group(1), re.sub(r"\s+", " ", text).strip()))
    return out


def _seed_server(name: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                s.add(admin)
                await s.commit()
                await s.refresh(admin)
            srv = Server(owner_id=admin.id, name=name, connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/", share_scope=ShareScope.owner)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_row(server_id: int, model_id: str, **prices) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = ServerModel(server_id=server_id, model_id=model_id,
                              cost_in_per_mtok=prices.get("cost_in"),
                              cost_cached_in_per_mtok=prices.get("cost_cached"),
                              cost_out_per_mtok=prices.get("cost_out"))
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return row.id

    return asyncio.run(_go())


def _read(row_id: int) -> tuple[float | None, float | None, float | None]:
    """The row as the database holds it — the only assertion that cannot be fooled by a flash."""

    async def _go():
        async with get_session_factory()() as s:
            row = await s.get(ServerModel, row_id)
            return (row.cost_in_per_mtok, row.cost_cached_in_per_mtok, row.cost_out_per_mtok)

    return asyncio.run(_go())


def _post(client: TestClient, row_id: int, **fields) -> tuple[int, list[tuple[str, str]]]:
    data = {"cost_in": "", "cost_cached": "", "cost_out": "", "clear": "",
            "back_q": "", "back_server": "", "back_priced": "all",
            "csrf_token": _csrf(client)}
    data.update({k: v for k, v in fields.items() if v is not None})
    r = client.post(f"/model-costs/{row_id}", data=data, follow_redirects=False)
    loc = r.headers.get("location") or ""
    return r.status_code, (_flashes(client, loc) if r.status_code in (302, 303) else [])


def _fixture() -> tuple[TestClient, int]:
    srv = _seed_server(f"costs-{uuid.uuid4().hex[:8]}")
    row = _seed_row(srv, f"m-{uuid.uuid4().hex[:8]}", cost_in=STORED, cost_out=2.0)
    client = TestClient(app)
    _login(client)
    return client, row


# --------------------------------------------------------------------------- the erase
@pytest.mark.parametrize("value", JUNK)
def test_a_field_that_names_no_price_never_erases_the_price(value: str):
    """The headline: `cost_in='abc'` used to answer "Cost updated." and store NULL.

    Three things are asserted because the bug satisfied any one of them alone: the refusal names the
    field and quotes the value back (an operator with three boxes must learn which one), no success
    flash appears (the green banner was half the damage), and the stored price survives.
    """
    client, row = _fixture()
    try:
        status, flashes = _post(client, row, cost_in=value)
        assert status == 303, status
        errors = [t for cat, t in flashes if cat == "error"]
        assert errors, f"expected a refusal, saw {flashes}"
        assert "Cost in" in errors[0], errors[0]
        assert repr(value) in errors[0], errors[0]
        assert not [t for cat, t in flashes if cat == "success"], (
            f"a refusal must not also claim success: {flashes}")
        assert _read(row)[0] == STORED, "the erase is #661; the price must survive"
    finally:
        client.close()


@pytest.mark.parametrize("value", NON_FINITE)
def test_a_price_that_is_not_finite_is_refused(value: str):
    """`inf` is a number to `float()` and a permanent win to the cost tie-breaker.

    `routing/virtual.py:32` is `(cost_in or 0.0) + (cost_out or 0.0)`, read raw: one infinite price and
    that model loses nothing and wins everything, with no refusal anywhere to explain it. `nan` was the
    silent one — `max(0.0, nan)` is `0.0`, so a 1.5 model became free.
    """
    client, row = _fixture()
    try:
        status, flashes = _post(client, row, cost_in=value)
        assert status == 303, status
        errors = [t for cat, t in flashes if cat == "error"]
        assert errors, f"{value!r} was accepted: {flashes}"
        assert "finite" in errors[0].lower() or "not a price" in errors[0].lower(), errors[0]
        stored = _read(row)[0]
        assert stored == STORED, f"{value!r} reached the row as {stored!r}"
    finally:
        client.close()


def test_a_refused_request_writes_none_of_the_three_prices():
    """Half a refusal is #325's rule in another building.

    The pre-fix handler assigned the three columns in sequence, so a request carrying a valid
    `cost_out` and an unreadable `cost_in` wrote the former and erased the latter: the page then said
    "Cost updated." about a save whose outcome was a pair of changes, one asked for and one not.
    """
    client, row = _fixture()
    try:
        status, flashes = _post(client, row, cost_in="1,5", cost_out=9.0)
        assert status == 303, status
        assert [t for cat, t in flashes if cat == "error"], flashes
        assert _read(row) == (STORED, None, 2.0), "a refusal must change nothing at all"
    finally:
        client.close()


# --------------------------------------------------------------------------- the REST door
def test_the_api_refuses_a_non_finite_price_instead_of_reporting_it_as_null():
    """`PATCH .../models/{id}` answered 200 for `1e999` and printed `"cost_in_per_mtok": null`.

    The row held `inf`; the response said unset. `allow_inf_nan=False` makes it a 422, which is the
    same rule the page now applies and is the only answer that keeps the row and its reads agreeing.
    """
    client, row = _fixture()
    try:
        for raw in ['{"cost_in_per_mtok": 1e999}', '{"cost_in_per_mtok": Infinity}',
                    '{"cost_in_per_mtok": NaN}']:
            r = client.patch(f"/admin/api/v1/models/{row}", content=raw.encode(),
                             headers={"Content-Type": "application/json"})
            assert r.status_code == 422, (raw, r.status_code, r.text[:200])
            assert _read(row)[0] == STORED, raw
    finally:
        client.close()


def test_the_api_still_refuses_a_string_and_still_accepts_a_real_price():
    """The finite check must not soften or broaden anything the typed door already got right.

    A string is a 422 and a sub-cent price is a 200 — the second half matters because `#203` rules that
    $0.0025 is a real price and not a rounding artifact, so a guard that grew into a range check would
    quietly make cheap models unpriceable.
    """
    client, row = _fixture()
    try:
        r = client.patch(f"/admin/api/v1/models/{row}", json={"cost_in_per_mtok": "abc"})
        assert r.status_code == 422, r.text
        assert _read(row)[0] == STORED

        r = client.patch(f"/admin/api/v1/models/{row}", json={"cost_in_per_mtok": 0.0025})
        assert r.status_code == 200, r.text
        assert _read(row)[0] == 0.0025
        assert abs(r.json()["cost_in_per_mtok"] - 0.0025) < 1e-12, (
            "the response must state the price it stored, not null")
    finally:
        client.close()


# --------------------------------------------------------------------------- what must keep working
def test_an_empty_field_still_unprices_and_clear_still_clears_all_three():
    """#203's contract is untouched: blank means unset, and this ticket must not make blank an error.

    Refusing what cannot be read is only safe while saying nothing still means saying nothing — and
    whitespace-only is silence too, the same reading #660 gave a whitespace-only select.
    """
    client, row = _fixture()
    try:
        status, flashes = _post(client, row, cost_in="", cost_out="")
        assert status == 303, status
        assert [t for cat, t in flashes if cat == "success"], flashes
        assert _read(row) == (None, None, None)

        srv = _seed_server(f"costs2-{uuid.uuid4().hex[:8]}")
        row2 = _seed_row(srv, "m2", cost_in=1.0, cost_cached=0.5, cost_out=3.0)
        status, flashes = _post(client, row2, cost_in="   ", clear="1")
        assert status == 303, status
        assert _read(row2) == (None, None, None), "the Clear affordance still clears"
    finally:
        client.close()


def test_a_real_price_still_saves_on_every_field():
    """The guard must not become a Costs page that cannot save."""
    client, row = _fixture()
    try:
        status, flashes = _post(client, row, cost_in="0.0025", cost_cached="0.0001", cost_out="12")
        assert status == 303, status
        assert [t for cat, t in flashes if cat == "success"], flashes
        assert _read(row) == (0.0025, 0.0001, 12.0)
    finally:
        client.close()


@pytest.mark.parametrize("value", ["-5", "-0.0001", "-1e308", "-0"])
def test_a_negative_price_is_refused_and_the_stored_price_survives(value: str):
    """#662's ruling on the web door: a price is non-negative or unset, so `-5` is refused.

    This test is the one #661 left behind on purpose, pinned so the door that clamped could not be
    changed by accident while the sign question was still open. It is changed now deliberately, because
    the maintainer ruled Rule A. What the clamp did was file `-5` as `0.0` under "Cost updated.", and
    `0.0` is not the unset state: `routing/virtual.py:32` sums the column into the cost tie-breaker, so
    a mistyped minus made that model free and first in every comparison it appears in — indistinguishable
    from a model an operator priced at 0 on purpose. The REST door already answered `422` on this value
    at `ge=0.0`, and the field's own `pattern` already stopped the browser submitting it; the clamp was
    the one door that adjusted the operator's number and said nothing.

    `-1e308` is the finite edge: it parses, it is not infinite, and it is still not a price. `-0` is
    Python's `0.0`, which is a legitimate price — entered as minus zero by a spreadsheet export — and
    must save, so it is here as the value this refusal must *not* fire on.
    """
    client, row = _fixture()
    try:
        status, flashes = _post(client, row, cost_in=value)
        assert status == 303, status
        if value == "-0":
            assert [t for cat, t in flashes if cat == "success"], flashes
            assert _read(row)[0] == 0.0, "minus zero is zero, and zero is a price"
            return
        errors = [t for cat, t in flashes if cat == "error"]
        assert errors, f"expected a refusal, saw {flashes}"
        assert "Cost in" in errors[0], errors[0]
        assert repr(float(value)) in errors[0] or value in errors[0], errors[0]
        assert not [t for cat, t in flashes if cat == "success"], (
            f"a refusal must not also claim success: {flashes}")
        assert _read(row)[0] == STORED, "the refused field must keep the price it held"
    finally:
        client.close()
