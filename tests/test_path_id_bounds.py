"""#776: an id SQLite cannot store is refused, not crashed on.

`9999999999999999999999` is a valid Python integer, so FastAPI binds it to an `int` path parameter and
the handler runs. The failure comes later, when the driver puts the value into a SQL statement — SQLite's
`INTEGER` is 64 bits — and the unhandled `OverflowError` leaves the caller with `500 Internal Server
Error`. Measured on the shipped build across the admin API: 35 routes, every method, both signs.

The route already knows how to answer an id that names no row:

```
GET /admin/api/v1/servers/999999      404 {"detail":"Server not found"}
GET /admin/api/v1/servers/-1          404 {"detail":"Server not found"}
GET /admin/api/v1/servers/banana      422 in FastAPI's shape
```

An id outside the storage range is the same fact stated further out — **no row can have it** — so it is
refused where it is parsed, with the door's own malformed-parameter answer (#660 keeps that answer JSON
on this door). Nothing else moves: `0`, `-1` and the widest storable id stay misses.

The first test enumerates the routes from the OpenAPI document rather than a hand-written list, so a
route added next month with an `int` path parameter is in this net without anyone remembering to add it.
Both doors are in it: the SSR routes had the same crash, and a framework refusal is what they already
answer for a path id that is not a number at all (`GET /servers/0x1/edits` is a page of JSON today).
#771's fuller rule — a browser gets the page, with the route's own "not found" flash — is the rest of
this work and is on its own ticket, because it means reading the id in every one of those handlers.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from buncha_ai.admin.row_id import SQLITE_INT_MAX, SQLITE_INT_MIN
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Beyond the storage in each direction, plus one spelling a script might build by accident.
UNSTORABLE = [SQLITE_INT_MAX + 1, SQLITE_INT_MIN - 1, 10**25, -(10**25)]


def _client() -> TestClient:
    # `raise_server_exceptions=False`: the crash this file is about has to be *observable* as the 500
    # a caller sees, or the test would pass by erroring out instead of asserting.
    client = TestClient(app, raise_server_exceptions=False)
    client.get("/login")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303
    return client


def _id_routes() -> list[tuple[str, str, list[str]]]:
    """Every admin REST route with an integer path parameter: method, path template, id names."""
    found = []
    for path, ops in app.openapi()["paths"].items():
        if not path.startswith("/admin/api/v1"):
            continue
        for method, op in ops.items():
            names = [p["name"] for p in op.get("parameters", [])
                     if p["in"] == "path" and p["schema"].get("type") == "integer"]
            if names:
                found.append((method.upper(), path, names))
    return sorted(found)


# --------------------------------------------------------------------------- the net
def test_the_id_routes_are_the_ones_the_ticket_counted():
    """Guard against the enumeration going quietly empty, which would make every test below vacuous."""
    routes = _id_routes()
    assert routes, "no route with an integer id found in the OpenAPI document"
    # 48 since #1199 added the peers' federation-key mint (`POST /peers/{peer_id}/federation-key`),
    # taking `RowId` like the routes beside it. Before that, 47 since #1230 added the two
    # deployment-channel routes (`DELETE /deployment-channels/{channel_id}`
    # and `POST /deployment-channels/{channel_id}/test`), each taking `RowId` like the routes beside
    # them. Before that, 45 since #1177 added the six peer routes (`GET`/`PATCH`/`DELETE /peers/{peer_id}`,
    # `POST /peers/{peer_id}/rotate-code`, and part 2's `POST /peers/{peer_id}/remote-code` and
    # `POST /peers/{peer_id}/handshake`), each taking `RowId` like the routes beside them. Before that,
    # 39 since #924 added `GET /servers/{server_id}/route-gaps`, which takes `RowId` like the route it
    # sits beside. Before that, 38 since #683 added `DELETE /channels/{channel_id}` and
    # `POST /channels/{channel_id}/test`, which take `RowId` like the other 36. A new route belongs in
    # this net by using the bound, and only then does the count go up here.
    assert len(routes) == 48, (
        f"#776 counted 35 routes with an id in the path, #691 added one, #683 two more, #924 one, "
        f"#1177 six, #1230 two and #1199 one; the document now says {len(routes)}. A new one needs the "
        f"bound, not a changed expectation here — see admin/row_id.py."
    )


def test_no_admin_route_turns_an_unstorable_id_into_a_500():
    """Every id route, every method, both directions past 64 bits: an answer, not a crash."""
    with _client() as client:
        for method, template, names in _id_routes():
            for name in names:
                for value in UNSTORABLE:
                    url = template.replace(f"{{{name}}}", str(value))
                    r = client.request(method, url, json={})
                    assert r.status_code < 500, (
                        f"{method} {url}: HTTP {r.status_code} — #776, the value reached SQLite "
                        f"and the driver raised"
                    )
                    assert r.headers.get("content-type", "").startswith("application/json"), (
                        f"{method} {url}: {r.status_code} answered "
                        f"{r.headers.get('content-type')!r} on the REST door"
                    )


def test_the_refusal_is_the_malformed_parameter_answer_this_door_already_gives():
    """`banana` is a 422 today; a number that cannot be stored is the same kind of mistake."""
    with _client() as client:
        banana = client.get("/admin/api/v1/servers/banana")
        huge = client.get(f"/admin/api/v1/servers/{SQLITE_INT_MAX + 1}")
        assert banana.status_code == 422
        assert huge.status_code == 422, huge.text[:200]
        detail = huge.json()["detail"]
        assert isinstance(detail, list), "not FastAPI's shape"
        refusal = detail[0]
        assert refusal["type"] == "less_than_equal", refusal
        assert refusal["ctx"]["le"] == SQLITE_INT_MAX, (
            f"the refusal does not name the ceiling it hit: {refusal}")
        assert refusal["loc"][-1] == "server_id", "the refusal must name the parameter"


def test_the_smallest_unstorable_negative_is_a_refusal_too():
    """The range is signed, so the crash had two ends; binding only the top one would fix half."""
    with _client() as client:
        r = client.get(f"/admin/api/v1/users/{SQLITE_INT_MIN - 1}")
        assert r.status_code == 422, r.text[:200]
        assert r.json()["detail"][0]["type"] == "greater_than_equal", r.json()["detail"]


# --------------------------------------------------------------------------- what must not move
def test_the_widest_storable_id_is_still_a_miss():
    """The bound is the storage limit, not a tidier one: the value just inside it reaches the handler."""
    with _client() as client:
        r = client.get(f"/admin/api/v1/servers/{SQLITE_INT_MAX}")
        assert r.status_code == 404, (
            f"HTTP {r.status_code}: an id SQLite can store must still be answered by the route "
            "('Server not found'), not by the bound")
        assert r.json() == {"detail": "Server not found"}


def test_ordinary_ids_are_untouched():
    """A real id is still an id, and the two misses this API has documented since #133 stay misses."""
    with _client() as client:
        created = client.post("/admin/api/v1/servers", json={
            "name": "idbound", "connect_mode": "direct", "engine_url": "http://127.0.0.1:9/v1"})
        assert created.status_code in (200, 201), created.text[:200]
        server_id = created.json()["id"]
        assert client.get(f"/admin/api/v1/servers/{server_id}").status_code == 200
        for miss in ("/admin/api/v1/servers/0", "/admin/api/v1/servers/-1",
                     "/admin/api/v1/servers/999999"):
            r = client.get(miss)
            assert r.status_code == 404, f"{miss}: HTTP {r.status_code} {r.text[:120]}"
            assert r.json() == {"detail": "Server not found"}


def test_the_ceiling_is_part_of_the_contract():
    """A client generator should see the limit rather than discover it by crashing."""
    params = app.openapi()["paths"]["/admin/api/v1/servers/{server_id}"]["get"]["parameters"]
    schema = next(p["schema"] for p in params if p["name"] == "server_id")
    assert schema["maximum"] == SQLITE_INT_MAX
    assert schema["minimum"] == SQLITE_INT_MIN


# --------------------------------------------------------------------------- the SSR door
def _page_id_routes() -> list[tuple[str, str, list[str]]]:
    """The same enumeration for the SSR routes: `/servers/{server_id}/edits`, `/keys/{key_id}/config`."""
    found = []
    for path, ops in app.openapi()["paths"].items():
        if path.startswith("/admin/api/v1"):
            continue
        for method, op in ops.items():
            names = [p["name"] for p in op.get("parameters", [])
                     if p["in"] == "path" and p["schema"].get("type") == "integer"]
            if names:
                found.append((method.upper(), path, names))
    return sorted(found)


def test_no_page_route_turns_an_unstorable_id_into_a_500():
    """The page door had the same crash: `/requests/999…`, `/keys/999…/config`, `/servers/999…/edits`."""
    routes = _page_id_routes()
    # 35 since #1203 added the six writes of the Peers page (`/peers/{peer_id}`, then `state`,
    # `rotate-code`, `remote-code`, `handshake` and `delete`), each taking `RowId` like the other 29:
    # a new route belongs in this net by using the bound, and only then does the count go up here.
    assert len(routes) == 35, (
        f"#776 counted 24 SSR routes with an id in the path; the document now says {len(routes)}. "
        "A new one needs the bound — see admin/row_id.py."
    )
    with _client() as client:
        for method, template, names in routes:
            for name in names:
                url = template.replace(f"{{{name}}}", str(SQLITE_INT_MAX + 1))
                # A form post without its body is refused for that too; what matters here is that the
                # id never reaches SQLite, so the answer cannot be a 500 either way.
                r = client.request(method, url, data={}, follow_redirects=False)
                assert r.status_code < 500, (
                    f"{method} {url}: HTTP {r.status_code} — #776 on the page door"
                )


def test_a_page_refuses_the_way_it_already_refused_a_name_that_is_not_an_id():
    """`/servers/0x1/edits` answers the framework's refusal today; a number that cannot be stored now
    answers the same. #771's rule that a browser gets the page instead is the unfinished half."""
    with _client() as client:
        not_an_id = client.get("/servers/0x1/edits", follow_redirects=False)
        unstorable = client.get(f"/servers/{SQLITE_INT_MAX + 1}/edits", follow_redirects=False)
        assert not_an_id.status_code == 422, not_an_id.status_code
        assert unstorable.status_code == not_an_id.status_code, unstorable.text[:200]
        assert unstorable.json()["detail"][0]["type"] == "less_than_equal"


def test_a_real_id_still_renders_the_page():
    """The bound must not disturb the only spelling a page's own links ever produce."""
    with _client() as client:
        created = client.post("/admin/api/v1/servers", json={
            "name": "idboundpage", "connect_mode": "direct",
            "engine_url": "http://127.0.0.1:9/v1"})
        server_id = created.json()["id"]
        trail = client.get(f"/servers/{server_id}/edits", follow_redirects=False)
        assert trail.status_code == 200, trail.status_code
        assert "<!doctype html>" in trail.text[:200].lower()
        # and the ordinary miss stays the page's own miss: a redirect with a flash, not a refusal
        miss = client.get("/servers/999999/edits", follow_redirects=False)
        assert miss.status_code == 303 and miss.headers["location"] == "/servers"
