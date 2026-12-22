"""#965: a second `X-Forwarded-For` header must not hide the one the trusted proxy wrote.

`client_ip()` read `request.headers.get("x-forwarded-for")`, which returns the **first** header of
that name. HTTP allows the same header to appear more than once — a proxy that appends rather than
comma-merging produces exactly that — and the order is the chain's order, so the client's own entry
is the first one. The right-to-left walk #443 built to make a forged leftmost entry unreachable was
therefore never reaching the entries that mattered: from a listed proxy, a caller that sent
`X-Forwarded-For: 8.8.8.8` and received a second header from the front proxy was still decided by
8.8.8.8. That address is what the client IP allow list, the sign-in and sign-up caps (#290, #452),
the unauthenticated limiter (#208) and the request log key on.

The fix is `getlist()`: every header of that name, in the order they arrived, joined into one chain
and then walked from the right — which is the same rule, applied to the whole header set instead of
its first element.

Two of the existing suites stubbed `Request.headers` as a plain `dict`, which cannot hold two entries
with the same name — that is why no test ever asked the question. They now use Starlette's own
`Headers`, so a stub cannot be simpler than the thing it stands for.
"""
from __future__ import annotations

import pathlib

from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from behind_proxy import behind_proxy
from buncha_ai.config import get_settings
from buncha_ai.main import app
from buncha_ai.net import client_ip, parse_allowlist
from test_trusted_proxies import _ensure_admin_and_key  # fixture reuse: same key, same admin

LOCAL = ["127.0.0.1/32"]
PROXY = ["127.0.0.1/32", "10.0.0.1/32"]


class _Peer:
    def __init__(self, host: str) -> None:
        self.host = host


class _Request:
    """A peer plus one `X-Forwarded-For` header per argument, in the order they arrived.

    Starlette's own `Headers`, built from the raw scope list, because that is the only shape that
    can hold the same header twice — and twice is the whole finding.
    """

    def __init__(self, peer: str | None, *forwarded: str) -> None:
        self.client = _Peer(peer) if peer is not None else None
        raw = [(b"x-forwarded-for", value.encode("latin-1")) for value in forwarded]
        self.headers = Headers(scope={"headers": raw})


# --------------------------------------------------------------------------- the unit rule
def test_a_second_header_does_not_hide_the_entry_the_proxy_wrote() -> None:
    """#965 itself: the first header is the client's invention, the last is the proxy's append."""
    got = client_ip(_Request("127.0.0.1", "8.8.8.8", "10.5.5.5"), trusted_proxies=LOCAL)
    assert got == "10.5.5.5", (
        f"read {got!r}: only the first X-Forwarded-For header was consulted, so the entry the "
        "caller typed decided the address the allow list and the caps key on"
    )


def test_entries_from_both_headers_are_one_chain() -> None:
    """A proxy may append to its own header *and* add another; both spellings are the same chain."""
    assert client_ip(
        _Request("127.0.0.1", "8.8.8.8", "10.0.0.1, 198.51.100.9"), trusted_proxies=PROXY
    ) == "198.51.100.9"
    # Three headers, the innermost proxy's append rightmost: the walk still stops there.
    assert client_ip(
        _Request("127.0.0.1", "1.1.1.1", "2.2.2.2", "198.51.100.9, 10.0.0.1"),
        trusted_proxies=PROXY,
    ) == "198.51.100.9"


def test_a_proxy_that_appends_a_listed_address_still_walks_past_it() -> None:
    """The rightmost entry being a listed proxy means there is a hop further left to find."""
    assert client_ip(
        _Request("127.0.0.1", "198.51.100.9", "10.0.0.1"), trusted_proxies=PROXY
    ) == "198.51.100.9"
    # Every entry a proxy: no caller to name but the peer, whichever header it sits in.
    assert client_ip(_Request("127.0.0.1", "127.0.0.1", "10.0.0.1"), trusted_proxies=PROXY) == (
        "127.0.0.1"
    )


def test_a_comma_merged_header_is_unchanged() -> None:
    """The shape #443 was written for still answers the same way — the fix is additive, not a move."""
    assert client_ip(_Request("127.0.0.1", "8.8.8.8, 10.0.0.1"), trusted_proxies=LOCAL) == "10.0.0.1"


def test_an_unlisted_peer_still_has_both_headers_ignored() -> None:
    """Duplicate headers must not make an untrusted peer trusted: the peer test comes first (#443)."""
    assert client_ip(_Request("203.0.113.7", "8.8.8.8", "10.5.5.5"), trusted_proxies=[]) == (
        "203.0.113.7"
    )
    assert client_ip(_Request("203.0.113.7", "8.8.8.8", "10.5.5.5"), trusted_proxies=PROXY) == (
        "203.0.113.7"
    )


def test_an_empty_or_absent_header_is_the_peer() -> None:
    assert client_ip(_Request("127.0.0.1"), trusted_proxies=PROXY) == "127.0.0.1"
    assert client_ip(_Request("127.0.0.1", ""), trusted_proxies=PROXY) == "127.0.0.1"
    assert client_ip(_Request("127.0.0.1", "", "198.51.100.9"), trusted_proxies=PROXY) == (
        "198.51.100.9"
    )


def test_a_non_address_entry_in_a_later_header_is_skipped() -> None:
    """Skipping is per entry, so a junk header does not stop the walk to the real one."""
    assert client_ip(
        _Request("127.0.0.1", "198.51.100.9", "unknown"), trusted_proxies=PROXY
    ) == "198.51.100.9"


# --------------------------------------------------------------------------- the door, end to end
def test_the_allow_list_decides_on_the_address_the_proxy_named_in_its_own_header() -> None:
    """Two real headers on one real request, through the proxy the operator listed."""
    key = _ensure_admin_and_key()
    settings = get_settings()
    original = (list(settings.ip_allowlist), list(settings.trusted_proxy_cidrs))
    try:
        settings.ip_allowlist = parse_allowlist("10.0.0.0/8")
        settings.trusted_proxy_cidrs = ["203.0.113.9/32"]
        body = {"model": "any-model", "messages": [{"role": "user", "content": "hi"}]}
        headers = [("Authorization", f"Bearer {key}"),
                   ("X-Forwarded-For", "8.8.8.8"),          # what the caller typed
                   ("X-Forwarded-For", "10.5.5.5")]         # what the proxy appended
        with TestClient(behind_proxy(app, "203.0.113.9")) as client:
            response = client.post("/v1/chat/completions", json=body, headers=headers)
            assert response.status_code == 404, (
                f"answered {response.status_code}: the caller's own first header decided the "
                "allow list, so this request was admitted or refused on 8.8.8.8"
            )
            assert response.json()["error"]["code"] == "model_not_found"

            # And the same two headers with the proxy naming an address outside the range is refused.
            headers_out = [("Authorization", f"Bearer {key}"),
                           ("X-Forwarded-For", "10.5.5.5"),
                           ("X-Forwarded-For", "9.9.9.9")]
            refused = client.post("/v1/chat/completions", json=body, headers=headers_out)
            assert refused.status_code == 403
            assert refused.json()["error"]["code"] == "ip_not_allowed"
    finally:
        settings.ip_allowlist, settings.trusted_proxy_cidrs = original


# --------------------------------------------------------------------------- one read site
def test_the_header_is_read_in_one_place_and_with_getlist() -> None:
    """A second reader that takes only the first header would re-open this (#962's drift shape)."""
    import re

    root = pathlib.Path(__file__).resolve().parents[1] / "packages" / "router" / "src" / "buncha_ai"
    readers = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if re.search(r'headers\.get\(\s*"x-forwarded-for"', text):
            readers.append(path.name)
    assert readers == [], f"{readers} read only the first X-Forwarded-For header"


def test_the_guide_says_every_header_of_that_name_is_read() -> None:
    docs = (pathlib.Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text(
        encoding="utf-8"
    )
    assert "#965" in docs
