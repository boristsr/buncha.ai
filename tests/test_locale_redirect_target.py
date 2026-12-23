"""#963: the language switch's `return_to` cannot send the browser off this origin.

`POST /locale` sends the viewer back to the page the control was pressed on, which makes the target
caller-supplied. `_locale_return_path()` guarded it with one test — starts with `/`, not `//` — and
that test has a hole browsers close for you: `/\evil.example.com` passes it, and a `Location` header
containing a backslash is normalised by Chrome, Firefox and Safari into a protocol-relative URL, so
the response is a redirect to another host while the router believes it wrote a path on this one.
The form needs a CSRF token, so this is not a drive-by for a signed-out visitor, but a token is easy
to obtain on any page of the panel, and a language switch that lands the viewer somewhere else is a
phishing shape the panel should not offer.

The rule is now the one the redirect helper needs rather than the shape a caller typed: no scheme, no
host, no backslash, no control character, and a leading slash — checked through `urlsplit` so the
answer does not depend on which of the several ways a URL can be malformed the caller picked.

The referer fallback is judged by the same rule. It was the second half of the hole: a referer of
`http://evil.example/<backslash>x` yields the path `/evil.example/`, which the old check accepted as a path.
With nothing usable, the answer is `/`, which is what a control with no target has always meant.
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from starlette.requests import Request

from buncha_ai.admin.web import _locale_return_path, _on_this_origin
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- the helper
def _path(candidate: str, *, referer: str = "") -> str:
    """What `_locale_return_path` answers, with a referer the caller can control."""
    scope = {"type": "http", "headers": [], "client": ("127.0.0.1", 1234), "query_string": b""}
    if referer:
        scope["headers"].append((b"referer", referer.encode()))
    return _locale_return_path(Request(scope), candidate)


def test_a_backslash_target_is_not_returned():
    """#963 itself: `/\\evil.example` starts with a slash and is not `//`, and browsers follow it."""
    for candidate in ("/\\evil.example.com", "/\\evil.example.com/", "/\\evil.example.com/x"):
        answer = _path(candidate)
        assert answer == "/", f"{candidate!r} was returned as {answer!r}"
        assert "\\" not in answer


def test_a_protocol_relative_target_is_not_returned():
    """The `//host` case the old guard already refused, pinned so the new one cannot lose it."""
    for candidate in ("//evil.example.com", "//evil.example.com/x", "///x"):
        assert _path(candidate) == "/"


def test_a_scheme_or_host_target_is_not_returned():
    for candidate in ("https://evil.example/x", "http://evil.example", "evil.example/x",
                      "//:80/x", "javascript:alert(1)", "/\\r\\nX-Injected: 1"):
        answer = _path(candidate)
        assert answer == "/", f"{candidate!r} was returned as {answer!r}"
        parts = urlsplit(answer)
        assert not parts.scheme and not parts.netloc and parts.path.startswith("/")


def test_control_characters_are_not_returned():
    """A tab or a newline inside the path is a header-splitting shape, not a path."""
    for candidate in ("/keys\t", "/\x00keys", "/keys\n", "/\x1bkeys", "/ke\x0cas"):
        assert _path(candidate) == "/"


def test_an_ordinary_path_and_its_query_still_work():
    for candidate in ("/keys", "/keys?board=models", "/profile#blacklist", "/servers/gpu1/",
                      "/analytics?window=168"):
        assert _path(candidate) == candidate


def test_the_referer_is_judged_by_the_same_rule():
    """The fallback was the other half of the hole: a referer's path is also caller-supplied."""
    assert _path("", referer="http://router.local/keys?window=24") == "/keys"
    assert _path("", referer="http://evil.example/\\x") == "/"
    assert _path("", referer="http://evil.example//x") == "/"
    assert _path("", referer="not a url") == "/"
    assert _path("", referer="") == "/"


def test_a_bad_target_falls_back_to_the_referer_rather_than_the_target():
    """The viewer still lands somewhere on this origin; the refusal is not a dead end."""
    assert _path("/\\evil.example", referer="http://router.local/keys") == "/keys"


# --------------------------------------------------------------------------- through the route
def _post_locale(client: TestClient, *, locale: str = "pir", return_to: str = "") -> object:
    client.get("/login")
    return client.post("/locale",
                       data={"locale": locale, "return_to": return_to,
                             "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False)


def test_the_route_never_answers_a_cross_origin_location():
    """What the response actually carries, with a real form post and a real CSRF token."""
    with TestClient(app) as client:
        for target in ("/\\evil.example.com", "//evil.example.com", "https://evil.example/x",
                       "/keys\t", "/\\"):
            r = _post_locale(client, return_to=target)
            assert r.status_code == 303, f"{target!r} was not answered with a redirect"
            location = r.headers["location"]
            assert location == "/", f"{target!r} redirected to {location!r}"
            assert "\\" not in location


def test_the_route_still_returns_the_page_the_control_was_pressed_on():
    with TestClient(app) as client:
        r = _post_locale(client, return_to="/keys?board=models")
        assert r.status_code == 303
        assert r.headers["location"] == "/keys?board=models"


def test_the_language_is_still_set_when_the_target_is_refused():
    """The refusal is about where to go back to, not about whether the switch happened."""
    with TestClient(app) as client:
        r = _post_locale(client, locale="pir", return_to="/\\evil.example")
        assert r.status_code == 303
        assert client.cookies.get("lr_locale") == "pir"


# --------------------------------------------------------------------------- the docs
def test_the_switch_is_documented_as_origin_local():
    docs = Path("docs").resolve()
    text = "\n".join(f.read_text(encoding="utf-8") for f in docs.glob("*.md"))
    assert "#963" in text


# --------------------------------------------------------------------------- #964's amendment (#963)
def test_a_target_urlsplit_cannot_parse_returns_home_rather_than_fifty() -> None:
    """`//[::1` is neither a path nor a host: `urlsplit` raises, and the page must answer.

    Before this, `POST /locale` with that value failed with `ValueError: Invalid IPv6 URL` inside
    `_on_this_origin`, so a language switch answered 500 on the panel. The answer is the one the guard
    already gives a value it cannot read: the viewer lands on `/`.
    """
    for target in ("//[::1", "http://[::1", "//[::1]:bad"):
        with TestClient(app) as client:
            r = _post_locale(client, return_to=target)
            assert r.status_code == 303, f"{target!r} answered {r.status_code}: {r.text[:120]}"
            assert r.headers["location"] == "/", f"{target!r} redirected to {r.headers['location']!r}"


def test_an_unparseable_referer_is_no_page_to_return_to() -> None:
    """The referer half of the same helper is the other place `urlsplit` was called unguarded."""
    assert _path("", referer="http://[::1/some/page") == "/"


def test_the_guard_itself_answers_a_value_it_cannot_parse_with_false() -> None:
    """The predicate is the mechanism: a value it cannot parse is not this origin."""
    for value in ("//[::1", "http://[::1", "//[::1]:bad"):
        assert _on_this_origin(value) is False, value
