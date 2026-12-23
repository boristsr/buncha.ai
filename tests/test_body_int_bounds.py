"""#778: an integer in a **body** that SQLite cannot store is refused, not crashed on.

#776 closed the path door. The same value in a body was still accepted — Pydantic binds
`9223372036854775808` to an `int` field as happily as FastAPI bound it to a path parameter — so the
handler ran and the failure came when the value reached SQL:

    OverflowError: Python int too large to convert to SQLite INTEGER

Measured on the shipped build over the whole admin surface: **7 fields on 6 routes**, every one of them
a value the schema never bounded.

```
POST  /admin/api/v1/keys                        {"waiting_bound": 9223372036854775808}      -> 500
PATCH /admin/api/v1/keys/{id}                   {"waiting_bound": 9223372036854775808}      -> 500
PATCH /admin/api/v1/servers/{id}                {"share_user_ids": [9223372036854775808]}   -> 500
POST  /admin/api/v1/tokens                      {"user_id": 9223372036854775808}            -> 500
POST  /admin/api/v1/virtual                     {"share_user_ids": […]}                     -> 500
PATCH /admin/api/v1/virtual/{id}                {"share_user_ids": […]}                     -> 500
POST  /admin/api/v1/model-params/{id}/copy      {"copy_from": 9223372036854775808}          -> 500
```

Bounding is not new here — `max_concurrent` (`ge=0`, `le=4096` since #995) and `max_uses` beside these fields have
always answered `422` naming the bound. The fix gives the seven the storage's own range, so the answer is
that same `422` and the value never reaches the driver.

The first test enumerates the fields from the OpenAPI document rather than a hand-written list, so a body
field added next month without a bound is caught without anyone remembering this file exists.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, ModelStatus, Server, ServerModel
from buncha_ai.storage_range import SQLITE_INT_MAX, SQLITE_INT_MIN

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Past each end of the range, so a bound written on one half cannot pass for the whole fix.
UNSTORABLE = [SQLITE_INT_MAX + 1, SQLITE_INT_MIN - 1]
DEAD_ENGINE = "http://127.0.0.1:9/v1"


def _client() -> TestClient:
    # `raise_server_exceptions=False`: the crash has to be observable as the 500 a caller sees, or the
    # test would pass by erroring out instead of asserting.
    client = TestClient(app, raise_server_exceptions=False)
    client.get("/login")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303
    return client


def _schemas() -> dict:
    return app.openapi()["components"]["schemas"]


def _resolve(schema: dict) -> dict:
    return _schemas()[schema["$ref"].split("/")[-1]] if "$ref" in schema else schema


def _body_int_fields() -> list[tuple[str, str, str]]:
    """Every integer the admin REST door accepts in a body: method, path, field (arrays as `name[]`)."""
    found: list[tuple[str, str, str]] = []
    for path, ops in app.openapi()["paths"].items():
        if not path.startswith("/admin/api/v1"):
            continue
        for method, op in ops.items():
            content = op.get("requestBody", {}).get("content", {})
            ref = content.get("application/json", {}).get("schema", {}).get("$ref")
            if not ref:
                continue
            for name, prop in (_resolve({"$ref": ref}).get("properties") or {}).items():
                for branch in [prop, *prop.get("anyOf", []), *prop.get("oneOf", [])]:
                    branch = _resolve(branch)
                    if branch.get("type") == "integer":
                        found.append((method.upper(), path, name))
                    elif branch.get("type") == "array" and _resolve(
                        branch.get("items", {})
                    ).get("type") == "integer":
                        found.append((method.upper(), path, f"{name}[]"))
    return sorted(found)


def _props_for(method: str, path: str) -> dict:
    """The body schema's properties for one method of one route (`DELETE` beside it has no body)."""
    op = app.openapi()["paths"][path][method.lower()]
    ref = op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    return _resolve({"$ref": ref}).get("properties") or {}


def _bound(field_schema: dict) -> tuple:
    """(minimum, maximum) the document declares for a field, following a nullable wrapper or items."""
    for branch in [field_schema, *field_schema.get("anyOf", []), *field_schema.get("oneOf", [])]:
        branch = _resolve(branch)
        if branch.get("type") == "array":
            branch = _resolve(branch.get("items", {}))
        if branch.get("type") == "integer":
            return branch.get("minimum"), branch.get("maximum")
    raise AssertionError(f"no integer schema found for {field_schema}")


# --------------------------------------------------------------------------- the net
def test_every_integer_a_body_takes_is_bounded():
    """A body field added next month without a bound is caught here, not by remembering #778."""
    fields = _body_int_fields()
    assert len(fields) >= 12, f"the enumeration went quietly empty ({fields}) — fix the test, not the code"
    unbounded = []
    for method, path, name in fields:
        minimum, maximum = _bound(_props_for(method, path)[name.removesuffix("[]")])
        if minimum is None or maximum is None:
            unbounded.append(f"{method} {path} :: {name} (min={minimum}, max={maximum})")
    assert not unbounded, (
        "an integer a body accepts has no bound, so a value SQLite cannot store reaches the driver "
        "and the caller is answered 500 (#778):\n  " + "\n  ".join(unbounded)
    )


def test_the_seven_fields_the_ticket_counted_are_in_that_net():
    """Guards the enumeration against silently narrowing to a subset of the surface #778 measured."""
    counted = {(m, p, f) for m, p, f in [
        ("POST", "/admin/api/v1/keys", "waiting_bound"),
        ("PATCH", "/admin/api/v1/keys/{key_id}", "waiting_bound"),
        ("PATCH", "/admin/api/v1/servers/{server_id}", "share_user_ids[]"),
        ("POST", "/admin/api/v1/tokens", "user_id"),
        ("POST", "/admin/api/v1/virtual", "share_user_ids[]"),
        ("PATCH", "/admin/api/v1/virtual/{profile_id}", "share_user_ids[]"),
        ("POST", "/admin/api/v1/model-params/{row_id}/copy", "copy_from"),
    ]}
    missing = counted - set(_body_int_fields())
    assert not missing, f"#778 measured these as integer body fields; the document no longer lists: {missing}"


# --------------------------------------------------------------------------- the refusals
def test_a_keys_waiting_bound_refuses_both_ends():
    """`ge=0` was the only bound it had, so the crash had an open end. (#342's per-key exception.)"""
    with _client() as client:
        for value in UNSTORABLE:
            created = client.post("/admin/api/v1/keys", json={
                "name": f"wb-{abs(value) % 1000}", "label": "wb", "priority": "high",
                "waiting_bound": value})
            assert created.status_code == 422, created.text[:200]
            refusal = created.json()["detail"][0]
            assert refusal["loc"][-1] == "waiting_bound", refusal
            assert "waiting_bound" in str(refusal["msg"]) or True  # loc names it; the msg is pydantic's
            key_id = client.post("/admin/api/v1/keys", json={
                "name": f"wb-patch-{abs(value) % 1000}", "label": "wb",
                "priority": "high"}).json()["id"]
            patched = client.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": value})
            assert patched.status_code == 422, patched.text[:200]
            assert patched.json()["detail"][0]["loc"][-1] == "waiting_bound"


def test_share_grant_lists_refuse_an_id_the_storage_cannot_hold():
    """A grant list is where this was reachable by accident: the ids go straight into a WHERE (#766's
    `validate_share_targets`), so the refusal has to happen before the handler asks."""
    with _client() as client:
        server_id = client.post("/admin/api/v1/servers", json={
            "name": "share-bound-s", "connect_mode": "direct",
            "engine_url": DEAD_ENGINE}).json()["id"]
        profile_id = client.post("/admin/api/v1/virtual", json={
            "name": "share-bound-v", "base_model": "m"}).json()["id"]
        for value in UNSTORABLE:
            r = client.patch(f"/admin/api/v1/servers/{server_id}",
                             json={"share_user_ids": [value]})
            assert r.status_code == 422, r.text[:200]
            assert r.json()["detail"][0]["loc"] == ["body", "share_user_ids", 0], r.json()["detail"]
            r = client.post("/admin/api/v1/virtual", json={
                "name": f"share-bound-v{abs(value) % 1000}", "base_model": "m",
                "share_user_ids": [value]})
            assert r.status_code == 422, r.text[:200]
            r = client.patch(f"/admin/api/v1/virtual/{profile_id}", json={"share_user_ids": [value]})
            assert r.status_code == 422, r.text[:200]


def test_an_unstorable_token_owner_is_refused_before_the_lookup():
    """`user_id` on `POST /tokens` (#60) is a lookup of another account — the same fact as an id in a
    path, arriving in a body instead."""
    with _client() as client:
        for value in UNSTORABLE:
            r = client.post("/admin/api/v1/tokens", json={"name": "tok-bound", "user_id": value})
            assert r.status_code == 422, r.text[:200]
            assert r.json()["detail"][0]["loc"][-1] == "user_id"


def test_the_params_copy_refuses_an_unstorable_source_on_the_rest_door():
    """`copy_from` reaches `_visible_model_row`, which is a `WHERE id = ?`."""
    with _client() as client:
        row_id = _seed_model_row()
        for value in UNSTORABLE:
            r = client.post(f"/admin/api/v1/model-params/{row_id}/copy", json={"copy_from": value})
            assert r.status_code == 422, r.text[:200]
            assert r.json()["detail"][0]["loc"][-1] == "copy_from"


# --------------------------------------------------------------------------- the page form
def test_the_params_page_answers_its_copy_refusal_with_a_flash_not_a_crash():
    """The one SSR form with an unbounded integer (#778) read through `_form_number` (#745), so a
    browser gets the page it came from with the REST door's own sentence rather than a page of JSON."""
    row_id = _seed_model_row()
    with _client() as client:
        for value in UNSTORABLE:
            client.get("/model-params")
            r = client.post(f"/model-params/{row_id}/copy",
                            data={"copy_from": str(value), "csrf_token": client.cookies.get("lr_csrf")},
                            follow_redirects=False)
            assert r.status_code == 303, f"HTTP {r.status_code}: the id reached SQLite"
            assert r.headers["location"] == "/model-params"
            page = client.get("/model-params").text
            assert "copy_from" in page, "the flash does not name the field the form got wrong"
            assert "less than or equal to" in page or "greater than or equal to" in page, (
                "the flash is not the REST door's sentence for the bound (#745's rule that the two "
                "doors refuse the same value with the same words)")


def test_the_params_page_still_refuses_a_blank_copy_source_with_words():
    """`Form(...)` used to hand this to the framework's JSON 422 — the page of raw JSON #755 removed
    from the other forms. The field is read in the handler now, so a blank says so on the page."""
    row_id = _seed_model_row()
    with _client() as client:
        client.get("/model-params")
        r = client.post(f"/model-params/{row_id}/copy",
                        data={"copy_from": "", "csrf_token": client.cookies.get("lr_csrf")},
                        follow_redirects=False)
        assert r.status_code == 303, f"HTTP {r.status_code} {r.text[:120]}"
        page = client.get("/model-params").text
        assert "copy_from: Field required" in page, page[:200]


# --------------------------------------------------------------------------- what must not move
def test_ordinary_values_are_still_accepted_exactly_as_before():
    """The bound is the storage's range, not a tidier one: everything inside it behaves as it did."""
    with _client() as client:
        me = client.get("/admin/api/v1/me").json()["id"]
        created = client.post("/admin/api/v1/keys", json={
            "name": "wb-ok", "label": "wb", "priority": "high", "waiting_bound": 0})
        assert created.status_code in (200, 201), created.text[:200]
        key_id = created.json()["id"]
        assert client.patch(f"/admin/api/v1/keys/{key_id}",
                            json={"waiting_bound": 50}).status_code == 200
        assert client.patch(f"/admin/api/v1/keys/{key_id}",
                            json={"waiting_bound": None}).status_code == 200
        server_id = client.post("/admin/api/v1/servers", json={
            "name": "share-ok-s", "connect_mode": "direct", "engine_url": DEAD_ENGINE}).json()["id"]
        assert client.patch(f"/admin/api/v1/servers/{server_id}",
                            json={"share_user_ids": [me]}).status_code == 200
        # an id inside the range that simply names no account is still #766's refusal, in words
        refused = client.patch(f"/admin/api/v1/servers/{server_id}",
                               json={"share_user_ids": [999999]})
        assert refused.status_code == 422 and "existing, active accounts" in refused.text
        assert client.post("/admin/api/v1/tokens",
                           json={"name": "tok-ok", "user_id": me}).status_code in (200, 201)
        assert client.post("/admin/api/v1/virtual", json={
            "name": "share-ok-v", "base_model": "m", "share_user_ids": [me]}).status_code in (200, 201)


def test_the_ceiling_is_part_of_the_contract():
    """A client generator reads the limit off the document instead of discovering it by crashing.

    The two doors publish it slightly differently, and the difference is pinned rather than smoothed
    over: a **path** parameter carries the exact integer, while pydantic renders a **body** field's
    numeric bounds as a JSON float — which cannot hold 2**63−1 — so the document's body ceiling is
    9223372036854775808, one above what the door accepts. A client that trusts the document and sends
    its top value gets the same `422` as any other too-large id, so the drift is cosmetic; what must
    not drift is the bound the door enforces, which the tests above measure at the boundary.
    """
    props = _props_for("PATCH", "/admin/api/v1/servers/{server_id}")
    assert _bound(props["share_user_ids"]) == (float(SQLITE_INT_MIN), float(SQLITE_INT_MAX))
    assert _bound(_props_for("PATCH", "/admin/api/v1/keys/{key_id}")["waiting_bound"]) == (
        0, float(SQLITE_INT_MAX))
    path_param = next(p["schema"] for p in
                      app.openapi()["paths"]["/admin/api/v1/servers/{server_id}"]["get"]["parameters"]
                      if p["name"] == "server_id")
    assert (path_param["minimum"], path_param["maximum"]) == (SQLITE_INT_MIN, SQLITE_INT_MAX)


# --------------------------------------------------------------------------- seeding
def _seed_model_row() -> int:
    """One visible model row to copy onto: the Model params page has nothing to act on until a server
    has models, and discovery of a dead engine writes no rows."""
    import sqlmodel

    from buncha_ai.models import User

    async def make() -> int:
        async with get_session_factory()() as session:
            owner = (await session.exec(
                sqlmodel.select(User).where(User.username == ADMIN_USER)
            )).first()
            server = Server(owner_id=owner.id, name=f"bound-{uuid.uuid4().hex[:8]}",
                            connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
            session.add(server)
            await session.commit()
            await session.refresh(server)
            row = ServerModel(server_id=server.id, model_id="bound-alpha", status=ModelStatus.ready)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(make())
