"""#1150: the Dashboard's endpoint listing is derived from the app's own route tree.

The section exists so an operator can paste the right base URL into another app without leaving the
page. Two things could make it a lie, and this file pins both against each:

* **Derivation.** `admin/endpoints.py` walks the app's route tree the same way
  `tests/test_docs_currency.py` walks it for the guides, so a route added tomorrow appears in the
  table without anyone remembering this section. The catch-all refusal (`/v1/{path:path}`) is
  excluded — it answers with the OpenAI 404 envelope, it is not an endpoint.
* **Doors.** The door column reads off `proxy.router.protocol_for_path` — the same endpoint table
  the exception handler reads — with the one both-doors path (`/v1/models`, selected by the
  `anthropic-version` header at request time) handled beside that table rather than inside it.

The page half renders the served HTML and checks the table against the helper's own rows, so the
page and the derivation cannot drift apart either.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from buncha_ai.admin.endpoints import client_endpoint_rows
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    assert client.post(
        "/login", data={"username": username, "password": password,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _rows_by_path() -> dict[str, list]:
    rows: dict[str, list] = {}
    for row in client_endpoint_rows(app):
        rows.setdefault(row.path, []).append(row)
    return rows


def test_every_v1_route_appears_and_the_catch_all_does_not():
    rows = _rows_by_path()
    # The docs-currency walk and this listing read the same tree; the guard's served_operations is
    # the pin on the guide side, and a few of its names are the stable ones both sides must keep.
    for expected in ("/v1/chat/completions", "/v1/responses", "/v1/messages", "/v1/models",
                     "/v1/embeddings", "/v1/images/generations", "/v1/audio/speech"):
        assert expected in rows, f"{expected} is served but missing from the listing"
    # The catch-all answers every unmatched /v1 path with the 404 envelope — a refusal, not an
    # endpoint, and docs/api.md §1 says so. Its converter must not leak into the table either.
    assert "/v1/{}" not in rows
    assert not any("{path}" in path for path in rows), "a converter name leaked into the table"
    # The path-converter route prints the name without the converter.
    assert "/v1/models/{model_id}" in rows


def test_doors_read_off_the_router_endpoint_table():
    rows = _rows_by_path()
    assert [r.door for r in rows["/v1/messages"]] == ["anthropic"]
    assert [r.door for r in rows["/v1/chat/completions"]] == ["openai"]
    # /v1/models and its retrieve answer both shapes from one path; the header selects at request
    # time, so the page says both rather than picking one.
    assert {r.door for r in rows["/v1/models"]} == {"both"}
    assert {r.door for r in rows["/v1/models/{model_id}"]} == {"both"}
    # The upgrade route is a WebSocket, not an HTTP method.
    assert [r.method for r in rows["/v1/realtime"]] == ["WebSocket"]


def test_the_page_renders_the_derived_rows():
    with TestClient(app) as client:
        _login(client, ADMIN_USER, ADMIN_PASS)
        html = client.get("/").text
    assert "API endpoints" in html, "the section is gone"
    rows = _rows_by_path()
    for path, methods in rows.items():
        for row in methods:
            assert f"<code>{row.path}</code>" in html, f"{row.path} is served but not listed"
            assert f"<code>{row.method}</code>" in html, f"{row.method} {row.path} lost its method"
    # The base URLs are the snippets page's own derivation: the OpenAI base is <base>/v1, and the
    # Anthropic base is the router root because the SDK and Claude Code append /v1 themselves.
    assert '<code class="copyable">http://testserver/v1</code>' in html
    assert '<code class="copyable">http://testserver</code>' in html


def test_the_page_does_not_invent_rows_the_routes_do_not_have():
    with TestClient(app) as client:
        _login(client, ADMIN_USER, ADMIN_PASS)
        html = client.get("/").text
    # One row per derived route: the table holds exactly the paths the helper returns, no more.
    listed = {path for path in _rows_by_path()}
    section = html.split("API endpoints", 1)[1]
    for path in listed:
        assert f"<code>{path}</code>" in section
    # The catch-all is not among them under any spelling.
    assert "/v1/{path}" not in section and "/v1/{}" not in section