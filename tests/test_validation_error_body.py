"""#663: a body naming `NaN` or an overflow must not turn the router's own 422 into a 500.

Pydantic rejects such a value correctly and quotes it back in `detail[].input`, which is the field that
tells a caller what it sent. Starlette then encodes the response with `allow_nan=False` — deliberately,
because bare `NaN` is not valid JSON — so the quote cannot be encoded, the render raises, and the caller
that sent the bad body is answered "Internal Server Error" with no word about the field.

Measured on the shipped build (`e1b3371`) before the fix, six unrelated admin routes:

    PATCH /admin/api/v1/servers/1    {"name": NaN}                     -> 500
    POST  /admin/api/v1/keys         {"label": NaN, "priority": "high"}-> 500
    POST  /admin/api/v1/users        {"username": NaN, "password": "x"}-> 500
    PATCH /admin/api/v1/models/1     {"cost_in_per_mtok": -1e999}      -> 500

Three of those four fields are **not numbers at all**: the quote is of the caller's JSON value, not of
the field's declared type, which is why the fix is one app-level handler and not a guard per field.

So the assertions here are "the status is 422" and "the body parses as JSON and says which field" — the
first test on a *string* field, deliberately, so nobody repairs this by touching a float schema.
"""
from __future__ import annotations

import asyncio
import html as _html
import json
import math
import os
import re

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import _json_safe, app
from buncha_ai.models import User, VirtualProfile, VirtualStrategy

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# The three values, spelled as JSON allows a permissive parser to accept them. `1e999` is the quiet one:
# it is a well-formed JSON number, so a client that serialised an overflowed float never sees it arrive
# as an infinity.
NON_FINITE_BODIES = {
    "NaN": '{"name": NaN}',
    "Infinity": '{"name": 1e999}',
    "-Infinity": '{"name": -1e999}',
}


@pytest.fixture(autouse=True)
def _ensure_schema():
    with TestClient(app):
        yield


def _client() -> TestClient:
    client = TestClient(app)
    client.get("/login")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303
    return client


def _profile_row() -> int:
    """A live profile owned by the bootstrap admin, on a strategy the refusal must not move."""
    async def _go() -> int:
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            profile = VirtualProfile(owner_id=admin.id, name="strategy-flash",
                                     strategy=VirtualStrategy.fastest, entries_json="[]")
            s.add(profile)
            await s.commit()
            await s.refresh(profile)
            return profile.id

    return asyncio.run(_go())


def _profile_strategy(profile_id: int) -> VirtualStrategy:
    async def _go() -> VirtualStrategy:
        async with get_session_factory()() as s:
            return (await s.get(VirtualProfile, profile_id)).strategy

    return asyncio.run(_go())


def _error_flash(client: TestClient, path: str) -> str:
    errors = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>',
                             client.get(path).text, re.S):
        if match.group(1) == "error":
            text = _html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
            errors.append(re.sub(r"\s+", " ", text).strip())
    assert errors, f"expected an error flash on {path}"
    return " | ".join(errors)


# --------------------------------------------------------------------------- the 500
@pytest.mark.parametrize("spelling,raw", sorted(NON_FINITE_BODIES.items()))
def test_a_non_finite_value_in_a_string_field_is_a_readable_422(spelling: str, raw: str):
    """`name` is a string field, and `NaN` is not one — so the refusal is already decided and correct.

    It still cannot leave the building: Starlette will not encode the refused value, and that used to
    take the whole response with it. A *string* field is the case that proves the fix is general,
    because nothing about a float schema can explain it.
    """
    with _client() as client:
        r = client.post("/admin/api/v1/keys", content=raw.encode(),
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 422, (
            f"{spelling}: a 500 here is #663 — the refusal could not encode its own quote "
            f"(status {r.status_code})")
        body = json.loads(r.text)  # a non-JSON body is the same bug in a different costume
        detail = body["detail"]
        assert detail[0]["loc"] == ["body", "name"], detail
        assert detail[0]["input"] == spelling, (
            f"the refusal must quote the value back as the caller spelled it: {detail}")


def test_the_quoted_value_is_the_one_the_caller_can_compare_against():
    """Dropping `input` would also stop the crash, and would be the wrong fix.

    `detail[].input` is the only field that tells a caller *what* it sent, and the most likely caller is
    a Python client whose own `json.dumps` emitted `NaN` without showing it. A test that only checked
    "is JSON" would pass on a body that had quietly removed the answer.
    """
    with _client() as client:
        r = client.post("/admin/api/v1/users",
                        content=b'{"username": NaN, "password": "whatever-123"}',
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 422, r.status_code
        detail = r.json()["detail"]
        target = [d for d in detail if d["loc"] == ["body", "username"]]
        assert target, detail
        assert target[0]["input"] == "NaN", target


def test_a_float_field_refuses_an_overflow_without_500():
    """A price field is where it was found, so keep one covered here as well as in #661's tests."""
    with _client() as client:
        for raw in ['{"cost_in_per_mtok": 1e999}', '{"cost_in_per_mtok": NaN}']:
            r = client.patch("/admin/api/v1/models/999999", content=raw.encode(),
                             headers={"Content-Type": "application/json"})
            assert r.status_code in (404, 422), (raw, r.status_code, r.text[:160])
            assert r.status_code != 500, raw


# --------------------------------------------------------------------------- the envelope is unchanged
def test_an_ordinary_validation_error_is_left_exactly_as_fastapi_renders_it():
    """The handler must be invisible to every error that does not involve a non-finite float.

    Clients and this repo's own tests read `detail[].{type,loc,msg,input}` — #660's profile tests assert
    a `missing` error, for one. Asserted against the encoder the framework itself uses, rather than a
    hand-written literal, so a FastAPI upgrade that adds a field cannot be mistaken for a regression
    here.
    """
    with _client() as client:
        r = client.post("/admin/api/v1/keys", content=b"{}",
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail[0]["type"] == "missing", detail
        assert detail[0]["loc"] == ["body", "name"], detail
        assert detail[0]["msg"] == "Field required", detail
        assert "input" in detail[0], detail
        assert r.json() == {"detail": jsonable_encoder(detail)}, (
            "the handler changed the envelope rather than the un-encodable value")


def test_the_web_doors_validation_error_still_reaches_the_caller():
    """A cleared mandatory field on a web form is the page's refusal, not the framework's JSON (#757).

    #660 deliberately kept a *missing* `strategy` loud — 422 rather than a quiet success — and #757's
    ruling reads that as loudness, not a status code: a 303 carrying the flash `strategy: Field
    required` is loud, and the quiet-success mistake #660 refused does not occur. So #745's rule wins
    on this surface and the refusal is the page's own sentence, like the other mandatory fields. #663's
    subject — the refusal reaches the caller encoded and legible — survives with the flash as the
    encoded refusal; the 422 body this test used to assert still has the tests above it.
    """
    with _client() as client:
        profile_id = _profile_row()
        r = client.post(f"/virtual/{profile_id}",
                        data={"strategy": "", "entries": "", "share_scope": "owner",
                              "csrf_token": client.cookies.get("lr_csrf")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, "/virtual") == "strategy: Field required"
        assert _profile_strategy(profile_id) is VirtualStrategy.fastest, "the refusal wrote nothing"


# --------------------------------------------------------------------------- the helper itself
def test_the_sanitizer_only_touches_the_values_json_cannot_hold():
    """A unit check on the recursion, so the guard cannot grow into a re-encoding of every error.

    Integers, booleans and `None` pass through — `bool` is a subclass of `int` and never of `float`, so
    the `isinstance` test cannot catch a True and call it a number.
    """
    source = {
        "detail": [
            {"loc": ["body", "a"], "input": float("nan"), "ctx": {"limit": 1}},
            {"loc": ["body", "b"], "input": [float("inf"), float("-inf"), 3, 0.5, None, True]},
        ],
        "url": "/admin/api/v1/keys",
    }
    safe = _json_safe(source)
    assert safe["detail"][0]["input"] == "NaN"
    assert safe["detail"][1]["input"] == ["Infinity", "-Infinity", 3, 0.5, None, True]
    assert safe["detail"][0]["ctx"] == {"limit": 1}
    assert safe["url"] == "/admin/api/v1/keys"
    json.dumps(safe)  # the whole point: this is now encodable

    untouched = _json_safe({"loc": ["body", "x"], "v": 1, "s": "1e999"})
    assert untouched == {"loc": ["body", "x"], "v": 1, "s": "1e999"}
    assert not math.isfinite(float("nan"))  # and the values it *does* change really are the odd ones
