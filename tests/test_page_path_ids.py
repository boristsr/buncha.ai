"""#777: a page URL whose id segment cannot be read answers the page, not the framework.

`GET /servers/0x1/edits` is a route the router knows, so it routes — and then the framework refuses the
id with `422` and a JSON body, which a browser shows as a page of `int_parsing` where the card, the
table and the navigation used to be. #771 removed that experience for **query** filters, where the page
has a default to fall back to; a path id has no default, so the answer here is the route's own miss:
the same redirect to the list the handler writes for "no such row", with #229's sentence naming the
segment that could not be used.

The assertions therefore run in both directions. A browser gets the list, the sentence, and none of the
framework's vocabulary (#771's `_warn`-style check). A machine caller gets exactly what #660 and #776
documented: the `422` with `type` and `loc` intact — including on a page route, and including on the
REST door when a browser's `Accept` header happens to arrive there.

The last two tests are the door's own edges: it fires on a refusal about a **path** segment only, and
every page route that carries a typed id names its list page, so a route added next month cannot
quietly reopen the gap.
"""
from __future__ import annotations

import asyncio
import html
import inspect
import os
import re
from urllib.parse import quote

import pytest
from fastapi.exceptions import RequestValidationError
from fastapi.requests import Request
from fastapi.testclient import TestClient

from buncha_ai.admin import web as admin_web
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, RequestLog, Server, ShareScope, utcnow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# What a navigation actually sends. The door's whole test is this header: it is the caller saying it
# will render the response, and `curl` (no `Accept`) and `fetch` (`*/*`) are not saying that.
BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
FRAMEWORK_WORDS = ("int_parsing", "less_than_equal", "unable to parse string as an integer",
                   "Input should be a valid", "Input should be less than")


def _seed() -> dict[str, int]:
    """One server and one ledger row, so the two pages have a real id to render when asked politely."""
    out: dict[str, int] = {}

    async def _go() -> None:
        async with get_session_factory()() as session:
            srv = Server(name="probe-path-id", owner_id=1, engine_url="http://127.0.0.1:59993",
                         connect_mode=ConnectMode.direct, share_scope=ShareScope.owner)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            out["server_id"] = srv.id
            row = RequestLog(ts=utcnow(), model_requested="probe-model", model_resolved="probe-model",
                             server_id=srv.id, status=200, latency_ms=40)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            out["log_id"] = row.id

    asyncio.run(_go())
    return out


def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303


def _flash(page: str) -> str:
    """The page's error flash as a reader sees it, with Jinja's escaping undone."""
    parts = (re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
             for m in re.finditer(r'class="flash flash-error"[^>]*>(.*?)</div>', page, re.S))
    return " | ".join(parts)


# (method, url with an unreadable id segment, the list page, what the segment names). Both doors a
# browser meets are here: the page renders and the form posts. A stale bookmark and a form that was
# rendered before the row was deleted arrive the same way, and neither should land on framework
# vocabulary. The POST routes are POST-only, so Starlette answers 405 for a GET before anything else.
PAGE_ROUTES = [
    ("get", "/servers/banana/edits", "/servers", "server"),
    ("get", "/requests/banana", "/requests", "request"),
    ("get", "/keys/banana/config", "/keys", "key"),
    ("post", "/servers/banana/delete", "/servers", "server"),
    ("post", "/keys/banana/revoke", "/keys", "key"),
    ("post", "/users/pending/banana/approve", "/users", "account"),
    ("post", "/virtual/banana/delete", "/virtual", "virtual model"),
    ("post", "/peers/banana/delete", "/peers", "peer"),
    ("post", "/model-params/banana", "/model-params", "model parameter"),
    ("post", "/model-costs/banana", "/model-costs", "model cost"),
    ("post", "/tokens/banana/revoke", "/tokens", "session"),
]


@pytest.mark.parametrize(("method", "url", "list_url", "noun"), PAGE_ROUTES)
def test_a_browser_asking_for_a_page_that_names_nothing_gets_its_list(method, url, list_url, noun):
    """Every surface in the table: 303 to the list, and a sentence naming the segment it could not use."""
    with TestClient(app) as client:
        _login(client)
        client.get(list_url)  # a CSRF cookie, as every real form has one
        if method == "post":
            r = client.post(url, headers=BROWSER,
                            data={"csrf_token": client.cookies.get("lr_csrf")},
                            follow_redirects=False)
        else:
            r = client.get(url, headers=BROWSER, follow_redirects=False)
        assert r.status_code == 303, f"{url}: {r.status_code} {r.text[:200]}"
        assert r.headers["location"] == list_url
        page = client.get(list_url)
        assert page.status_code == 200
        warn = _flash(page.text)
        assert '"banana" is not a ' + noun + " id" in warn, warn
        assert f"showing the {noun} list" in warn, warn
        for word in FRAMEWORK_WORDS:
            assert word not in page.text, f"{url} leaked {word!r} into {list_url}"


@pytest.mark.parametrize("path", ["0x1", "1.5", "1e3", "banana", "9999999999999999999999", " "])
def test_a_segment_a_person_could_type_is_a_flash_not_a_schema(path):
    """The shapes #777 measured, and the out-of-range id #776 bounded, all answer the same way.

    `9999999999999999999999` is the interesting one: it passes `int_parsing` and fails #776's SQLite
    ceiling, so it is a *different* framework refusal arriving at the same door. A browser cannot tell
    those apart and should not have to.
    """
    with TestClient(app) as client:
        _login(client)
        r = client.get(f"/servers/{quote(path)}/edits", headers=BROWSER, follow_redirects=False)
        assert r.status_code == 303, f"{path}: {r.status_code} {r.text[:200]}"
        assert r.headers["location"] == "/servers"
        warn = _flash(client.get("/servers").text)
        assert "is not a server id — showing the server list." in warn, warn


@pytest.mark.parametrize("accept", [None, "*/*", "application/json", "text/*"])
@pytest.mark.parametrize("url", ["/servers/banana/edits", "/requests/banana", "/keys/banana/config"])
def test_a_machine_caller_reading_a_page_route_still_gets_json(accept, url):
    """#660's rule is about the caller, not the route: no `text/html` in, no HTML answer out.

    `text/*` is included because it is what a script that knows it wants *some* text sends, and it is
    not a promise that a person will read the body. The 422 and its `type`/`loc` are the contract.
    """
    headers = {} if accept is None else {"Accept": accept}
    with TestClient(app) as client:
        _login(client)
        r = client.get(url, headers=headers)
        assert r.status_code == 422, f"{url} [{accept}]: {r.status_code} {r.text[:200]}"
        assert "application/json" in r.headers["content-type"]
        detail = r.json()["detail"]
        assert detail[0]["loc"][0] == "path", detail


def test_the_rest_door_keeps_its_json_even_for_a_browser():
    """The page door is a rule about pages. `/admin/api/v1` is a machine surface (#660)."""
    with TestClient(app) as client:
        _login(client)
        r = client.get("/admin/api/v1/servers/0x1", headers=BROWSER)
        assert r.status_code == 422, r.status_code
        assert r.json()["detail"][0]["loc"] == ["path", "server_id"]


def test_a_real_id_still_renders_its_page():
    """Nothing here moves a working link: the same URLs with a real row answer with their pages."""
    ids = _seed()
    with TestClient(app) as client:
        _login(client)
        for url in (f"/servers/{ids['server_id']}/edits", f"/requests/{ids['log_id']}",
                    "/servers/1/edits"):
            r = client.get(url, headers=BROWSER)
            assert r.status_code == 200, f"{url}: {r.status_code} {r.text[:160]}"


def test_a_row_that_simply_does_not_exist_keeps_the_routes_own_sentence():
    """A number the route can look up is the route's miss, unchanged (#206's visibility wording).

    The door is only for a segment the framework refused before any handler ran. `999999` is a valid
    id that names nothing, and the sentence for that has belonged to the route since #408.
    """
    _seed()
    with TestClient(app) as client:
        _login(client)
        r = client.get("/requests/999999", headers=BROWSER, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/requests"
        warn = _flash(client.get("/requests").text)
        assert "Request not found." in warn, warn
        assert "is not a request id" not in warn, warn


def test_the_sentence_names_the_segment_without_printing_markup():
    """The value is quoted back — and a segment carrying markup stays text (#285's escape rule)."""
    with TestClient(app) as client:
        _login(client)
        r = client.get("/servers/" + quote('<img src=x onerror=alert(1)>') + "/edits",
                       headers=BROWSER, follow_redirects=False)
        assert r.status_code == 303
        page = client.get("/servers").text
        assert "<img src=x" not in page, "the flash rendered the segment as markup"
        assert "&lt;img" in page or "&#" in page, "the segment vanished instead of being named"


def _scope(url: str, path_params: dict[str, str], accept: str | None) -> Request:
    headers = [] if accept is None else [(b"accept", accept.encode())]
    scope = {"type": "http", "method": "GET", "path": url, "raw_path": url.encode(),
             "query_string": b"", "headers": headers, "cookies": {}, "path_params": path_params,
             "scheme": "http", "server": ("test", 80), "client": ("127.0.0.1", 1)}
    return Request(scope)


def _refusal(loc: tuple[str, ...]) -> RequestValidationError:
    return RequestValidationError(
        [{"type": "int_parsing", "loc": loc, "msg": "Input should be a valid integer",
          "input": "banana", "url": "https://errors.pydantic.dev/2/x/int_parsing"}])


@pytest.mark.parametrize(("url", "params", "loc"), [
    # A page URL, but the refusal is about a body field: the caller named a row it could find, and
    # #660's JSON sentence about the field is the better answer. Today's behaviour, pinned as scope.
    ("/servers/1/enabled", {"server_id": "1"}, ("body", "enabled")),
    # Not a page surface at all.
    ("/admin/api/v1/servers/0x1", {"server_id": "0x1"}, ("path", "server_id")),
    ("/settings/reset/banana", {"key": "banana"}, ("path", "key")),
    ("/digest.txt", {}, ("path", "nothing")),
])
def test_the_door_fires_on_nothing_else(url, params, loc):
    """The three ways out of `page_id_failure` other than "not a browser", each asserted directly."""
    request = _scope(url, params, "text/html")
    assert asyncio.run(admin_web.page_id_failure(request, _refusal(loc))) is None


def test_a_browser_header_is_the_only_thing_that_opens_the_door():
    request = _scope("/servers/banana/edits", {"server_id": "banana"}, "*/*")
    assert asyncio.run(admin_web.page_id_failure(request, _refusal(("path", "server_id")))) is None


def test_every_page_route_with_a_typed_id_names_its_list_page():
    """A route added next month cannot reopen the gap by forgetting the table.

    Every `{...}` segment on these routes is annotated `RowId` (an int) or `str`; only the ints are
    refused by the framework, and each surface needs its own list page and noun in
    `_PAGE_ID_SPACES` for the door to answer with the page.
    """
    missing = []
    for route in admin_web.router.routes:
        template = getattr(route, "path", "")
        params = re.findall(r"{(\w+)}", template)
        if not params:
            continue
        signature = inspect.signature(route.endpoint)
        typed = [p for p in params if p in signature.parameters
                 and re.search(r"\b(int|RowId)\b", str(signature.parameters[p].annotation))]
        head = "/" + template.lstrip("/").split("/", 1)[0]
        if typed and head not in admin_web._PAGE_ID_SPACES:
            missing.append(f"{route.path} carries {typed} and {head} is not listed")
    assert not missing, "\n".join(missing)
