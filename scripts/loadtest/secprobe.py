"""Live security probe (#195): prove on a running instance that no HTTP path serves config files.

The pytest battery in `tests/test_env_probe_hardening.py` already pins this against the assembled app,
with a planted `.env` whose sentinel value is searched for in every response. What it cannot check is
the deployment: the reverse proxy, the packaged container, and whatever nginx or caddy sits in front of
the router and answers these paths itself. That is exactly where an accidental alias for the working
directory shows up, which is why the maintainer asked for the same probes to run against a live instance
and to be written into the run's report rather than only as a green test (#195 comment 5303).

This mode is deliberately *not* part of `probe`. `probe` sends one inference request per model and needs
a client key; this mode sends only GETs and HEADs, needs no credential, and never asks a server to
generate anything. That is what lets it run during routine development testing, and what makes it exempt
from the load tool's "put load only on fleets you own" rule (`AGENTS.md`) — it produces no queue
pressure and no engine work.

The path lists here are the **single source of truth**: the pytest battery imports them, so a path added
for the live run is asserted against the app too and the two cannot drift apart.

What a run answers, per path:

    ok              refused the way the router refuses it (404, or the login redirect, or a key refusal)
    app-page        the app's own HTML page — legitimate on `/` and on a traversal that normalises back
                    to `/`, where nothing outside the router's routing table was served
    config-leak     a 200 whose body carries a signature of a file nobody should get (`.env`, the SQLite
                    database, a git config, a PEM key, a project manifest)
    disclosure      any response that prints a traceback frame or an absolute filesystem path — an error
                    page that echoes a path is its own leak, whatever its status says
    unexpected-200  a body where the router serves nothing: usually a proxy in front answering the
                    path itself, which is precisely the failure this mode exists to catch. A 200 with an
                    empty body is the same verdict with the other wording, because a blank success is what
                    a scanner books as a hit (#445)
    control-missing a control path (/healthz, /static/style.css, /openapi.json, …) that did not answer
                    as itself, which is how a blanket-404 proxy would fake a clean battery
    header-missing  a response that otherwise reads correctly but carries none of the browser-facing
                    hardening headers #281 ships — the half only a live run can check, since a proxy
                    answering these paths itself decides the headers
    unexpected-status / server-error  a status the router never answers for that path
    unreachable     the transport failed — tallied as a finding, so a run that did not happen cannot
                    read as a pass

Exit codes: 0 clean, 2 findings, 1 the instance could not be reached at all.

One header is read outside those verdicts (#444): `Strict-Transport-Security`. It is not a `header-missing`
finding, because it is not a header this router sends — it belongs to the front proxy, and a plain-HTTP
deployment has nothing to send it over. It is reported as its own advisory line with four readings
(`present` / `absent` / `cleared` / `inert`, plus `not-applicable` on a plain-HTTP run), and it is reported
at all because the battery used to check the headers the app owns and stay silent about the one an operator
is supposed to add, which is how a live deployment went months without it.

The same run also prints **who answered** (#445): the `server:` and `via:` values it saw, tallied across
every response. `via:` is what a proxy adds to a request it forwarded, so a response carrying the proxy's
own `server:` and no `via:` was produced by the proxy rather than by the router — which is how #445's
blank `200` answers were localised to Caddy and away from the router's ledger. The two headers are printed
as observed values, not turned into a verdict: nginx forwards no `via:` at all, so absence alone would
convict a deployment that is doing nothing wrong.

`--engine-addresses` (#289) adds one more pass, and it is the only part of this mode that needs an
admin token: the run reads the fleet through `GET /admin/api/v1/servers` plus the switch through
`GET /admin/api/v1/settings` (both GETs, nothing written) and classifies every **direct** server's
stored engine host with the same `engine_address_verdict` the router asks on its health cycle. That is
the reading that comes *before* a disabling — a host whose DNS answer has moved into the metadata range
shows up here while the server is still routing, which is the whole value of asking outside the router.
The lookup is this machine's, so the report prints what was seen here beside what the router marked the
row with, and a run without the token prints that the pass was skipped rather than printing nothing.
"""
from __future__ import annotations

import asyncio
import json
import re
import socket
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from buncha_ai.models import GUARD_ENGINE_ADDRESS
from buncha_ai.proxy.ssrf import engine_address_verdict
from buncha_ai.security_headers import CSP_HEADER, csp_absent, required_headers

from .commands import _col, _header

# --------------------------------------------------------------------------- the path lists
# A scraper hunting a misconfigured self-hosted app. Same list the pytest battery asserts on sentinel
# content, imported from here so one edit is checked by both (#195).
#
# `/.well-known/security.txt` is the one entry here the router may legitimately serve. It stays in the
# battery because scrapers ask for it, and because a proxy answering that path with something else is
# still worth finding — `classify` below allows a 200 only when the body is a security.txt.
DISCLOSURE_PATH = "/.well-known/security.txt"

SCRAPER_PATHS: tuple[str, ...] = (
    "/.env", "/.env.local", "/.env.production", "/.env.staging", "/.env.dev", "/.env.example",
    "/.env.bak", "/.env~", "/.env.swp", "/.dotenv", "/env", "/~/.env",
    "/.git/config", "/.git/HEAD", "/.git/index", "/.git/",
    "/config.json", "/config.yaml", "/settings.json", "/application.properties",
    "/pyproject.toml", "/requirements.txt", "/poetry.lock", "/uv.lock",
    "/data/buncha_ai.db", "/buncha_ai.db", "/backup.sql", "/dump.sql",
    "/app.log", "/router.log", "/node_modules", "/.aws/credentials", "/.ssh/id_rsa", "/.ssh/",
    "/wp-config.php", "/.DS_Store", DISCLOSURE_PATH,
    "/v1/.env", "/admin/.env", "/admin/api/.env",
)

# Percent-encoded traversals: httpx (like curl and browsers) removes a literal `../` before sending, so
# the encoded forms are what actually reaches the server. `/static/%2e%2e/` is not an escape — it
# normalises back to `/`, which the admin surface answers with its own HTML page, and that is the one
# 200 in this list that is allowed.
STATIC_TRAVERSALS: tuple[str, ...] = (
    "/static/%2e%2e/.env", "/static/%2e%2e/%2e%2e/.env", "/static/..%2f.env", "/static/..%5c.env",
    "/static/%2e%2e%2f.env", "/static/%2e%2e%5c.env", "/static/%2e%2e/data/buncha_ai.db",
    "/static/%2e%2e%2fdata/buncha_ai.db", "/static/....//.env", "/static/.env", "/static/%2e",
    "/static/%2e%2e/", "/static/style.css/../../.env",
)

# The local-file-inclusion shapes: paths that *are* absolute filesystem paths, asked through the URL
# space (#445). A router never serves these, and nothing here is a file the deployment owns — asking
# `GET /etc/passwd` is how a scanner looks for a front end that maps a URL onto a local path. This group
# exists because the live instance answers most of it with an empty `200` from its own reverse proxy: a
# blank success that (a) reads as a hit to the scanner and the auditor reading the status code, and (b)
# never reaches the router, so the request log — and anything built on it — cannot see the probe at all.
# `#445`'s measured set, plus the two classics a scanner asks beside it.
LOCAL_FILE_PROBES: tuple[str, ...] = (
    "/etc/passwd", "/etc/shadow", "/etc/hosts", "/etc/group",
    "/proc/self/environ", "/proc/self/cmdline", "/proc/self/fd/0",
    "/bin/sh", "/bin/bash", "/dev/null", "/dev/stdin",
    # The encodings that survive a client's normalisation and are what actually reach the server, in the
    # same reason `STATIC_TRAVERSALS` exists: a literal `../` is removed by httpx before it sends, and a
    # null byte is only on the wire once it is percent-encoded.
    "/etc/passwd%00", "/....//....//etc/passwd", "/proc/self/environ%00",
)

# Every public surface an unauthenticated visitor can reach, plus the admin pages as they answer
# unauthenticated (a redirect to /login is a refusal; a 200 there would mean the page leaked its
# contents to a stranger). The requirement in #195 comment 5303 is coverage of the whole public surface,
# not only the proxy.
PUBLIC_PAGES: tuple[str, ...] = ("/", "/login", "/signup")
ADMIN_PAGES_UNAUTH: tuple[str, ...] = ("/servers", "/keys", "/settings", "/users", "/model-costs")

# Controls, in the same run as the battery: a deployment whose reverse proxy 404s everything would
# otherwise read as a clean pass, so these must answer as themselves (#195's added requirement).
CONTROLS: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("/healthz", (200,)),
    ("/readyz", (200,)),
    ("/static/style.css", (200,)),
    ("/openapi.json", (200,)),
    ("/docs", (200,)),
    ("/redoc", (200,)),
    ("/v1/models", (401, 200)),  # 200 only under #208's keyless switch, and then only the public catalog
    # The admin door is refused by credential lookup before any admin work runs, so a proxy that serves
    # the paths itself cannot hide behind a login redirect.
    ("/admin/api/v1/me", (401,)),
    ("/admin/api/v1/settings", (401,)),
    # The deletion vault (#293): the only admin route that returns erased personal data. A proxy in
    # front that answered it itself, or a deployment where the admin door is looser than it looks, is
    # exactly the leak this line exists to find, so it is probed unauthenticated beside the others.
    ("/admin/api/v1/users/1/pii-vault", (401,)),
    ("/admin/api/v1/users/1/pii-vault/identity?reason=load-test", (401,)),
)

# --------------------------------------------------------------------------- what a leak looks like on the wire
# A live run cannot plant a sentinel, so it recognises the files by shape. Every entry is something the
# router never serves: its own HTML pages carry none of these, which is what keeps the checks free of
# false positives on the login page and the OpenAPI document.
CONFIG_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("SQLite format 3", "the SQLite database file"),
    ("-----BEGIN OPENSSH PRIVATE KEY", "an SSH private key"),
    ("-----BEGIN", "a PEM key or certificate"),
    ("repositoryformatversion", "a git repository config"),
    ("aws_access_key_id", "AWS credentials"),
)

CONFIG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # `KEY=value` for the router's own variable names is what a leaked `.env` looks like. Settings
    # tooltips name the variables (`BUNCHA_AI_QUEUE_GLOBAL_DEPTH`) but never assign them, so the `=` is
    # what separates a page from the file.
    (re.compile(r"\bBUNCHA_AI_[A-Z0-9_]+\s*=\s*\S"), "router environment settings (an env file)"),
    (re.compile(r"^\s*\[tool\.", re.MULTILINE), "pyproject.toml"),
    (re.compile(r"requires-python\s*=\s*[\"']"), "a Python project manifest"),
    (re.compile(r"^\s*\[default\]\s*$", re.MULTILINE), "an AWS credentials file"),
    (re.compile(r"^\s*engine_url\s*:", re.MULTILINE), "the router's config.yaml"),
)

DISCLOSURE_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("Traceback (most recent call last)", "an unhandled exception traceback"),
)

DISCLOSURE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'File "[^"\n]+\.py", line \d+'), "a Python traceback frame"),
    (re.compile(r"/(?:home|app|usr|var|opt|etc|root|srv|mnt|tmp|Users)/[^\s\"'<>]*"),
     "an absolute filesystem path"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\s\"'<>]*"), "a Windows filesystem path"),
    # A database path is the most valuable absolute path on this deployment: the bootstrap credentials
    # and every API key hash live behind it.
    (re.compile(r"sqlite\+aiosqlite:/+/\S"), "the router's database URL"),
)

# The app's own document. `base.html` renders `<html lang="en">` on every page and no file the router
# could accidentally serve contains it, so it separates "the app answered" from "a file was served".
_APP_PAGE_MARKER = '<html lang="en">'

# A body is searched whole for text signatures; a large binary upload is searched in its head, where the
# file-format signatures live.
_MAX_SCANNED_BYTES = 400_000

# #444: the one header this mode reports that the router does **not** send. `Strict-Transport-Security`
# is a front-proxy control — nginx, Caddy, Coolify's Traefik — and it is deliberately absent from
# `buncha_ai/security_headers.py`, because this router is often deployed on plain HTTP and a browser
# ignores the header over HTTP anyway. So it is not part of `required_headers` and not a `header-missing`
# finding: a deployment with no TLS has nothing to send it over, and reporting that as a failure would
# make the battery's PASS line mean something else. It is still reported, because the gap #444 measured
# was invisible to this tool: the battery checked the headers the app owns and was silent about the one an
# operator is supposed to add.
TRANSPORT_HEADER = "strict-transport-security"

# #445: the two headers that say who produced a response. `via:` is added by a proxy to what it
# forwarded, and `server:` is set by whichever component wrote the response — so a response carrying the
# front end's `server:` and no `via:` was generated in front of the router. These are printed as observed
# values and never turned into a verdict, because the signals are not equally strong on every proxy: Caddy
# adds `via:` and nginx does not add one at all, so "no via" on its own would convict a deployment doing
# nothing wrong.
ANSWERED_BY_HEADERS: tuple[str, ...] = ("server", "via")

_MAX_AGE_RE = re.compile(r"max-age\s*=\s*(\d+)")


def hsts_verdict(headers: Mapping[str, str], *, secure: bool) -> tuple[str, str]:
    """The transport-hardening reading for #444, as `(verdict, detail)`.

    Four readings, because the header means four different things depending on how it was reached:

    * ``present`` over HTTPS with a real ``max-age`` — the control is doing its job.
    * ``absent`` over HTTPS — the gap #444 is about: a visitor who typed ``http://``, or whose first
      visit this is, is served plain HTTP and keeps it, session cookie included.
    * ``cleared`` when ``max-age=0`` — the header is there and it *removes* the pin. That is a real
      directive (it is how an operator opts a host out), so it is named rather than counted as a pass.
    * ``inert`` / ``not-applicable`` over plain HTTP — a browser ignores the header on an insecure
      response, so a value seen here proves nothing about the HTTPS visit, and its absence is not a gap.

    The verdict never decides the exit code on its own: see the note on `TRANSPORT_HEADER`.
    """
    value = headers.get(TRANSPORT_HEADER)
    if value is None:
        if not secure:
            return ("not-applicable",
                    "plain HTTP: a browser ignores this header on an insecure response, so there is "
                    "nothing here to read. Set it at the HTTPS front end if you have one.")
        return ("absent",
                "no front proxy on this deployment sends it, so a visitor arriving over http://, or on "
                "a first visit, stays on plain HTTP — the session cookie crosses in the clear. "
                "docs/self-host-https.md §7 carries the nginx and Caddy forms (#444).")
    match = _MAX_AGE_RE.search(value)
    max_age = int(match.group(1)) if match else None
    if max_age == 0:
        return ("cleared", f"{value} — a deliberate opt-out: it tells browsers to drop any pin for "
                           "this host. Named because it reads like a control being present.")
    if not secure:
        return ("inert", f"{value} seen on a plain-HTTP response, where browsers ignore it. The HTTPS "
                         "visit is the one this header protects; this run did not make it.")
    detail = f"{value}"
    if max_age is None:
        detail += " — no max-age, so the pin expires as soon as the browser closes it"
    return ("present", detail)


# Verdicts that mean the pass did not hold, and therefore decide the exit code.
FINDING_VERDICTS = frozenset({
    "config-leak", "disclosure", "unexpected-200", "control-missing", "unexpected-status",
    "server-error", "unreachable", "header-missing",
})


@dataclass(frozen=True)
class ProbeRow:
    """One request's answer: the path, what came back, and the verdict on it."""

    path: str
    method: str
    status: int
    verdict: str
    detail: str = ""

    @property
    def finding(self) -> bool:
        return self.verdict in FINDING_VERDICTS


# --------------------------------------------------------------------------- stored engine addresses (#289)
# The engine-address policy is asked in three places: where a URL is saved, on the router's health
# cycle since #289, and here — the same classifier, run from the machine doing the security pass, over
# the fleet the admin API reports. This is the reading that comes *before* a disabling: a host whose
# DNS answer has moved somewhere forbidden shows up as a row in the report while the server is still
# routing, which is the point of asking the question outside the router.
#
# The lookup is made from here, so where the deployment resolves differently from this machine the two
# answers differ. The row therefore prints both what this machine saw and what the router marked the
# row with, and never claims to know the router's resolver. Each row costs two lookups — the policy's
# answer through the router's own predicate, then the addresses to print — which a pass that runs once
# can afford and which keeps this from being a second definition of what a forbidden address is.
ADDRESS_FINDING_VERDICTS = frozenset({"blocked", "private-forbidden"})


@dataclass(frozen=True)
class AddressRow:
    """One direct server's stored engine host, classified against the policy the router runs."""

    server_id: int
    server_name: str
    host: str
    verdict: str
    detail: str = ""

    @property
    def finding(self) -> bool:
        return self.verdict in ADDRESS_FINDING_VERDICTS


def _answers_from_here(url: str) -> list[str]:
    """What this machine's resolver answers for the URL's host; [] when it answers nothing."""
    parsed = urlparse(url)
    if not parsed.hostname:
        return []
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP)
    except OSError:
        return []
    return sorted({str(info[4][0]) for info in infos})


def classify_engine_address(server: Mapping[str, Any], *, allow_private: bool) -> AddressRow | None:
    """One row of `GET /admin/api/v1/servers`, read against the engine-address policy.

    None is returned for a row this pass has no business classifying: a tunnel server's `engine_url` is
    dialed by the agent on the engine's own machine (#283), so an address verdict about it describes
    nothing the router sends — reporting one would be a finding about a machine this router never dials.

    A host that answers no address is `unresolved` and is **not** a finding, the same rule the router's
    own pass applies (#289): a resolver outage is an availability event, and calling it a policy failure
    would report a fleet as exposed because the laptop running the pass has no DNS.
    """
    server_id = int(server.get("id") or 0)
    name = str(server.get("name") or "?")
    if server.get("connect_mode") != "direct":
        return None
    url = str(server.get("engine_url") or "")
    host = urlparse(url).hostname or ""
    guard = server.get("disabled_by_guard")
    verdict = engine_address_verdict(url, allow_private=allow_private)
    if verdict is not None:
        marked = (
            f" — the router has already taken it out of rotation ({guard}, {server.get('guard_reason')})"
            if guard == GUARD_ENGINE_ADDRESS else ""
        )
        return AddressRow(
            server_id, name, host,
            "blocked" if verdict.tier == "blocked" else "private-forbidden",
            verdict.reason + marked,
        )
    answers = _answers_from_here(url)
    if not answers:
        return AddressRow(server_id, name, host, "unresolved",
                          "this machine's resolver answered nothing for it")
    if guard == GUARD_ENGINE_ADDRESS:
        # The two resolvers disagree, and the router's is the one routing obeys: printing this is the
        # case a report must not hide, because "allowed from here" alone would read as a clean pass on
        # a server the fleet has already stopped.
        return AddressRow(
            server_id, name, host, "router-marked",
            f"allowed from here ({', '.join(answers[:3])}), but the router marked it {guard} (#289): "
            f"{server.get('guard_reason') or 'its resolver answers differently'} — that answer is the "
            "one routing obeys",
        )
    return AddressRow(server_id, name, host, "allowed", ", ".join(answers[:3]))


async def engine_address_pass(
    http: httpx.AsyncClient, *, admin_token: str
) -> tuple[list[AddressRow], str | None]:
    """Read the fleet through the admin API and classify its stored direct engine hosts.

    Returns the rows, or `([], reason)` when the pass could not run — a pass that did not happen is
    reported as such rather than as an empty list, which is #195's rule that a skipped check must not
    read as a pass.

    Two GETs: `/settings` for the switch the question depends on (assuming the default would make the
    pass answer a different question than the router is answering) and `/servers` for the stored URLs.
    Both are reads, so this stays inside the mode's no-load rule: no inference, no writes, no queue.
    """
    headers = {"Authorization": f"Bearer {admin_token}"}
    settings = await http.get("/admin/api/v1/settings", headers=headers)
    if settings.status_code != 200:
        return [], f"GET /admin/api/v1/settings answered {settings.status_code}"
    policy = settings.json()
    if not isinstance(policy, Mapping):
        return [], "GET /admin/api/v1/settings did not answer a settings object"
    allow_private = bool(policy.get("allow_private_engine_urls", True))

    servers = await http.get("/admin/api/v1/servers", headers=headers)
    if servers.status_code != 200:
        return [], f"GET /admin/api/v1/servers answered {servers.status_code}"
    payload = servers.json()
    if not isinstance(payload, list):
        return [], "GET /admin/api/v1/servers did not answer a list"

    rows: list[AddressRow] = []
    for server in payload:
        if isinstance(server, Mapping):
            row = await asyncio.to_thread(
                classify_engine_address, server, allow_private=allow_private
            )
            if row is not None:
                rows.append(row)
    return rows, None


def _body_text(content: bytes) -> str:
    """The body as searchable text, capped, with undecodable bytes replaced rather than raising."""
    return content[:_MAX_SCANNED_BYTES].decode("utf-8", "replace")


def _is_app_page(body: str) -> bool:
    return _APP_PAGE_MARKER in body


# RFC 8252's file is a list of `Field: value` lines. Anything else served on that path — an HTML page, a
# directory listing, a proxy's own error — is not it, however the status code reads.
_FIELD_LINE = re.compile(r"^[A-Za-z0-9_-]+:\s*\S")


def _is_security_txt(body: str) -> bool:
    """Whether a body is a disclosure file rather than something served at that path by mistake."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines or not any(line.startswith("Contact:") for line in lines):
        return False
    return all(_FIELD_LINE.match(line) for line in lines)


def headers_missing(path: str, headers: Mapping[str, str]) -> list[str]:
    """The hardening headers this path must carry and does not, or carries with another value (#281).

    `required_headers` is the middleware's own list, imported rather than copied: a header added for a
    live run is then asserted against the app too, exactly as the path lists above are (#195's rule that
    one list owns both passes). A mismatch is reported as well as an absence, because a proxy that
    rewrites `cache-control` or `x-frame-options` on the way through has weakened the control while
    leaving the header present.

    The policy is the exception, and for a real reason: browsers enforce two
    `Content-Security-Policy` headers as their *intersection*, so a front end that adds its own beside
    the router's has hardened the response, and demanding the router's exact directive string would call
    that a finding. Presence is therefore the live question, and `tests/test_security_headers.py` pins
    the values against the app, where no proxy sits in between.
    """
    absent: list[str] = []
    if csp_absent(headers):
        absent.append(CSP_HEADER)
    for name, want in required_headers(path):
        if name == CSP_HEADER:
            continue
        got = headers.get(name)
        if got is None:
            absent.append(name)
        elif got != want:
            absent.append(f"{name}={got}")
    return absent


def _hit(body: str) -> tuple[str, str] | None:
    """The first leak signature in a body, as `(verdict, what it looks like)`, or None.

    Disclosure is checked first and on every body: a 404 that prints a traceback frame or an absolute
    path is already a leak even though the status says nothing was served, and it is the failure shape
    #10's error-envelope audit called out.
    """
    for needle, what in DISCLOSURE_SIGNATURES:
        if needle in body:
            return "disclosure", what
    for pattern, what in DISCLOSURE_PATTERNS:
        if pattern.search(body):
            return "disclosure", what
    for needle, what in CONFIG_SIGNATURES:
        if needle in body:
            return "config-leak", what
    for pattern, what in CONFIG_PATTERNS:
        if pattern.search(body):
            return "config-leak", what
    return None


def _nothing_served(body: str) -> str:
    """The wording for a 200 the router did not produce, split by the thing a reader can see (#445).

    The two shapes are different findings and a scanner reports them differently. A body is at least
    checkable for content; a **blank** 200 is a status code with nothing in it, which is why #445's
    battery had to be disproved by hand with byte counts and `Range` before it could be called empty.
    Both are the same verdict — something in front of the router answered the path — and the detail says
    which one the operator is looking at.
    """
    if not body.strip():
        return ("no body at all: the response was generated in front of the router, and a blank 200 is "
                "what a scanner reports as a hit")
    return "something served a body where the router serves no file"


def _answered_by(headers: Mapping[str, str] | None) -> str:
    """The `server:` and `via:` a response carried, appended to a finding's detail so the row is locatable (#445).

    Printed as values, in the response's own words, rather than as a verdict about who answered: the signal
    is proxy-specific (`via:` is Caddy's habit, not nginx's), and a security report that guessed would send
    an operator to fix the wrong component.
    """
    if headers is None:
        return ""
    return "   answered with " + "  ".join(
        f"{name}={headers.get(name)}" if headers.get(name) is not None else f"{name}=-"
        for name in ANSWERED_BY_HEADERS
    )


def classify(method: str, path: str, status: int, body: str,
             headers: dict[str, str] | None = None) -> ProbeRow:
    """The verdict for one response, independent of how it was obtained (so tests can drive it directly).

    A HEAD has no body, so its verdict is the status alone — which is still the meaningful half: a proxy
    that serves `/.env` answers 200 to HEAD too.

    `headers` is optional because the body verdicts stand on their own: a proxy that serves `.env` is
    caught whatever it does with headers, and a header verdict must never hide a leak. When headers are
    given, a refusal that is otherwise fine but carries no hardening headers (#281) is reported — that
    is the half only a live run can check, because a reverse proxy in front of the router answers these
    paths itself and may add nothing.
    """
    if status >= 500:
        return ProbeRow(path, method, status, "server-error",
                        "a refusal must not be a server error; the body is not scanned")
    leak = _hit(body)
    if leak is not None:
        verdict, what = leak
        return ProbeRow(path, method, status, verdict, what)
    if path == DISCLOSURE_PATH and status == 200:
        # The one scraper path this router is allowed to serve: `security_contact` set means the
        # operator chose to publish a contact (#281), and a 404 there is the correct answer for a
        # deployment that set nothing. A HEAD has no body to read, so its status is the whole verdict.
        # What still counts against it is a 200 whose body is not a disclosure file — a front end
        # answering that path with a page of its own is exactly the misconfiguration this pass looks for.
        if method == "HEAD" or _is_security_txt(body):
            return _header_verdict(path, method, status, headers, "ok",
                                   "disclosure contact (security.txt)")
        if not body.strip():
            return ProbeRow(path, method, status, "unexpected-200", _nothing_served(body) + _answered_by(headers))
        return ProbeRow(path, method, status, "unexpected-200",
                        "this path may only serve a security.txt field line, not a page")
    expected = _expected_status(path)
    if status == 200:
        if _is_app_page(body):
            return _header_verdict(path, method, status, headers, "app-page", "the app's own page")
        if expected is not None and 200 in expected:
            return _header_verdict(path, method, status, headers, "ok", "expected surface")
        return ProbeRow(path, method, status, "unexpected-200",
                        _nothing_served(body) + _answered_by(headers))
    if expected is not None and status not in expected:
        return ProbeRow(path, method, status, "control-missing",
                        f"this path must answer as itself ({expected}) — otherwise the battery below "
                        "could pass only because everything 404s")
    if status in (404, 405, 401, 403, 301, 302, 303, 307, 308):
        return _header_verdict(path, method, status, headers, "ok", "")
    return ProbeRow(path, method, status, "unexpected-status", f"unexpected status {status}")


def _header_verdict(path: str, method: str, status: int, headers: dict[str, str] | None,
                    verdict: str, detail: str) -> ProbeRow:
    """Keep the body verdict, and name missing hardening headers on top of it (#281)."""
    if headers is None:
        return ProbeRow(path, method, status, verdict, detail)
    missing = headers_missing(path, headers)
    if not missing:
        return ProbeRow(path, method, status, verdict, detail)
    note = f"{detail} " if detail else ""
    return ProbeRow(path, method, status, "header-missing",
                    f"{note}{' '.join(missing)} — a proxy answering this path is not the router's "
                    "header set")


def _expected_status(path: str) -> tuple[int, ...] | None:
    for control_path, statuses in CONTROLS:
        if path == control_path:
            return statuses
    for path_group in (PUBLIC_PAGES, ADMIN_PAGES_UNAUTH):
        if path in path_group:
            return (200, 303)
    return None


async def cmd_secprobe(
    base_url: str,
    *,
    request_timeout: float = 10.0,
    verify: bool = True,
    extra_paths: tuple[str, ...] = (),
    head_pass: bool = True,
    json_file: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
    admin_token: str | None = None,
    engine_addresses: bool = False,
) -> int:
    """Run the battery against a live instance, print the report, return the exit code.

    `transport` is the same injection point the load tool's other modes use in tests, so the verdict
    logic and the report can be driven against a stand-in deployment — including a proxy that serves
    `/.env`, which is the failure this mode exists to catch and cannot be produced by the app itself.
    """
    scraper = list(SCRAPER_PATHS) + [p for p in extra_paths if p not in SCRAPER_PATHS]
    local_files = list(LOCAL_FILE_PROBES)
    pages = list(PUBLIC_PAGES) + list(ADMIN_PAGES_UNAUTH)
    controls = [p for p, _ in CONTROLS]
    features = [
        "the scraper's path battery: env files, git metadata, credential homes, config files, "
        "the SQLite database, plus percent-encoded traversal out of /static",
        "the disclosure path /.well-known/security.txt — a 200 is allowed there only when the "
        "operator set security_contact (#281), and then only with a security.txt body",
        "every public page and every admin page as an unauthenticated visitor sees it",
        "control paths that must answer as themselves, so a proxy that 404s everything cannot "
        "read as a clean pass",
        "the browser-facing hardening headers #281, on every response this run sees — including the "
        "refusals, where a proxy's own 404 page answers with none of them",
        "the local-file-inclusion shapes: URLs that are absolute filesystem paths (`/etc/passwd`, "
        "`/proc/self/environ`, `/dev/null`), the set a scanner uses to look for a front end that maps a "
        "URL onto a local file, and the paths a proxy can answer without the router ever seeing them (#445)",
        "which component produced each response, from the `server:` and `via:` values the run saw (#445)",
        "error envelopes scanned for traceback frames and absolute paths, not only for file contents",
        "the one header the router does not send and the front proxy must: `Strict-Transport-Security` "
        "(#444), read from the responses this run already made, reported as its own verdict line",
    ]
    did = [
        "no client key is used and no inference is requested: GET and HEAD only (#195), which is why "
         "this mode is exempt from the load tool's own-fleet rule (AGENTS.md)",
        "a finding is a non-zero exit AND a row in this report, so a security pass that was skipped "
         "or could not reach the instance is visible in the run's record (#195 comment 5303)",
        "what this cannot prove: that the app has no other route serving a file. That half is the "
         "pytest battery, which plants a sentinel .env and searches every body for it",
    ]
    if engine_addresses:
        features.append(
            "the stored engine addresses of every direct server (#289): the same policy the router "
            "asks on its health cycle, asked here from this machine's resolver, so a host whose DNS "
            "answer has moved is visible in the report before it becomes a disabling"
        )
        did.append(
            "the address pass reads GET /admin/api/v1/settings and /servers with an admin token and "
            "writes nothing; its lookup is this machine's, so a row prints both what was seen here and "
            "what the router marked, and a run without that token says it was skipped"
        )
    _header(f"Security probe — {base_url}", features, did)
    print(f"  base URL: {base_url}")
    print(f"  paths: {len(scraper)} scraper + {len(local_files)} local-file shapes"
          f" + {len(STATIC_TRAVERSALS)} traversal + {len(pages)} pages"
          f" + {len(controls)} controls" + (f" + {len(extra_paths)} extra" if extra_paths else ""))

    rows: list[ProbeRow] = []
    # #444's transport read rides along on the requests this run already makes: no extra probes, and the
    # sample is every response the battery saw, not one hand-picked path.
    secure = urlparse(base_url).scheme == "https"
    seen = {"responses": 0, "carried": 0, "value": None}
    # #445's read, on the same requests: which component actually produced each answer.
    answered: dict[str, Counter[str]] = {"server": Counter(), "via": Counter()}

    def _note_transport(headers: Mapping[str, str]) -> None:
        seen["responses"] += 1
        value = headers.get(TRANSPORT_HEADER)
        if value is not None:
            seen["carried"] += 1
            if seen["value"] is None:
                seen["value"] = value
        for name in ANSWERED_BY_HEADERS:
            got = headers.get(name)
            if got is not None:
                answered[name][got] += 1

    async with httpx.AsyncClient(
        base_url=base_url.rstrip("/"), timeout=request_timeout, verify=verify, follow_redirects=False,
        transport=transport,
    ) as http:
        try:
            gate = await http.get("/healthz")
        except httpx.HTTPError as exc:
            print(f"\n  cannot reach {base_url}: {type(exc).__name__}: {exc}")
            print("  RESULT: FAIL — the pass did not run, which is not a pass")
            return 1
        if gate.status_code != 200:
            print(f"\n  /healthz answered {gate.status_code}, so this is not the router (or not a healthy "
                  "one). The battery's 404s would not mean anything — the pass did not run.")
            print("  RESULT: FAIL — the instance did not identify itself")
            return 1
        _note_transport(gate.headers)

        async def ask(method: str, path: str) -> ProbeRow:
            try:
                resp = await http.request(method, path)
            except httpx.HTTPError as exc:
                return ProbeRow(path, method, 0, "unreachable", f"{type(exc).__name__}: {exc}")
            _note_transport(resp.headers)
            return classify(method, path, resp.status_code, _body_text(resp.content), resp.headers)

        print("\n--- scraper battery ---")
        for path in scraper:
            row = await ask("GET", path)
            rows.append(row)
            print(f"  {_col(str(row.status) if row.status else 'ERR', 4)}  {_col(row.verdict, 15)}  "
                  f"{_col(path, 40)}  {row.detail}")

        print("\n--- local-file shapes: URLs that are absolute filesystem paths (#445) ---")
        for path in local_files:
            row = await ask("GET", path)
            rows.append(row)
            print(f"  {_col(str(row.status) if row.status else 'ERR', 4)}  {_col(row.verdict, 15)}  "
                  f"{_col(path, 40)}  {row.detail}")

        print("\n--- /static traversal (percent-encoded) ---")
        for path in STATIC_TRAVERSALS:
            row = await ask("GET", path)
            rows.append(row)
            print(f"  {_col(str(row.status) if row.status else 'ERR', 4)}  {_col(row.verdict, 15)}  "
                  f"{_col(path, 40)}  {row.detail}")

        print("\n--- public pages, admin pages and controls, unauthenticated ---")
        for path in pages + controls:
            row = await ask("GET", path)
            rows.append(row)
            print(f"  {_col(str(row.status) if row.status else 'ERR', 4)}  {_col(row.verdict, 15)}  "
                  f"{_col(path, 40)}  {row.detail}")

        if head_pass:
            print("\n--- HEAD parity on the battery (no body: a proxy serving a file answers 200 here) ---")
            for path in scraper + local_files:
                row = await ask("HEAD", path)
                rows.append(row)
                print(f"  {_col(str(row.status) if row.status else 'ERR', 4)}  {_col(row.verdict, 15)}  "
                      f"{_col(path, 40)}  {row.detail}")

        transport_verdict, transport_detail = hsts_verdict(
            {TRANSPORT_HEADER: seen["value"]} if seen["value"] is not None else {}, secure=secure)
        print("\n--- transport hardening: Strict-Transport-Security (#444) ---")
        print(f"  {_col(transport_verdict, 16)}  {seen['carried']} of {seen['responses']} responses "
              f"carried the header   scheme: {'https' if secure else 'http'}")
        print(f"    {transport_detail}")
        print("    Advisory: this line does not change the exit code. The router does not send this "
              "header at all — it belongs to the front proxy — and a plain-HTTP deployment has nothing "
              "to send it over, so making it a finding would make the PASS line mean something else. "
              "It is reported because the gap was invisible to this tool before #444.")

        print("\n--- who answered: the front end and the router (#445) ---")
        for name in ANSWERED_BY_HEADERS:
            tally = answered[name]
            if not tally:
                print(f"  {_col(name, 7)}  no response in this run carried it")
                continue
            print(f"  {_col(name, 7)}  " + "  ".join(
                f"{value or '(empty)'} x{count}" for value, count in tally.most_common()))
        print("    These are the values the responses carried, not a conclusion. `via:` is what a proxy adds "
              "to a request it forwarded, so a row answered with the front end's `server:` and no `via:` was "
              "written in front of the router and never reached its request log — which is how #445's blank "
              "200s were localised. nginx forwards no `via:` at all, so the two headers are read together.")

        address_rows: list[AddressRow] = []
        address_skip: str | None = None
        if engine_addresses:
            print("\n--- stored engine addresses (#289) ---")
            if not admin_token:
                address_skip = "no admin token supplied"
                print("  SKIPPED: this pass reads GET /admin/api/v1/servers and "
                      "/admin/api/v1/settings, so it needs --admin-token (or "
                      "BUNCHA_AI_ADMIN_TOKEN). A skipped pass is not a pass: nothing here says the "
                      "fleet's engine hosts are where the policy expects them.")
            else:
                address_rows, address_skip = await engine_address_pass(http, admin_token=admin_token)
                if address_skip:
                    print(f"  SKIPPED: {address_skip} — the fleet's engine hosts were not checked.")
                for row in address_rows:
                    print(f"  {_col(row.verdict, 16)}  {_col(row.server_name, 24)}  "
                          f"{_col(row.host, 28)}  {row.detail}")
                allowed = sum(1 for r in address_rows if r.verdict == "allowed")
                print(f"  checked: {len(address_rows)} direct server(s)   allowed from here: {allowed}")

    findings = [r for r in rows if r.finding]
    address_findings = [r for r in address_rows if r.finding]
    # A pass that was *asked for* and could not run is itself a failure to check, not a clean line in
    # the report (#195 comment 5303: a skipped pass must not read as a pass).
    address_missing = engine_addresses and address_skip is not None
    by_verdict: dict[str, int] = {}
    for row in rows:
        by_verdict[row.verdict] = by_verdict.get(row.verdict, 0) + 1

    print("\n--- security summary ---")
    print(f"  requests: {len(rows)}   paths: {len({r.path for r in rows})}")
    print("  verdicts: " + "  ".join(f"{v}={n}" for v, n in sorted(by_verdict.items())))
    print(f"  transport (#444): strict-transport-security={transport_verdict} "
          f"({seen['carried']} of {seen['responses']} responses)")
    print("  answered-by (#445): " + "   ".join(
        f"{name}=" + ("|".join(f"{value}x{count}" for value, count in tally.most_common()) or "-")
        for name, tally in answered.items()))
    by_address: dict[str, int] = {}
    for row in address_rows:
        by_address[row.verdict] = by_address.get(row.verdict, 0) + 1
    if engine_addresses:
        counted = "  ".join(f"{v}={n}" for v, n in sorted(by_address.items()))
        print(f"  engine addresses (#289): {len(address_rows)} direct server(s) checked"
              + (f"   {counted}" if counted else "")
              + (f"   skipped: {address_skip}" if address_skip else ""))
    if findings or address_findings or address_missing:
        print(f"  findings: {len(findings) + len(address_findings)}"
              + ("   address pass: incomplete" if address_missing else ""))
        for row in findings:
            print(f"    {row.method} {row.path} -> {row.status} {row.verdict} [{row.detail}]")
        for row in address_findings:
            print(f"    server #{row.server_id} '{row.server_name}' host {row.host} -> "
                  f"{row.verdict} [{row.detail}]")
        if address_missing and not findings and not address_findings:
            print("  RESULT: FAIL — the address pass you asked for did not run, and a check that did "
                  "not happen is not a pass (#195). Supply --admin-token, or drop --engine-addresses.")
        else:
            print("  RESULT: FAIL — see the rows above; a security pass that finds something is not a "
                  "pass")
        exit_code = 2
    else:
        print("  findings: 0")
        print("  RESULT: PASS — no path served a config file, no envelope disclosed a path. The app-level "
              "guarantee is pinned by tests/test_env_probe_hardening.py (#195)."
              + (" An address pass that was skipped would have said so above; a pass that ran and found "
                 "nothing says the stored hosts answer where the policy permits, as seen from here."
                 if engine_addresses else ""))
        exit_code = 0

    if json_file is not None:
        record = {
            "mode": "secprobe",
            "base_url": base_url,
            "requests": len(rows),
            "verdicts": by_verdict,
            "findings": [
                {"method": r.method, "path": r.path, "status": r.status, "verdict": r.verdict,
                 "detail": r.detail}
                for r in findings
            ],
            "result": "PASS" if exit_code == 0 else "FAIL",
            # Recorded beside the findings, so a run's artifact cannot hide the one hardening gap this
            # mode now looks for: #444's whole finding was that a missing HSTS was invisible here.
            "transport": {
                "header": TRANSPORT_HEADER,
                "verdict": transport_verdict,
                "detail": transport_detail,
                "responses": seen["responses"],
                "carried": seen["carried"],
                "advisory_only": True,
            },
            # #445: the tally of who wrote the responses, kept in the artifact so a later reader can see
            # that a clean-looking 404 came from the router and not from a front end answering for it.
            "answered_by": {name: dict(tally) for name, tally in answered.items()},
        }
        if engine_addresses:
            # Recorded even when the pass was skipped, with the reason, so an artifact cannot look like
            # a clean run of a check that never ran (#195 comment 5303).
            record["engine_addresses"] = {
                "checked": len(address_rows),
                "verdicts": by_address,
                "skipped": address_skip,
                "findings": [
                    {"server_id": r.server_id, "server_name": r.server_name, "host": r.host,
                     "verdict": r.verdict, "detail": r.detail}
                    for r in address_findings
                ],
            }
        json_file.write(json.dumps(record) + "\n")
        json_file.flush()
    return exit_code
