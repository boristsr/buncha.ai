"""#281: every response the router sends tells the browser something, and the policy says what may run.

Measured before this change, across 15 read-only GETs on a running router — pages, JSON, a static asset,
the docs pages, two unauthenticated refusals — **not one** browser-facing hardening header appeared on any
of the 15, and `/`'s complete header set was `date`, `server`, `content-length`, `content-type`,
`set-cookie`. #105 found no XSS sink, so this is defence-in-depth for a template change that has not
happened yet — but the page that needs it is a cookie-authenticated admin page, and #276 shows a stolen
`lr_session` already survives a password change, so a control at the browser layer is doing work the app
is not doing.

Pinned here:

* the header set itself, on every surface a request can reach — pages, the admin REST API, `/v1`
  refusals, the JSON and HTML docs pages, a static asset, the health endpoints, a 404 and a redirect;
* `cache-control: no-store` everywhere the router answers something about the deployment, and *not* on
  `/static`, where the cacheable assets describe nothing. #482 splits `/static` itself — the vendored font
  bytes carry a year-long `max-age`, the CSS and JS carry no caching instruction at all — which
  `tests/test_ui_typeface.py` asserts on both sides;
* the policy itself, and the one exemption in it: `script-src 'self'` with no `'unsafe-inline'` on every
  page the router authors, and jsdelivr plus `'unsafe-inline'` only on the two docs pages it does not
  author — which is only safe because `tests/test_no_inline_script.py` proves nothing else is inline;
* the exemption being narrow — `/docs` and `/redoc` by exact path, ReDoc granted the CDN only because
  `main.py` registers it without Google Fonts, and a path that merely looks similar staying strict;
* the middleware never overwrites a header a handler already set — the `/v1` relay is an allow-list
  (#267) today, so this is protection against a future relay decision rather than a current conflict;
* the version banner is off at the server, and the access log is not silently turned off with it (#269);
* `secprobe` (#195) checks the same list, and a body leak still outranks a header verdict — the header
  pass is the deployment half, and it must never hide the file half. On the policy it asks presence
  only, because a front end that adds its own stricter policy has hardened the response.

The list itself lives in `buncha_ai.security_headers` and is imported by the load-test tool, the same
one-list rule `tests/test_env_probe_hardening.py` uses for the path battery (#195): a header added for a
live run is asserted against the app too.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import re
import sys
from collections.abc import Callable
from typing import Any

from fastapi.testclient import TestClient

from buncha_ai import main as main_module
from buncha_ai.security_headers import (
    BASE_HEADERS,
    CSP_HEADER,
    CSP_REDOC,
    CSP_STRICT,
    CSP_SWAGGER,
    DOCS_CDN,
    SecurityHeaders,
    csp_for,
    is_docs_page,
    required_headers,
)

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# The header list has ONE owner, the app module, and the load-test tool imports it the same way the path
# battery is shared in `tests/test_env_probe_hardening.py` (#195): a header asserted on a live run is
# asserted against the app too.
from scripts.loadtest.secprobe import classify, headers_missing  # noqa: E402

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# One row per shape of response, so a surface that forgot the headers is named rather than averaged.
# `store` is whether `cache-control: no-store` is required here.
SURFACES: tuple[tuple[str, str, str, bool], ...] = (
    ("GET", "/", "the dashboard, or the landing page signed out", True),
    ("GET", "/login", "the sign-in form", True),
    ("GET", "/signup", "the sign-up form", True),
    ("GET", "/servers", "an admin page as a stranger sees it (a redirect is still a response)", True),
    ("GET", "/healthz", "the readiness gate secprobe uses to identify the router", True),
    ("GET", "/readyz", "the drain signal", True),
    ("GET", "/openapi.json", "the published schema", True),
    ("GET", "/docs", "Swagger UI", True),
    ("GET", "/redoc", "ReDoc", True),
    ("GET", "/static/ui.js", "a cacheable asset the admin UI needs", False),
    ("GET", "/static/style.css", "the other cacheable asset", False),
    ("GET", "/static/fonts/AlloVariable.woff2", "the vendored faces: the largest thing this app serves (#479)",
     False),
    ("GET", "/v1/models", "the proxy, refused without a key", True),
    ("GET", "/admin/api/v1/me", "the admin door, refused without a token", True),
    ("GET", "/.well-known/security.txt", "a path the router serves nothing on", True),
    ("GET", "/no-such-page", "an ordinary 404", True),
    ("POST", "/v1/chat/completions", "the error envelope, not only the HTML pages", True),
)


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                "csrf_token": csrf}, follow_redirects=False)


def _ask(client: TestClient, method: str, path: str) -> Any:
    return client.request(method, path, follow_redirects=False)


def test_every_surface_carries_the_header_set():
    """One assertion per response shape, because "the pages have headers" said nothing about `/v1`."""
    with TestClient(main_module.app) as c:
        for method, path, why, store in SURFACES:
            resp = _ask(c, method, path)
            absent = headers_missing(path, resp.headers)
            assert not absent, f"{method} {path} ({why}) is missing: {absent}"
            for name, want in BASE_HEADERS:
                assert resp.headers[name] == want, f"{path} sent {name} as {resp.headers[name]!r}"
            if store:
                assert resp.headers["cache-control"] == "no-store", path
            assert resp.headers[CSP_HEADER] == csp_for(path), (
                f"{path} ({why}) sent another policy")
            assert "server" not in resp.headers, f"{path} still advertises the server software"


# --------------------------------------------------------------------------- the policy (#281 commit 3)
def _sources(policy: str, directive: str) -> list[str]:
    """The sources of one directive, as the browser parses them."""
    for part in policy.split(";"):
        name, _, rest = part.strip().partition(" ")
        if name == directive:
            return rest.split()
    return []


def test_script_is_this_routers_own_and_nothing_else():
    """The line the ticket exists for: no inline script, no second origin, on any page we author.

    With commit 2's move done, `'self'` is enough for every page — so anything weaker here means a page
    has gone back to inline script and the policy is being loosened to accommodate it rather than the
    page being fixed. That is the failure this pins: a `script-src` with `'unsafe-inline'` makes the whole
    header decorative, because an injected `<script>` is exactly what it allows.
    """
    with TestClient(main_module.app) as c:
        for path in ("/", "/login", "/signup", "/servers", "/settings", "/users", "/models", "/keys",
                     "/tokens", "/requests", "/analytics", "/virtual", "/profile", "/peers",
                     "/openapi.json",
                     "/no-such-page", "/static/ui.js"):
            policy = c.get(path).headers[CSP_HEADER]
            assert _sources(policy, "script-src") == ["'self'"], f"{path}: {policy}"
            assert "default-src" in policy and _sources(policy, "default-src") == ["'self'"], path
    # The docs pages are the only exemption, and they are exempt because the router does not author them.
    assert _sources(CSP_SWAGGER, "script-src") == ["'self'", DOCS_CDN, "'unsafe-inline'"]
    assert _sources(CSP_REDOC, "script-src") == ["'self'", DOCS_CDN]


def test_the_docs_pages_are_exempted_rather_than_vendored():
    """Swagger UI and ReDoc load their bundles from one CDN; the router's own pages get none of that.

    This is the whole exemption, written out so the narrowing is visible: ReDoc's policy has no
    `'unsafe-inline'` in `script-src`, because `main.py` registers it with `with_google_fonts=False` and
    its page therefore needs no second host and no inline script. Swagger's does, because FastAPI writes
    the `SwaggerUIBundle({…})` initialiser inline.
    """
    with TestClient(main_module.app) as c:
        swagger = c.get("/docs")
        redoc = c.get("/redoc")
    assert swagger.status_code == 200 and redoc.status_code == 200
    assert _sources(swagger.headers[CSP_HEADER], "script-src") == ["'self'", DOCS_CDN, "'unsafe-inline'"]
    assert _sources(redoc.headers[CSP_HEADER], "script-src") == ["'self'", DOCS_CDN], (
        "ReDoc's exemption has widened: it needs the CDN only")
    assert "'unsafe-inline'" not in _sources(redoc.headers[CSP_HEADER], "script-src")
    # `with_google_fonts=False` is what makes that narrowing possible, so it is asserted at the page too,
    # not only in the policy: a second host in the markup would not be covered by the header above.
    assert "fonts.googleapis.com" not in redoc.text, "ReDoc is loading Google Fonts again"
    assert DOCS_CDN in redoc.text and DOCS_CDN in swagger.text, "the bundles no longer come from jsdelivr"
    # The exemption is about script and style sources only: the hardening headers the router is
    # responsible for still apply to the pages it hands out.
    for page in (swagger, redoc):
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["cache-control"] == "no-store"
        assert _sources(page.headers[CSP_HEADER], "frame-ancestors") == ["'none'"]
        assert _sources(page.headers[CSP_HEADER], "base-uri") == ["'none'"]


def test_the_exemption_cannot_reach_a_page_the_router_authors():
    """The exemption is three exact paths — anything merely named nearby stays strict.

    This is not a pedantic test. The admin surface has a `/{path:path}` catch-all, so `/docsx` is a path
    the router *answers*, and matching the exemption by prefix handed it Swagger's `'unsafe-inline'`
    while this file was being written. The exemption is a set of paths now, and the census below asks
    which routes the app actually has are exempted, so a route added later cannot inherit it by name.
    """
    exempted = {path for path in (getattr(route, "path", "") for route in main_module.app.routes)
                if is_docs_page(path)}
    assert exempted == {"/docs", "/docs/oauth2-redirect", "/redoc"}, (
        f"the exemption covers {sorted(exempted)}, which is not only the docs pages")

    with TestClient(main_module.app) as c:
        assert c.get("/docsx").headers[CSP_HEADER] == CSP_STRICT
        assert c.get("/docs/oauth2-redirectx").headers[CSP_HEADER] == CSP_STRICT
        assert c.get("/redocx").headers[CSP_HEADER] == CSP_STRICT
        assert c.get("/docs").headers[CSP_HEADER] == CSP_SWAGGER
        assert c.get("/docs/oauth2-redirect").headers[CSP_HEADER] == CSP_SWAGGER
        # Every other surface, including the ones that answer with HTML, gets the strict policy.
        assert c.get("/").headers[CSP_HEADER] == CSP_STRICT
        assert c.get("/admin/api/v1/me").headers[CSP_HEADER] == CSP_STRICT


def test_the_strict_policy_names_what_the_admin_ui_actually_needs():
    """Style stays inline-capable because four templates say so, and nothing else is granted.

    The mirror of the `script-src` assertion: `style-src 'unsafe-inline'` is a deliberate exception, and
    the rest of the directives are the ones that make a cookie-authenticated admin page hard to abuse —
    no framing, no `<base href>` hijack of the relative asset paths, no plugin object, and no form that
    can be pointed at somebody else's endpoint.
    """
    assert _sources(CSP_STRICT, "style-src") == ["'self'", "'unsafe-inline'"]
    assert _sources(CSP_STRICT, "frame-ancestors") == ["'none'"]
    assert _sources(CSP_STRICT, "base-uri") == ["'none'"]
    assert _sources(CSP_STRICT, "object-src") == ["'none'"]
    assert _sources(CSP_STRICT, "form-action") == ["'self'"]
    assert _sources(CSP_STRICT, "connect-src") == ["'self'"]
    assert _sources(CSP_STRICT, "img-src") == ["'self'"]
    # `style-src` is the only directive carrying `'unsafe-inline'`, and these attributes are the reason
    # it exists. Asserting the count rather than assuming it means the grant has to be tightened if the
    # attributes ever go away — an exception kept past the thing that needed it is the drift this header
    # is supposed to prevent.
    inline_styles = sum(template.read_text(encoding="utf-8").count('style="')
                        for template in (REPO / "packages/router/src/buncha_ai/templates").glob("*.html"))
    assert inline_styles >= 1, "no inline style left: drop 'unsafe-inline' from style-src"
    # The admin UI's fetches are same-origin relative paths, which is why `connect-src` needs no second
    # host: a fetch to another origin in any of these files would be refused by the policy above.
    for name in ("dashboard.js", "share-picker.js"):
        body = (REPO / "packages/router/src/buncha_ai/static" / name).read_text(encoding="utf-8")
        assert "fetch(" in body
        assert not re.search(r'fetch\(["\'`]https?://', body), f"{name} dials out to another origin"


def test_the_static_assets_are_cacheable_and_carry_the_policy():
    """`no-store` on `/static` would make every admin page re-fetch its CSS and JS on each load.

    Those files carry nothing about a deployment, so the caching exception is deliberate rather than an
    oversight — and the headers about *who the browser is* still have to be there. The policy is one of
    them now: a cached script is still a script the browser executes, and `script-src 'self'` is what
    stops a response body pretending to be `/static/ui.js` from running. Nothing about the policy is
    about caching, so `/static` keeps its exception and keeps the policy.
    """
    with TestClient(main_module.app) as c:
        for path in ("/static/ui.js", "/static/style.css"):
            resp = _ask(c, "GET", path)
            assert resp.status_code == 200
            assert "cache-control" not in resp.headers, f"{path} is not cacheable"
            assert required_headers(path) == (*BASE_HEADERS, (CSP_HEADER, CSP_STRICT)), (
                f"{path} requires more than it should")
            assert resp.headers[CSP_HEADER] == CSP_STRICT


def test_an_authenticated_page_says_no_store():
    """The dashboard carries the request log: model names, timings, which account made which call.

    Checked signed in, because that is the response a shared browser or a caching proxy can keep — the
    signed-out dashboard is a landing page with nothing in it.
    """
    with TestClient(main_module.app) as c:
        _login(c)
        page = c.get("/")
        assert '<main class="wide">' in page.text, "this did not render the dashboard"
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["x-content-type-options"] == "nosniff"


def test_a_header_the_app_already_set_is_left_alone():
    """The middleware adds; it never replaces.

    Today nothing can collide: `/v1` relays only `content-type` and `retry-after` from an engine (#267),
    so no relayed response arrives with one of these names already set. The rule is what stops a future
    relay decision from silently overriding a control this module is responsible for — a header the app
    set deliberately has to win, and the middleware must not become the place a bug hides.
    """
    async def app(scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"cache-control", b"public, max-age=60"),
                                (b"x-frame-options", b"SAMEORIGIN")]})
        await send({"type": "http.response.body", "body": b"ok"})

    sent: list[dict[str, Any]] = []

    async def capture(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request"}

    asyncio.run(SecurityHeaders(app)({"type": "http", "path": "/x", "method": "GET"},
                                     receive, capture))
    headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
    assert headers["cache-control"] == "public, max-age=60"
    assert headers["x-frame-options"] == "SAMEORIGIN"
    assert headers["x-content-type-options"] == "nosniff", "the missing header was not added"
    # A second `cache-control` would be a header the browser has to choose between, so the check above
    # is not enough on its own: nothing may be appended beside the value the handler already sent.
    assert sum(1 for k, _ in sent[0]["headers"] if k.lower() == b"cache-control") == 1


def test_a_websocket_response_is_not_decorated():
    """The realtime path (#100) has no `http.response.start` to decorate, and must not be wrapped.

    Re-framing a websocket scope with an HTTP-shaped message is how a header middleware breaks a
    long-lived connection; the skip is the whole reason this is pure ASGI rather than
    `BaseHTTPMiddleware` (`monitor/slow_log.py`, #221).
    """
    reached: list[str] = []

    async def app(scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        reached.append(scope["type"])

    asyncio.run(SecurityHeaders(app)({"type": "websocket", "path": "/v1/realtime"},
                                     lambda: None, lambda m: None))
    assert reached == ["websocket"]


def test_the_server_banner_is_off_and_the_access_log_is_still_on(monkeypatch) -> None:
    """`server_header=False` is where `server: uvicorn` actually comes from — not the ASGI app.

    TestClient cannot observe that header (no uvicorn is in the loop), so this asserts the argument the
    way #268 asserts its frame cap: call `serve()` with `uvicorn.run` captured. The access log is
    asserted alongside it because it is the same call — that log is the operational log and the
    mechanism #269 is about, so turning the banner off must not turn logging off as a side effect of an
    adjacent argument.
    """
    captured: dict[str, Any] = {}

    def fake_run(target: str, **kwargs: Any) -> None:
        captured["target"] = target
        captured.update(kwargs)

    monkeypatch.setattr(main_module.uvicorn, "run", fake_run)
    main_module.serve()

    assert captured["server_header"] is False
    assert "access_log" not in captured, "access_log was set, which is how #269's log gets lost"


# --------------------------------------------------------------------------- the deployment half
def test_secprobe_checks_the_same_list_the_middleware_uses():
    """One list, imported by both passes (#195's rule), so a header added for a live run is asserted here."""
    assert headers_missing("/static/ui.js", dict(required_headers("/static/ui.js"))) == []
    assert headers_missing("/no-such-page", {}) == [
        "content-security-policy", "x-content-type-options", "referrer-policy", "x-frame-options",
        "cache-control"]
    # A proxy that rewrote a value weakened the control while leaving the header present, so a mismatch
    # is reported rather than read as a pass.
    assert headers_missing("/x", {"content-security-policy": CSP_STRICT,
                                  "x-content-type-options": "nosniff",
                                  "referrer-policy": "no-referrer",
                                  "x-frame-options": "SAMEORIGIN",
                                  "cache-control": "no-store"}) == [
        "referrer-policy=no-referrer", "x-frame-options=SAMEORIGIN"]


def test_secprobe_asks_the_policy_for_presence_only():
    """A front end that adds its own policy has hardened the response, and must not read as a finding.

    Browsers enforce two `Content-Security-Policy` headers as their *intersection*, so a nginx or Caddy
    in front that sets a stricter policy than the router's is doing this ticket's job, not failing it.
    Demanding the router's own directive string from a live deployment would report that hardening as a
    missing header — and an operator would then be told to remove a control that helps. The value is
    pinned against the app above instead, where there is no proxy in the middle.
    """
    foreign = {"content-security-policy": "default-src 'none'",
               "x-content-type-options": "nosniff", "referrer-policy": "same-origin",
               "x-frame-options": "DENY", "cache-control": "no-store"}
    assert headers_missing("/servers", foreign) == []
    assert headers_missing("/servers", {**foreign, "content-security-policy": "report-to ="}) == []
    assert headers_missing("/servers", {k: v for k, v in foreign.items()
                                        if k != "content-security-policy"}) == [
        "content-security-policy"]
    # The same rule at the verdict level: an otherwise-correct refusal carrying another policy is still
    # the pass it was before.
    row = classify("GET", "/.env", 404, "", foreign)
    assert row.verdict == "ok", row.detail


def test_secprobe_reports_a_clean_response_as_clean():
    """A proxy that answers a refusal without the router's headers is a finding (#281).

    The rows are driven through `classify` rather than a live run so the verdict logic is what is under
    test: a front end that 404s `/.env` itself answers correctly and says nothing about hardening.
    """
    ok = classify("GET", "/.env", 404, "", {"content-security-policy": CSP_STRICT,
                                            "x-content-type-options": "nosniff",
                                            "referrer-policy": "same-origin",
                                            "x-frame-options": "DENY", "cache-control": "no-store"})
    assert ok.verdict == "ok", ok.detail
    bare = classify("GET", "/.env", 404, "", {"content-type": "text/html"})
    assert bare.verdict == "header-missing"
    assert bare.finding, "a proxy with no hardening headers must decide the exit code"
    assert "cache-control" in bare.detail and "nosniff" not in bare.detail
    assert "content-security-policy" in bare.detail, "the policy is not part of the demand"


def test_a_leak_outranks_a_missing_header():
    """The header pass must never hide the file pass, which is what secprobe exists to catch (#195)."""
    row = classify("GET", "/.env", 200, "repositoryformatversion = 0", {})
    assert row.verdict == "config-leak", row.detail
    leaked = classify("GET", "/.git/config", 200, "aws_access_key_id = AKIA", {"location": "/"})
    assert leaked.verdict == "config-leak"
    disclosed = classify("GET", "/x", 500, 'File "app/main.py", line 9', {})
    assert disclosed.verdict == "server-error"
