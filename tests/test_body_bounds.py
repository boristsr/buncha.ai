"""#258: the admin surfaces have a request-body bound of their own.

§7's `max_request_body_bytes` is enforced in `proxy/router.py:_read_body`, which every `/v1` door goes
through; these three routes read their bodies through FastAPI/Starlette instead and had no bound at all.
What is being pinned here is the *boundary*, not one number: an import document is refused before it
reaches `yaml.safe_load`, and the two big forms are refused before Starlette buffers the form (Starlette
puts no limit on a form, including its file fields). The senders are admin accounts, so the point is
memory hygiene plus the rule that a bound belongs to the surface rather than to one function.

The `Content-Length` check is the ordinary path — a browser always announces — but the unannounced one
is asserted too, because that is the case a hand-written client can produce.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from buncha_ai.admin.body_guard import (
    MAX_ADMIN_BODY_BYTES,
    MAX_PUBLIC_FORM_BYTES,
    MAX_PUBLIC_FORM_FIELD_BYTES,
    MAX_PUBLIC_FORM_FIELDS,
    human_body_limit,
)
from buncha_ai.main import app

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
