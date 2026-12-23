"""IPv6 posture (#349): what the bind serves, what the guards match, what the docs promise.

The ticket asks one question — what is the state of IPv6 support — and the answer came out of a
measurement rather than a reading: three throwaway routers, one per `host` value, each with a fake
engine behind it so a request reached admission and wrote a request-log row. What that measurement
proved is pinned here in the three forms a test can hold:

* the semantics of the address the guards actually see (`net.client_ip`, `ip_in_allowlist`),
* the shape uvicorn and asyncio hand the process for each documented `host` value — a real socket,
  not an inference about uvicorn's behaviour, which is the unverified claim the ticket named,
* the sentence in `docs/deployment.md` an operator is meant to act on, so #291's habit extends to
  it: the guide is what recommends `host=""`, and a guide that stops saying so should fail something.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from starlette.datastructures import Headers

from buncha_ai import settings_catalog
from buncha_ai.config import Settings, get_settings
from buncha_ai.net import client_ip, ip_in_allowlist, parse_allowlist

REPO = Path(__file__).resolve().parents[1]
DEPLOYMENT = REPO / "docs" / "deployment.md"
V6_UNAVAILABLE = "this host has no IPv6 loopback, so the bind half of #349 cannot be measured here"


def _ipv6_available() -> bool:
    """Probe rather than assume: a sandbox without IPv6 must not report a bind that never happened."""
    probe = socket.socket(socket.AF_INET6)
    try:
        probe.bind(("::1", 0))
    except OSError:
        return False
    finally:
        probe.close()
    return True


HAS_V6 = _ipv6_available()


class _Echo(asyncio.Protocol):
    """One line in, the same line back, then close: enough to prove a family answered."""

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport

    def data_received(self, data: bytes) -> None:
        self.transport.write(data)
        self.transport.close()


def _free_port() -> int:
    """One reserved port, shared by both families of an empty bind.

    Port 0 would not do: asyncio binds each family separately, so two sockets each asking for a free
    port may get two different ones, and the test would then connect to a port nobody listens on.
    """
    probe = socket.socket(socket.AF_INET)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@asynccontextmanager
async def _bound(host: str) -> AsyncIterator[tuple[int, list[int]]]:
    """Bind like `uvicorn.run(host=…, port=…)` does and yield (port, each socket's family).

    uvicorn's standard path is `loop.create_server(host=config.host, port=config.port)`
    (`uvicorn/server.py`), which is what `main.serve()` reaches with `Settings.host` — so this is the
    same call the router makes, with an echo protocol instead of the app. The sockets outlive the
    yield: a bind measured by connecting to it cannot be closed before the connect.
    """
    server = await asyncio.get_running_loop().create_server(_Echo, host=host, port=_free_port())
    sockets = server.sockets or []
    try:
        yield sockets[0].getsockname()[1], [s.family for s in sockets]
    finally:
        server.close()
        await server.wait_closed()


async def _answers(port: int, *, family: int) -> bool:
    """True when a caller of `family` gets its own line back; False when it is refused."""
    target = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    try:
        reader, writer = await asyncio.open_connection(target, port)
    except OSError:  # a refused connection is the answer: that family is not listening
        return False
    try:
        writer.write(b"ping\n")
        await writer.drain()
        return await asyncio.wait_for(reader.read(16), 2.0) == b"ping\n"
    except (TimeoutError, EOFError):
        return False
    finally:
        writer.close()


# --------------------------------------------------------------------------- the bind, measured
@pytest.mark.skipif(not HAS_V6, reason=V6_UNAVAILABLE)
async def test_the_ipv4_wildcard_host_answers_ipv4_only() -> None:
    """`0.0.0.0` is the IPv4 wildcard: the v6 loopback gets nothing. The bind #365 replaced.

    Kept because it is the value an operator sets when they want the old single-family behaviour, and
    because the guide's table claims it. `tests/test_ipv6_posture.py` measures all three binds by
    binding them, which is what keeps the table in `docs/deployment.md` §2 honest.
    """
    async with _bound("0.0.0.0") as (port, families):
        assert families == [socket.AF_INET], "a 0.0.0.0 bind stopped being one IPv4 socket"
        assert await _answers(port, family=socket.AF_INET)
        assert not await _answers(port, family=socket.AF_INET6)


@pytest.mark.skipif(not HAS_V6, reason=V6_UNAVAILABLE)
async def test_double_colon_host_is_ipv6_only_not_dual_stack() -> None:
    """The claim the ticket's premise got wrong, pinned so the guide's correction cannot rot.

    Linux would default a v6 socket to dual-stack (`/proc/sys/net/ipv6/bindv6only` is 0), but
    asyncio sets `IPV6_V6ONLY` on every IPv6 server socket it creates (`asyncio/base_events.py`, the
    block commented "Disable IPv4/IPv6 dual stack support"). So `::` is *not* how you serve both
    families, and an IPv4 client of it is refused.
    """
    async with _bound("::") as (port, families):
        assert families == [socket.AF_INET6], "a :: bind stopped being one IPv6 socket"
        assert await _answers(port, family=socket.AF_INET6)
        assert not await _answers(port, family=socket.AF_INET)


@pytest.mark.skipif(not HAS_V6, reason=V6_UNAVAILABLE)
async def test_empty_host_serves_both_families_on_two_sockets() -> None:
    """What the guide recommends, verified: an empty `host` binds both families as two sockets.

    Two sockets is also why a peer address is never the IPv4-mapped form — each family reports its
    own — which is the fact `net._matchable`'s docstring now points at a proxy for instead.
    """
    async with _bound("") as (port, families):
        assert sorted(families) == sorted([socket.AF_INET, socket.AF_INET6]), (
            f"an empty bind gave {families}; the guide says both families, so both sockets"
        )
        assert await _answers(port, family=socket.AF_INET)
        assert await _answers(port, family=socket.AF_INET6)


def test_the_default_bind_is_the_empty_dual_stack_value_and_passed_through() -> None:
    """#365 answered: the default is the empty bind, so IPv6 answers out of the box.

    Four halves, each one a way the default could silently revert. The field's default and
    `get_settings()` reading it, because the guide's table and `.env.example` both say what the
    default does. `serve()` handing it to uvicorn rather than inventing a bind of its own, because an
    empty value is exactly the kind a helper would be tempted to substitute. And the guide marking the
    empty row as the default, because that sentence is the one an operator acts on.

    The bind itself is measured above by `test_empty_host_serves_both_families_on_two_sockets`, which
    binds the value for real rather than asserting a string.
    """
    assert Settings.model_fields["host"].default == ""
    assert get_settings().host == ""

    seen: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> None:
        seen.update(kwargs)

    import buncha_ai.main as main

    original = main.uvicorn.run
    main.uvicorn.run = fake_run  # type: ignore[assignment]
    try:
        main.serve()
    finally:
        main.uvicorn.run = original  # type: ignore[assignment]
    assert seen["host"] == "", "serve() stopped passing the default bind through unchanged"

    guide = _families_section()
    assert "| empty **(default)** |" in guide, (
        "the guide's table no longer marks the dual-stack bind as the default (#365)"
    )


# --------------------------------------------------------------------------- the address guards
def test_allowlist_entries_are_per_family_in_both_directions() -> None:
    """`::1/128` admits the v6 loopback and refuses `127.0.0.1`, and the reverse. Measured live.

    The shipped suite covered a v6 entry matching a v6 address and a mapped address matching a v4
    entry; what nobody pinned was the asymmetry an operator has to know before writing a list,
    because a dual-stack router with a v6-only list silently refuses every v4 caller on it.
    """
    v6_only = parse_allowlist("::1/128")
    assert ip_in_allowlist("::1", v6_only)
    assert not ip_in_allowlist("127.0.0.1", v6_only)

    v4_only = parse_allowlist("127.0.0.1/32")
    assert ip_in_allowlist("127.0.0.1", v4_only)
    assert not ip_in_allowlist("::1", v4_only)

    # Neither family borrows the other's range: a v6 list covers no plain v4 address, however local.
    assert not ip_in_allowlist("127.0.0.1", parse_allowlist("::1/128 fe80::/64"))
    assert ip_in_allowlist("fe80::1", parse_allowlist("fe80::/64"))


def test_mapped_ipv6_matches_only_its_own_ipv4_range() -> None:
    """`net._matchable`'s reason for existing, both ways: admitted by its own range, refused by others.

    Measured on a live router with its front proxy listed in `trusted_proxy_cidrs` and `ip_allowlist`
    `["127.0.0.1/32"]`: a forwarded `::ffff:127.0.0.1` was admitted and a forwarded `::ffff:8.8.8.8`
    refused, so the mapped form is matched by value rather than waved through because it parses.
    """
    allow = parse_allowlist("127.0.0.1/32 203.0.113.7")
    assert ip_in_allowlist("::ffff:127.0.0.1", allow)
    assert not ip_in_allowlist("::ffff:8.8.8.8", allow)
    assert not ip_in_allowlist("::ffff:203.0.113.8", allow)
    # A v6 entry only takes a mapped address if the address really falls inside it, and `::/0` is
    # the one entry that means "every v6-shaped caller", mapped ones included.
    assert not ip_in_allowlist("::ffff:127.0.0.1", parse_allowlist("2001:db8::/32"))
    assert ip_in_allowlist("::ffff:127.0.0.1", parse_allowlist("::/0"))


def test_a_v6_address_and_a_v4_one_are_distinct_principals() -> None:
    """`client_ip` is what the rate buckets and the log key on (#212), so two families must not merge."""
    assert ipaddress.ip_address("::1") != ipaddress.ip_address("127.0.0.1")
    assert ipaddress.ip_address("::ffff:127.0.0.1").ipv4_mapped == ipaddress.ip_address("127.0.0.1")

    class _Peer:
        def __init__(self, host: str) -> None:
            self.host = host

    class _Req:
        # Starlette's headers, not a dict: `client_ip` reads `getlist()`, and a dict has no such
        # method and cannot carry a repeated header (#965).
        headers = Headers({})
        client: object | None = None

    v6, v4 = _Req(), _Req()
    v6.client = _Peer("::1")
    v4.client = _Peer("127.0.0.1")
    assert client_ip(v6, trusted_proxies=[]) == "::1"  # type: ignore[arg-type]
    assert client_ip(v4, trusted_proxies=[]) == "127.0.0.1"  # type: ignore[arg-type]

    # Behind a listed proxy the forwarded spelling is what counts, and a v6 address survives it
    # untouched; from a peer that is not listed the same request reports its peer instead of the
    # header, and with a list that names this peer the chain is read from the right (#443).
    class _Forwarded(_Req):
        headers = Headers({"x-forwarded-for": "2001:db8::5, 10.0.0.1"})

    forwarded = _Forwarded()
    forwarded.client = _Peer("127.0.0.1")
    assert client_ip(forwarded, trusted_proxies=["127.0.0.1/32", "10.0.0.1/32"]) == "2001:db8::5"  # type: ignore[arg-type]
    assert client_ip(forwarded, trusted_proxies=[]) == "127.0.0.1"  # type: ignore[arg-type]


# --------------------------------------------------------------------------- the guide's promise
def _families_section() -> str:
    text = DEPLOYMENT.read_text(encoding="utf-8")
    parts = text.split("### Which families the listener answers on", 1)
    assert len(parts) == 2, "deployment.md lost the section #349 wrote"
    return parts[1].split("\n### ", 1)[0]


def test_the_guide_names_all_three_bind_values_and_their_families() -> None:
    """`docs/deployment.md` is what recommends `host=""`, so its claim is checked, not assumed.

    #291's guards already insist every `BUNCHA_AI_*` name the guide's tables print is a real
    setting; this covers the other half — the guide must say *which families* each value answers,
    which is the sentence the ticket exists to write.
    """
    body = _families_section()
    for value in ("`0.0.0.0`", "`::`", "empty"):
        assert value in body, f"the guide no longer names the bind value {value}"
    assert "IPv4 only" in body and "IPv6 only" in body, "the guide stopped naming the families"
    assert "IPV6_V6ONLY" in body, (
        "the guide lost the reason `::` is not dual-stack, which is the premise #349 corrected"
    )
    assert "#365" in body, "the guide stopped naming the ticket that holds the default-bind choice"
    assert "::` is not the dual-stack value" in body, "the guide's central correction went missing"


def test_the_guide_tells_the_proxy_and_the_agent_story_it_measured() -> None:
    """The four claims an operator acts on after reading the section — each one measured."""
    body = _families_section()
    # #807 removed the `tls` profile, so this section used to prove the point with the nginx
    # template's own `listen [::]:80`. The claim an operator acts on is the same one — a front end
    # published as a mapped container port answers both families — and the front end the guide ships
    # now is Caddy with a bare `80:80`.
    assert "`80:80`" in body, (
        "the guide no longer names the published front-end port that carries both families (#807)"
    )
    assert "http://[::1]:8017/healthz" in body, (
        "the guide lost the measured result of a published container port over IPv6"
    )
    assert "ROUTER_URL" in body, "the guide lost that a tunnel agent dials by hostname"
    assert "trusted proxy" in body, (
        "the guide lost where the IPv4-mapped address comes from (#443 renamed the mechanism)"
    )
    assert "docs/security.md" in body, "the guide no longer points at the address tiers"
    assert "::1" in body and "allow_private_engine_urls" in body, (
        "the guide lost #302's IPv6-loopback engine carve-out"
    )


def test_the_catalog_says_what_each_bind_value_answers() -> None:
    """`host` is boot-only, so its catalogue line is the only place the page can say this (#205)."""
    meaning = settings_catalog.SETTING_MEANINGS["host"]
    assert "`0.0.0.0`" in meaning and "`::`" in meaning
    assert "empty value is the dual-stack answer" in meaning
    assert "binds both families on two sockets" in meaning, (
        "the catalogue lost the fact that the default answers IPv4 and IPv6"
    )
    assert "IPV6_V6ONLY" in meaning, "the catalogue lost the reason `::` answers one family"
    assert "TLS is terminated in front of it" in meaning, (
        "the plain-HTTP posture was dropped from the field's own words"
    )
