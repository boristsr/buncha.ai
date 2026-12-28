"""#258: the admin surfaces have a request-body bound of their own.

§7's `max_request_body_bytes` is enforced in `proxy/router.py:_read_body`, which every `/v1` door goes
through; these three routes read their bodies through FastAPI/Starlette instead and had no bound at all.
What is being pinned here is the *boundary*, not one number: an import document is refused before it
reaches `yaml.safe_load`, and the two big forms are refused before Starlette buffers the form (Starlette
puts no limit on a form, including its file fields). The senders are admin accounts, so the point is
memory hygiene plus the rule that a bound belongs to the surface rather than to one function.

The `Content-Length` check is the ordinary path — a browser always announces — but the unannounced one
is asserted too, because that is the case a hand-written client can produce.

#600 added the rest of the surface: `AdminBodyFloor` bounds every admin-surface body in the ASGI stack,
before FastAPI parses it, because a route that declares `Form(...)` parameters cannot be guarded from
inside itself. What that guard must *not* do is as much a part of this ticket as what it does, so the
control halves are here: an ordinary form post still mints its key, a bodyless post still reports missing
fields, the inference surface keeps its own much larger ceiling, and the routes that already answered a
size refusal in their own wording still do.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select
from starlette.requests import ClientDisconnect, Request

from buncha_ai.admin.body_guard import (
    ADMIN_BODY_FLOOR_MESSAGE,
    MAX_ADMIN_BODY_BYTES,
    MAX_PUBLIC_FORM_BYTES,
    MAX_PUBLIC_FORM_FIELD_BYTES,
    MAX_PUBLIC_FORM_FIELDS,
    AdminBodyFloor,
    human_body_limit,
)
from buncha_ai.auth.keys import clear_key_cache
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, KeyPriority, User

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf") or ""
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf") or ""


def _flash_error(html: str) -> str:
    marker = 'class="flash flash-error">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _flash_or_empty(client: TestClient) -> str:
    html = client.get("/settings").text
    return _flash_error(html) if 'class="flash flash-error">' in html else ""


def _oversized() -> bytes:
    """A document one byte past the bound with a `payload` field large enough to carry it."""
    return b'{"servers": [], "payload": "' + b"x" * (MAX_ADMIN_BODY_BYTES + 1) + b'"}'


# --------------------------------------------------------------------------- config import
def test_an_announced_oversized_config_document_is_refused_before_the_read():
    with TestClient(app) as client:
        _login(client)
        r = client.post("/admin/api/v1/config?format=json", content=_oversized(),
                        headers={"content-type": "application/json"})
        assert r.status_code == 413, r.text
        assert "exceeds the 2 MB import limit" in r.json()["detail"]
        # Nothing was applied: a refusal on size is not a partial import.
        assert client.get("/admin/api/v1/config?format=json").json()["servers"] == []


def test_a_config_document_that_announces_nothing_is_still_refused():
    """Chunked transfer: `Content-Length` is absent, so the announced check cannot fire and the
    post-read check has to. httpx sends an iterable body as chunked, which is how a hand-written
    client can push a document past the bound without announcing it.
    """
    payload = _oversized()
    chunks = (payload[i:i + 64 * 1024] for i in range(0, len(payload), 64 * 1024))
    with TestClient(app) as client:
        _login(client)
        r = client.post("/admin/api/v1/config?format=json", content=chunks,
                        headers={"content-type": "application/json"})
        assert r.status_code == 413, r.text
        assert "exceeds the 2 MB import limit" in r.json()["detail"]


def test_a_real_document_still_imports():
    """The bound is not allowed to bite the ordinary case: an export-sized document goes through."""
    with TestClient(app) as client:
        _login(client)
        doc = client.get("/admin/api/v1/config?format=json").json()
        r = client.post("/admin/api/v1/config?format=json", json=doc)
        assert r.status_code == 200, r.text
        assert r.json()["servers_created"] == 0


# --------------------------------------------------------------------------- admin forms
def test_the_settings_form_refuses_an_oversized_submission_before_parsing_it():
    """The CSRF token is read from the form rather than declared as a `Form(...)` parameter precisely
    so this check stays above the body parse: a declared form parameter makes FastAPI buffer the body
    before the handler runs, i.e. the bound would sit below the thing it bounds.
    """
    with TestClient(app) as client:
        _login(client)
        r = client.post("/settings", data={"csrf_token": _csrf(client),
                                           "server_name": "y" * (MAX_ADMIN_BODY_BYTES + 1)},
                        follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/settings"
        assert "exceeds the 2 MB form limit" in _flash_error(client.get("/settings").text)
        # The submission wrote nothing.
        assert "server_name" not in client.get("/admin/api/v1/settings").json()["overrides"]


def test_the_model_params_form_refuses_an_oversized_submission():
    """Checked before the row lookup, so a submission that could never be applied does not even cost
    a query — which is also why a nonexistent row id still answers with the size flash."""
    with TestClient(app) as client:
        _login(client)
        r = client.post("/model-params/1", data={"csrf_token": _csrf(client),
                                                 "params_extra": "y" * (MAX_ADMIN_BODY_BYTES + 1)},
                        follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/model-params"
        assert "exceeds the 2 MB form limit" in _flash_error(client.get("/model-params").text)


def test_an_ordinary_form_submission_still_saves():
    with TestClient(app) as client:
        _login(client)
        r = client.post("/settings", data={"csrf_token": _csrf(client), "server_name": "Galloping"},
                        follow_redirects=False)
        assert r.status_code == 303
        assert "csrf rejected" not in _flash_or_empty(client)
        assert client.get("/admin/api/v1/settings").json()["overrides"]["server_name"] == "Galloping"


def test_the_limit_is_spelled_the_way_the_proxy_spells_it():
    """One formatter for both surfaces (#271's precedent), so the admin flash and the proxy's 413
    cannot quote two different renderings of the same bound."""
    assert human_body_limit(MAX_ADMIN_BODY_BYTES) == "2 MB"
    assert human_body_limit(4096) == "4 KB"


# --------------------------------------------------------------------------- public forms (#448)
#
# `/login` and `/signup` are the routes where the sender is not an account the router trusts, and until
# #448 the only ceiling on them was Starlette's own parser defaults: `max_fields=1000` by
# `max_part_size=1 MiB`, about 1 GB of peak resident memory per request. What these tests pin is that the
# product's bound sits *above* the parse on those routes, and that it fires on the unannounced body too.

def _public_oversized_field() -> str:
    """One field one byte past the per-field ceiling — the shape a hand-written POST takes."""
    return "y" * (MAX_PUBLIC_FORM_FIELD_BYTES + 1)


def test_the_login_form_refuses_an_oversized_body_before_it_is_parsed():
    with TestClient(app) as client:
        client.get("/login")
        r = client.post("/login", data={"csrf_token": _csrf(client), "username": "someone",
                                        "password": _public_oversized_field()},
                        follow_redirects=False)
        assert r.status_code == 413, r.text
        assert "exceeds the 512 KB form limit" in r.text
        # A refusal on size is not a failed sign-in: the page says nothing about credentials.
        assert "Invalid username or password" not in r.text


def test_a_login_body_that_announces_nothing_is_still_refused():
    """Chunked transfer: no `Content-Length`, so the announced check cannot fire and the explicit parser
    limits passed by `read_public_form` have to. This is the case `body_guard.py` used to hand to a
    post-read check that these routes did not have."""
    body = ("csrf_token=not-a-token&username=someone&password=" + _public_oversized_field()).encode()
    chunks = (body[i:i + 32 * 1024] for i in range(0, len(body), 32 * 1024))
    with TestClient(app) as client:
        client.get("/login")
        r = client.post("/login", content=chunks,
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 413, r.text
        assert "exceeds the 512 KB form limit" in r.text


def test_the_login_form_refuses_more_fields_than_a_login_form_has():
    """The field-count limit is the other half: 1000 short fields is a fraction of the byte ceiling and
    was still accepted at the framework default."""
    body = ("&".join(["csrf_token=not-a-token", "username=someone"]
                     + [f"junk{i}=v" for i in range(MAX_PUBLIC_FORM_FIELDS)])).encode()
    with TestClient(app) as client:
        client.get("/login")
        r = client.post("/login", content=body,
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 413, r.text
        assert "exceeds the 512 KB form limit" in r.text


def test_a_public_form_refuses_a_file_it_has_no_field_for():
    """No public form carries a file part, so `MAX_PUBLIC_FORM_FILES = 0` refuses one on the way in
    rather than letting Starlette spool it."""
    with TestClient(app) as client:
        client.get("/login")
        r = client.post("/login",
                        data={"csrf_token": _csrf(client), "username": "someone"},
                        files={"payload": ("payload.txt", b"x" * 4096)},
                        follow_redirects=False)
        assert r.status_code == 413, r.text
        assert "accepts no files" in r.text


def test_the_signup_form_refuses_an_oversized_body_without_spending_the_address_token():
    """#290's rule: a submission that cost nothing must not spend the address's token. The size refusal
    runs before the bucket is charged, so a genuine applicant behind the same address is unaffected."""
    with TestClient(app) as client:
        client.get("/signup")
        bad = client.post("/signup", data={"csrf_token": _csrf(client), "username": "camp.size",
                                           "password": _public_oversized_field()},
                          follow_redirects=False)
        assert bad.status_code == 413, bad.text
        assert "exceeds the 512 KB form limit" in bad.text
        good = client.post("/signup", data={"csrf_token": _csrf(client), "username": "camp.size.ok",
                                            "password": "passw0rd123"},
                           follow_redirects=False)
        assert good.status_code in (303, 422), good.text
        assert "Too many sign-up attempts" not in good.text


def test_an_ordinary_sign_in_still_works_after_the_form_became_a_manual_read():
    """The bound is not allowed to bite the ordinary case, and the manual read must keep the required
    fields' behaviour: a real credential pair still signs in, and a wrong one still answers 401."""
    with TestClient(app) as client:
        client.get("/login")
        csrf = _csrf(client)
        r = client.post("/login", data={"username": ADMIN_USER, "password": "wrong-password",
                                        "csrf_token": csrf}, follow_redirects=False)
        assert r.status_code == 401, r.text
        assert "Invalid username or password." in r.text
        _login(client)
        assert client.get("/").status_code == 200


def test_the_public_bound_is_tighter_than_the_admin_one_and_far_below_the_default():
    """The two surfaces have different senders, so they have different bounds — and the public one is the
    point of #448: the framework default it replaces works out at ~1 GB per request."""
    assert MAX_PUBLIC_FORM_BYTES < MAX_ADMIN_BODY_BYTES
    assert MAX_PUBLIC_FORM_BYTES == MAX_PUBLIC_FORM_FIELDS * MAX_PUBLIC_FORM_FIELD_BYTES
    assert MAX_ADMIN_BODY_BYTES * 1000 // MAX_PUBLIC_FORM_BYTES == 4000


# --------------------------------------------------------------------------- surface-wide floor (#600)
def _oversized_form_body() -> bytes:
    """One byte past the admin ceiling, in the shape a form post takes."""
    return b"csrf_token=not-a-token&name=over-size&junk=" + b"z" * (MAX_ADMIN_BODY_BYTES + 1)


def _admin_user_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            return (await s.exec(select(User).where(User.username == ADMIN_USER))).first().id

    return asyncio.run(_go())


def _mint_client_key() -> str:
    """A real client key: the inference-surface test needs a caller the keyless ceiling does not apply to."""
    raw = generate_client_key()
    admin_id = _admin_user_id()  # resolved outside the loop below: this helper runs its own `asyncio.run`

    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ClientKey(user_id=admin_id, name=f"floor-{uuid.uuid4().hex[:6]}",
                            key_hash=hash_token(raw), key_prefix=key_prefix(raw),
                            priority=KeyPriority.medium))
            await s.commit()

    asyncio.run(_go())
    clear_key_cache()
    return raw


def test_an_unguarded_form_route_refuses_an_announced_oversized_body():
    """`POST /keys` declares `Form(...)` parameters and had no bound of its own, which is #600's whole
    finding: FastAPI parses the fields before the handler, the session check and the CSRF check run, so
    nothing those routes do could sit above the read. The floor is what sits above it."""
    with TestClient(app) as client:
        _login(client)
        before = len(client.get("/admin/api/v1/keys").json())
        r = client.post("/keys", content=_oversized_form_body(),
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 413, r.text
        assert ADMIN_BODY_FLOOR_MESSAGE in r.text
        # Nothing was created: a refusal on size is not a key that happens to be large.
        assert len(client.get("/admin/api/v1/keys").json()) == before


def test_an_unguarded_form_route_refuses_a_chunked_oversized_body():
    """Chunked transfer, no `Content-Length`: the announced check cannot fire, and the framework's own
    ceiling is 1000 fields at 1 MiB each. Unlike #258's post-read check, the refusal lands *during* the
    read, so the bytes past the ceiling are never buffered in the process that carries the inference streams."""
    body = _oversized_form_body()
    chunks = (body[i:i + 64 * 1024] for i in range(0, len(body), 64 * 1024))
    with TestClient(app) as client:
        _login(client)
        r = client.post("/keys", content=chunks,
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 413, r.text
        assert ADMIN_BODY_FLOOR_MESSAGE in r.text


def test_an_admin_api_json_write_is_bounded_before_fastapi_validates_it():
    """The REST surface reads JSON through FastAPI's validation, which buffers the body first, so it had the
    same gap as the forms. A 413 is the answer to 'too big'; a body that is merely invalid is still a 422."""
    with TestClient(app) as client:
        _login(client)
        big = {"name": "over-size", "engine_url": "http://127.0.0.1:59999",
               "description": "y" * (MAX_ADMIN_BODY_BYTES + 1)}
        r = client.post("/admin/api/v1/servers", json=big)
        assert r.status_code == 413, r.text
        assert ADMIN_BODY_FLOOR_MESSAGE in r.text
        # A value the schema still refuses (#697 moved the floor to 0, so `0` itself is a valid
        # body now and would have made this assertion prove nothing).
        small = client.post("/admin/api/v1/servers", json={"max_concurrent": -1})
        assert small.status_code == 422, small.text


def test_the_floor_leaves_the_inference_surface_to_its_own_ceiling():
    """A 3 MB prompt is over this floor and under §7's `max_request_body_bytes` (64 MB for a keyed caller).
    `/v1` bounds itself in `proxy/router.py:_read_body`, at a ceiling that exists precisely because a prompt
    is a payload and a form is not — so the proxy's own answer is the one that arrives, not the floor's."""
    raw = _mint_client_key()
    with TestClient(app) as client:
        r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"},
                        json={"model": f"no-such-model-{uuid.uuid4().hex[:6]}",
                              "messages": [{"role": "user", "content": "x" * (3 * 1024 * 1024)}]})
        assert r.status_code == 404, r.text
        assert r.json()["error"]["code"] == "model_not_found"


def test_the_guarded_routes_siblings_are_bounded_by_the_floor():
    """The exemption names one segment, and this is the tripwire that keeps it that way. Of the three
    `model-params` POST routes only `POST /model-params/{row_id}` reads its own form (#258); `/copy` and
    `/apply` declare `Form(...)` parameters and have no guard of their own, so an exemption written against
    the prefix would have left the two routes this ticket exists to bound back outside it."""
    with TestClient(app) as client:
        _login(client)
        for path in ("/model-params/1/copy", "/model-params/1/apply"):
            r = client.post(path, content=_oversized_form_body(),
                            headers={"content-type": "application/x-www-form-urlencoded"},
                            follow_redirects=False)
            assert r.status_code == 413, (path, r.text)
            assert ADMIN_BODY_FLOOR_MESSAGE in r.text, (path, r.text)


def test_a_route_that_answers_a_size_refusal_in_its_own_wording_still_does():
    """/login is exempt from the floor on purpose: its own guard is four times tighter and its sentence
    names the limit the caller broke. The exemption is degradation-safe — a route that ever loses its own
    guard is still bounded here, at the same ceiling — but the wording is what this pins."""
    with TestClient(app) as client:
        client.get("/login")
        body = ("csrf_token=not-a-token&username=someone&password="
                + "y" * (MAX_ADMIN_BODY_BYTES + 1)).encode()
        r = client.post("/login", content=body,
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 413, r.text
        assert "exceeds the 512 KB form limit" in r.text
        assert ADMIN_BODY_FLOOR_MESSAGE not in r.text


def test_an_ordinary_form_post_still_mints_its_key_through_the_floor():
    """The floor reads the body itself and replays it, which is the risk in this design: the ordinary case
    must be untouched. The fields arrive, the CSRF cookie still matches, and the key is really created."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as client:
        _login(client)
        r = client.post("/keys", data={"name": f"floor-{tag}", "priority": "medium",
                                       "csrf_token": _csrf(client)}, follow_redirects=False)
        assert r.status_code in (200, 303), r.text
        assert f"floor-{tag}" in [k["name"] for k in client.get("/admin/api/v1/keys").json()]


def test_a_post_with_no_body_still_reports_missing_fields():
    """Replay fidelity, the half that would otherwise be a silent behaviour change: a request with no body
    has to come back as the server's own end-of-body message and not as a disconnect, or 'you posted an
    empty form' becomes a transport error."""
    with TestClient(app) as client:
        _login(client)
        r = client.post("/keys", content=b"",
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 422, r.text


def test_the_floor_quotes_the_ceiling_the_per_route_guards_use():
    """One surface, one number: the refusal names the limit in this module, so the floor and the two admin
    form guards cannot report different bounds to two callers of the same surface."""
    assert human_body_limit(MAX_ADMIN_BODY_BYTES) in ADMIN_BODY_FLOOR_MESSAGE


def test_a_client_that_drops_mid_body_still_looks_dropped_to_the_route():
    """The guard reads the body before the route does, so it owns what a client that goes away mid-upload
    means. Two wrong answers are available: a 413, which would blame the caller for a connection it did not
    oversize; and swallowing the disconnect, which would hand the route a partial body that parses as a
    complete form. The guard forwards the client's own message sequence, so the route sees a chunk that is
    marked unfinished and then the disconnect — which is what `Request` turns into `ClientDisconnect`, the
    same outcome it had before this guard sat in front of it. Nothing is answered here either way."""
    seen: list[tuple] = []

    async def inner(scope, receive, send):
        """The route's side of it: read the body the way FastAPI reads a declared `Form(...)` parameter."""
        async def probe():
            message = await receive()
            if message["type"] == "http.disconnect":
                seen.append(("disconnect",))
            else:
                seen.append(("chunk", len(message.get("body", b"")), message.get("more_body", False)))
            return message

        try:
            await Request(scope, probe).body()
        except ClientDisconnect:
            seen.append(("client-disconnect",))

    async def send(message):
        seen.append(("sent", message["type"]))

    messages = iter([
        {"type": "http.request", "body": b"x" * (64 * 1024), "more_body": True},
        {"type": "http.disconnect"},
    ])

    async def receive():
        return next(messages)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "path": "/keys", "raw_path": b"/keys", "root_path": "", "scheme": "http",
             "query_string": b"", "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
             "client": ("127.0.0.1", 51234), "server": ("testserver", 80)}

    asyncio.run(AdminBodyFloor(inner)(scope, receive, send))

    assert seen == [("chunk", 64 * 1024, True), ("disconnect",), ("client-disconnect",)], seen


def test_a_replayed_body_does_not_end_with_a_fabricated_disconnect():
    """The replay has to hand back the caller's own channel once the body is done, not invent a hang-up.

    A route that reads the body and then streams its answer asks the receive channel exactly one thing:
    whether the caller is still there. The fabricated disconnect that used to end the replay answered that
    before the caller had gone anywhere, so the first byte of an SSE response was followed by nothing —
    headers and no answer, which is how `/mcp` failed when it was mounted (#1160). The truncated case above
    keeps its disconnect, because there the caller really did go; this one is the caller that stayed.
    (`/mcp` answers with one JSON object now, so this route is a stand-in for any streaming one rather than
    the endpoint's own shape.)
    """
    seen: list[tuple] = []
    sent: list[tuple] = []
    hung_up = asyncio.Event()
    asked = asyncio.Event()
    body = b"mcp-request-body"
    state = {"got": False}

    async def inner(scope, receive, send):
        """The route's side of it: read the whole body, then stream, then wait to hear about the caller."""
        seen.append(("body", len(await Request(scope, receive).body())))
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b"event: message\n", "more_body": True})
        seen.append(("chunk-sent",))
        asked.set()
        seen.append(("channel", (await receive())["type"]))
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        seen.append(("final-sent",))

    async def receive():
        if not state["got"]:
            state["got"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await hung_up.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append((message["type"], message.get("more_body", False)))

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "path": "/mcp", "raw_path": b"/mcp", "root_path": "", "scheme": "http",
             "query_string": b"", "headers": [(b"content-type", b"application/json"),
                                              (b"content-length", str(len(body)).encode())],
             "client": ("127.0.0.1", 51234), "server": ("testserver", 80)}

    async def drive() -> None:
        task = asyncio.create_task(AdminBodyFloor(inner)(scope, receive, send))
        await asyncio.wait_for(asked.wait(), 2.0)
        await asyncio.sleep(0.05)
        assert not task.done(), "the floor answered the caller's absence before the caller left"
        hung_up.set()
        await asyncio.wait_for(task, 2.0)

    asyncio.run(drive())

    assert seen == [("body", len(body)), ("chunk-sent",), ("channel", "http.disconnect"),
                    ("final-sent",)], seen
    assert sent == [("http.response.start", False), ("http.response.body", True),
                    ("http.response.body", False)], sent
