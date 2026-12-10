"""#659: the config surface's `?format=` is a checked parameter, not a string compared to `"yaml"`.

Measured on a throwaway router before any of this was fixed. The parameter was free text on all four
config routes, and `format == "yaml"` was the only test, so:

* **asking for YAML in another spelling silently returned JSON.** `?format=YAML`, `Yaml`, `yml`, and
  both padded forms answered 200 with `application/json`. Nothing in the response said the request had
  not been honoured — this is #463's rule ("a value outside the accepted table gets a 422 naming it")
  applied to the one config query parameter that never got a check.
* **on import it blamed the caller's document.** A valid YAML body under `?format=YAML` was parsed as
  *JSON* — because of the spelling — and refused with `Invalid YAML config: Expecting value: line 1
  column 1`. The sentence named YAML as the thing that broke; the router had never parsed YAML. The fix
  the message suggests (edit the document) cannot work.
* **and the caller's own string was echoed into the error, unbounded.** A 500-character value came back
  whole in `detail`, because the error was `f"Invalid {format} config: {exc}"`. Not an injection — the
  admin UI never renders a fetched `detail` as HTML — but unbounded reflection of unvalidated input.

The fix is #463's shape, not a new rule: one parse function raising `ValueError`, each surface turning
that into a 422 that names the value. Case and surrounding space are tolerated (noise the caller cannot
see, intent unambiguous) and `yml` joins them as the extension those files already have; `xml` is
refused. The import door validates the parameter **before** it reads the body, which is what makes the
second face structurally impossible rather than merely unlikely.
"""
from __future__ import annotations

import os
import uuid

import yaml as pyyaml
from fastapi.testclient import TestClient

from buncha_ai.admin.config_io import CONFIG_FORMATS, parse_config_format
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

ADMIN_GET = "/admin/api/v1/config"
ADMIN_POST = "/admin/api/v1/config?format=json"
SCOPED_GET = "/admin/api/v1/config/account"
SCOPED_IMPORT = "/admin/api/v1/config/account"

# The spellings that were measured answering 200-and-JSON, all of which mean YAML.
YAML_SPELLINGS = ["yaml", "YAML", "Yaml", "yaml ", " yaml", "yml", "YML"]
# Values outside the table: a real format the route does not write, and three that name nothing.
BAD_FORMATS = ["xml", "proto", "json5", "<b>evil</b> with spaces"]


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": csrf},
                       follow_redirects=False).status_code == 303


def _yaml_body(name: str) -> str:
    return pyyaml.safe_dump({"version": 2, "servers": [
        {"name": name, "connect_mode": "tunnel", "max_concurrent": 2}]})


# --------------------------------------------------------------------------- the check itself
def test_every_spelling_that_means_yaml_is_read_as_yaml():
    """The tolerant half of the fix, and the reason it is safe to ship: every one of these was a
    working 200 that returned the wrong document. None of them gets worse; all of them get right."""
    for spelling in YAML_SPELLINGS:
        assert parse_config_format(spelling) == "yaml", spelling
    # The two documented names, and the empty value (the parameter being unspecified, as today).
    assert parse_config_format("json") == "json"
    assert parse_config_format("") == "json"
    assert parse_config_format(None) == "json"


def test_a_format_that_names_nothing_is_refused_naming_the_value_and_the_set():
    """"bad format" is not a refusal an operator can act on. #463's sentence names the value it was
    given and the values it accepts, so the caller fixes the URL rather than guessing at the grammar."""
    for bad in BAD_FORMATS:
        try:
            parse_config_format(bad)
            raise AssertionError(f"{bad!r} was accepted")
        except ValueError as exc:
            message = str(exc)
            assert "expected json or yaml" in message, message
            assert bad in message or len(bad) > 40, message


def test_a_long_rejected_value_is_named_without_being_echoed_whole():
    """#659's third face. The value is quoted *up to a bound*: naming it is what makes the refusal
    useful, and before the check existed a 500-character value came back as 571 bytes of `detail`.
    An error body must not be sizeable by the request that produced it."""
    long = "A" * 500
    try:
        parse_config_format(long)
        raise AssertionError("a 500-character format was accepted")
    except ValueError as exc:
        message = str(exc)
    assert "A" * 41 not in message, "the whole value is still being echoed"
    assert "500 characters" in message, message
    assert len(message) < 250, len(message)


def test_the_accepted_set_is_what_the_prose_promises():
    """`docs/admin-api.md` says "`?format=json|yaml`". The table is the machine-readable statement of
    that sentence; if someone adds a third export, this is where the doc and the code are caught
    disagreeing."""
    assert CONFIG_FORMATS == ("json", "yaml")


# --------------------------------------------------------------------------- the export doors
def test_both_export_routes_honour_every_yaml_spelling():
    """Face 1, as measured, at the route rather than the function.

    `Content-Type` is the tell, because the status was 200 either way — a caller saving the response
    as `config.yaml` had no way to find out it held JSON. Both bodies are also parsed, because a
    `content-type` lie in the other direction (claiming YAML while writing JSON) would pass an
    assertion on the header alone."""
    with TestClient(app) as client:
        _login(client)
        for spelling in YAML_SPELLINGS:
            for path in (ADMIN_GET, SCOPED_GET):
                r = client.get(f"{path}?format={spelling}")
                assert r.status_code == 200, (path, spelling, r.status_code)
                assert "yaml" in r.headers["content-type"], (path, spelling)
                assert isinstance(pyyaml.safe_load(r.text), dict), (path, spelling)


def test_both_export_routes_refuse_an_unknown_format_rather_than_answering_json():
    """The #463 rule: not-in-the-table is a refusal, never a quiet change of subject. Returning JSON
    here would keep the old behaviour for exactly the callers who least expect it."""
    with TestClient(app) as client:
        _login(client)
        for bad in BAD_FORMATS:
            for path in (ADMIN_GET, SCOPED_GET):
                r = client.get(f"{path}?format={bad}")
                assert r.status_code == 422, (path, bad, r.status_code, r.text)
                assert "json or yaml" in r.json()["detail"], (bad, r.text)


def test_the_json_default_still_answers_json_on_both_export_routes():
    """The refusal must not have eaten the common case. Every existing caller — 39 of the 44 test call
    sites in this repo — sends `format=json`, and the admin UI sends no `format=` at all."""
    with TestClient(app) as client:
        _login(client)
        for path in (ADMIN_GET, SCOPED_GET):
            r = client.get(path)
            assert r.status_code == 200, r.text
            assert "json" in r.headers["content-type"], r.headers["content-type"]
        r = client.get(f"{ADMIN_GET}?format=json")
        assert r.status_code == 200 and "json" in r.headers["content-type"]


# --------------------------------------------------------------------------- the import doors
def test_a_valid_yaml_document_imports_under_every_yaml_spelling():
    """Face 2, the face that made this a ticket rather than a tidy-up.

    Before the fix the same request answered 422 `Invalid YAML config: Expecting value: line 1 column
    1` — the router had chosen `json.loads` because of the spelling, JSON-failed on a YAML file, and
    interpolated the caller's own word into the blame. Asserting `servers_created` (not just a 200)
    is the point: the document has to have actually been applied.
    """
    for spelling in ["YAML", "yml", " yaml"]:
        name = f"fmt{uuid.uuid4().hex[:8]}"
        with TestClient(app) as client:
            _login(client)
            r = client.post(f"{ADMIN_GET}?format={spelling}", content=_yaml_body(name),
                            headers={"Content-Type": "text/plain"})
            assert r.status_code == 200, (spelling, r.text)
            assert r.json()["servers_created"] == 1, (spelling, r.json())


def test_an_unknown_format_is_refused_before_the_body_is_blamed():
    """The structural half of the fix: the parameter is checked before the body is read, so the parse
    error that blamed the document can no longer be produced.

    Asserted by absence as well as presence — no `Expecting value`, no `column 1` — because a refusal
    that names the parameter *and* still carries parse text would mean the order was never fixed, only
    papered over.
    """
    name = f"fmtbad{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _login(client)
        for path in (ADMIN_GET, SCOPED_IMPORT):
            r = client.post(f"{path}?format=xml", content=_yaml_body(name),
                            headers={"Content-Type": "text/plain"})
            assert r.status_code == 422, (path, r.text)
            detail = r.json()["detail"]
            assert "format" in detail, detail
            assert "Expecting value" not in detail and "column" not in detail, detail


def test_a_document_that_really_is_broken_is_still_blamed_on_the_document():
    """The other side of the same ordering: refusing bad *parameters* must not swallow bad *documents*.
    A JSON parse failure under `format=json` is a true statement and stays a 422 about the body."""
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, content="not json at all {{{",
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 422, r.text
        assert r.json()["detail"].startswith("Invalid json config:"), r.text


def test_a_yaml_document_exported_by_this_router_re_imports_under_format_yaml():
    """The round trip the parameter exists for, in the spelling the tolerant half newly accepts:
    `GET ?format=YAML` then `POST ?format=YAML`. If the export ever grows a key the import cannot
    parse, this is where it surfaces — and it is the artifact operators actually handle."""
    with TestClient(app) as client:
        _login(client)
        exported = client.get(f"{ADMIN_GET}?format=YAML")
        assert exported.status_code == 200, exported.text
        assert "yaml" in exported.headers["content-type"]
        r = client.post(f"{ADMIN_GET}?format=YAML", content=exported.content,
                        headers={"Content-Type": "text/plain"})
        assert r.status_code == 200, r.text


def test_a_long_format_value_does_not_come_back_whole():
    """Face 3 at the route, not just in the function: 500 characters in, bounded sentence out."""
    with TestClient(app) as client:
        _login(client)
        r = client.get(f"{ADMIN_GET}?format={'A' * 500}")
        assert r.status_code == 422, r.status_code
        detail = r.json()["detail"]
        assert "A" * 41 not in detail, len(detail)
        assert len(detail) < 250, len(detail)


# --------------------------------------------------------------------------- the contract
def test_the_openapi_schema_advertises_the_accepted_formats():
    """AGENTS.md tells an agent to read `/openapi.json` first. The parameter used to be
    `{"type": "string", "default": "json"}` — no constraint — so a client had to meet Face 1 to learn
    the grammar. The check stays hand-written (FastAPI's own pattern rejection answers with a
    validation-error array, and #463 wants a sentence naming the value); the schema advertises."""
    with TestClient(app) as client:
        spec = client.get("/openapi.json").json()
    for path in ["/admin/api/v1/config", "/admin/api/v1/config/account"]:
        for method in ("get", "post"):
            params = [p for p in spec["paths"][path][method].get("parameters", [])
                      if p["name"] == "format"]
            assert params, (path, method)
            schema = params[0]["schema"]
            assert schema.get("enum") == ["json", "yaml", "yml"], (path, method, schema)
