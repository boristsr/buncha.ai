"""#284: plain HTTP to a public engine is badged, never refused.

A `direct` row whose `engine_url` is `http://` to a public address sends the prompt, the answer and,
when the row has an engine key, that key's `Authorization` header unencrypted across the public
internet. That is an acceptable configuration — the router terminates TLS for its own clients, and an
operator may terminate it on the engine's leg too — so the change is a **stored warning**, not a
refusal: the guard's address verdict becomes `Server.insecure_transport`, shown as a badge on the
Servers page, reported on `ServerOut`, and logged once at save as `engine_url_insecure`.

Both exclusions are asserted, because both are what keeps the badge from becoming noise on every
deployment: a `tunnel` row's `engine_url` is dialed by the agent on the engine's own machine (#283),
and a loopback or LAN engine is the normal self-hosted shape.

The verdict is *stored* rather than derived from the URL, so a page render costs no DNS lookup; one
test below asserts that by making resolution explode. The recomputation rules (a URL edit refreshes
the badge, an untouched URL does not) and all four save surfaces are covered, as is the migration's
backfill of rows written before the column existed — which can only classify IP literals, because a
migration must not reach the network.
"""
from __future__ import annotations

import importlib.util
import os
import socket
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from buncha_ai import models
from buncha_ai.main import app
from buncha_ai.proxy import ssrf

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
REPO = Path(__file__).resolve().parents[1]
REVISIONS_DIR = REPO / "packages" / "router" / "alembic" / "versions"

# A routable public address. Nothing is dialed: the tests stub discovery (`_no_probe`), so this is a
# classification input only. `8.8.8.8` is used rather than a TEST-NET address because Python classifies
# the documentation ranges as *private*, and the guard's public tier is exactly its own
# private/loopback tier inverted — so the test has to use an address the guard also calls external.
PUBLIC_HTTP = "http://8.8.8.8:8000/v1"
PUBLIC_HTTPS = "https://8.8.8.8:8000/v1"
LAN_HTTP = "http://10.1.2.3:8000/v1"
LOOPBACK_HTTP = "http://127.0.0.1:59999/v1"


async def _no_probe(server_id: int, *, force_reprobe: bool = False) -> bool:
    """Stand in for discovery: the badge is decided by the guard at save, not by dialing the engine.

    Without this the create's first health check would try to open a socket to a real public address
    and the test's runtime would be a network question.
    """
    return True


@pytest.fixture(autouse=True)
def _no_engine_dials(monkeypatch):
    for module in ("buncha_ai.admin.servers", "buncha_ai.admin.web"):
        monkeypatch.setattr(f"{module}.discover_server", _no_probe)


def _login(client: TestClient) -> None:
    client.get("/login")
    client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )


def _csrf(client: TestClient) -> str:
    """A fresh CSRF cookie for whichever page the next form post comes from."""
    client.get("/servers")
    return client.cookies.get("lr_csrf") or ""


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _create(client: TestClient, *, url: str, mode: str = "direct", **extra) -> dict:
    r = client.post("/admin/api/v1/servers", json={"name": _unique("badge"),
                                                   "connect_mode": mode, "engine_url": url, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _form_create(client: TestClient, *, url: str, mode: str = "direct", name: str | None = None) -> str:
    r = client.post("/servers", data={"csrf_token": _csrf(client), "name": name or _unique("form"),
                                      "connect_mode": mode, "engine_url": url},
                    follow_redirects=False)
    assert r.status_code == 200, r.text  # the handler re-renders the list, it does not redirect
    return r.text


def _form_update(client: TestClient, server_id: int, *, url: str, name: str) -> str:
    r = client.post(f"/servers/{server_id}", data={
        "csrf_token": _csrf(client), "name": name, "engine_url": url, "max_concurrent": "1",
        "node_type": "auto", "share_scope": "owner", "full_settings": "1",
    }, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.text


def _row(client: TestClient, server_id: int) -> dict:
    r = client.get(f"/admin/api/v1/servers/{server_id}")
    assert r.status_code == 200, r.text
    return r.json()


def _by_name(client: TestClient, name: str) -> dict | None:
    return next((s for s in client.get("/admin/api/v1/servers").json() if s["name"] == name), None)


def _stub_dns(monkeypatch, *addresses: str) -> None:
    """Resolve every host to `addresses`, so a name's tier is a stated input rather than DNS luck."""
    def fake(host: str, port: int, *, proto: int = 0) -> list:
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, port))
                for a in addresses]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)


def _insecure_lines(logs: list[dict]) -> list[dict]:
    return [line for line in logs if line["event"] == "engine_url_insecure"]


# --------------------------------------------------------------------------- the guard's verdict
def test_plain_http_to_a_public_address_is_badged():
    assert ssrf.validate_engine_url(PUBLIC_HTTP).insecure_transport is True


def test_https_to_a_public_address_is_not_badged():
    """The badge is about the scheme, not about the address being remote."""
    assert ssrf.validate_engine_url(PUBLIC_HTTPS).insecure_transport is False


def test_a_loopback_or_lan_engine_is_never_badged():
    """The self-hosted shape: the router terminates TLS for its own clients, so its own LAN leg is
    not a warning. Asserted per tier because the guard's public test is that tier inverted."""
    for url in (
        LOOPBACK_HTTP, LAN_HTTP, "http://192.168.1.5:8000/v1", "http://localhost:8000/v1",
        # IPv6 loopback belongs to the policy tier, not the block list (#302): `is_reserved` used to
        # answer True for `::1`, so this shape never reached the badge — it was refused as a target.
        "http://[::1]:8000/v1",
    ):
        assert ssrf.validate_engine_url(url).insecure_transport is False, url


def test_a_hostname_is_classified_by_what_it_resolves_to(monkeypatch):
    """A name is not a tier: the answers are. One public answer is enough, because the transport may
    dial any of them."""
    _stub_dns(monkeypatch, "8.8.8.8")
    assert ssrf.validate_engine_url("http://engine.example.com:8000").insecure_transport is True

    _stub_dns(monkeypatch, "10.0.0.5")
    assert ssrf.validate_engine_url("http://engine.example.com:8000").insecure_transport is False

    _stub_dns(monkeypatch, "10.0.0.5", "8.8.8.8")  # split-horizon: the public answer decides it
    assert ssrf.validate_engine_url("http://engine.example.com:8000").insecure_transport is True

    _stub_dns(monkeypatch, "8.8.8.8")
    assert ssrf.validate_engine_url("https://engine.example.com:8000").insecure_transport is False


def test_the_verdict_is_a_warning_and_never_a_refusal():
    """The whole posture: an exposed row saves, because a deployment that terminates TLS on its own
    leg is legitimate and refusing it would break those operators."""
    assert ssrf.validate_engine_url(PUBLIC_HTTP).public is True  # nothing raised


# --------------------------------------------------------------------------- REST create + read
def test_creating_a_public_http_row_badges_it_and_logs_once():
    with TestClient(app) as c:
        _login(c)
        # Captured after startup: the lifespan runs `configure_logging()`, whose processor chain would
        # otherwise replace the one `capture_logs()` installed (#244's guard logger documents this).
        with capture_logs() as logs:
            created = _create(c, url=PUBLIC_HTTP, upstream_api_key="sk-engine-secret")
            assert created["insecure_transport"] is True
            assert _row(c, created["id"])["insecure_transport"] is True
    lines = _insecure_lines(logs)
    assert len(lines) == 1, "the warning must be a save-time line, not per request"
    assert lines[0]["server"] == created["name"] and lines[0]["host"] == "8.8.8.8"
    assert lines[0]["scheme"] == "http" and lines[0]["carries_engine_key"] is True
    assert "sk-engine-secret" not in str(lines[0])


def test_an_https_or_lan_row_is_not_badged_and_says_nothing():
    with TestClient(app) as c:
        _login(c)
        with capture_logs() as logs:
            assert _create(c, url=PUBLIC_HTTPS)["insecure_transport"] is False
            assert _create(c, url=LAN_HTTP)["insecure_transport"] is False
            assert _create(c, url=LOOPBACK_HTTP)["insecure_transport"] is False
        assert _insecure_lines(logs) == []


def test_a_tunnel_rows_engine_url_is_never_badged():
    """The router dials nothing at a tunnel row's URL — its agent does, on the engine's machine (#283).
    Since #1039 a tunnel row's badge tracks the generated agent command's router URL scheme (ws:// vs
    wss://), not this engine URL: with an https public_url a public-HTTP engine_url is still clean."""
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={"public_url": "https://router.example"}).status_code == 200
        with capture_logs() as logs:
            created = _create(c, url=PUBLIC_HTTP, mode="tunnel")
            assert created["insecure_transport"] is False
            assert _row(c, created["id"])["insecure_transport"] is False
        assert _insecure_lines(logs) == []


def test_the_badge_is_read_only_a_client_cannot_set_or_clear_it():
    """Neither create nor PATCH accepts the field: it is the guard's verdict, not an input."""
    with TestClient(app) as c:
        _login(c)
        created = _create(c, url=LOOPBACK_HTTP, insecure_transport=True)
        assert created["insecure_transport"] is False, "a caller wrote a security verdict"
        patched = c.patch(f"/admin/api/v1/servers/{created['id']}", json={"insecure_transport": True})
        assert patched.status_code == 200, patched.text
        assert patched.json()["insecure_transport"] is False


def test_editing_the_url_refreshes_the_badge_in_both_directions():
    with TestClient(app) as c:
        _login(c)
        created = _create(c, url=PUBLIC_HTTP)
        sid = created["id"]

        to_https = c.patch(f"/admin/api/v1/servers/{sid}", json={"engine_url": PUBLIC_HTTPS})
        assert to_https.status_code == 200, to_https.text
        assert to_https.json()["insecure_transport"] is False, "http → https must clear the badge"
        assert _row(c, sid)["insecure_transport"] is False

        back = c.patch(f"/admin/api/v1/servers/{sid}", json={"engine_url": PUBLIC_HTTP})
        assert back.status_code == 200, back.text
        assert back.json()["insecure_transport"] is True, "https → http must set it again"
        assert _row(c, sid)["insecure_transport"] is True


def test_an_edit_that_does_not_touch_the_url_leaves_the_badge_alone():
    """The verdict needs the resolver, so it is recomputed only when the URL changes (#284's rule
    that a page render, and any other edit, costs no DNS)."""
    with TestClient(app) as c:
        _login(c)
        created = _create(c, url=PUBLIC_HTTP)
        sid = created["id"]
        renamed = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 4})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["insecure_transport"] is True


def test_a_refused_edit_leaves_no_warning_about_an_edit_that_never_landed():
    """The line is about the saved row, so a refusal after the guard ran must not leave a badged
    story in the log."""
    with TestClient(app) as c:
        _login(c)
        with capture_logs() as logs:
            created = _create(c, url=LOOPBACK_HTTP)  # unbadged: nothing to log
            accepted = c.patch(
                f"/admin/api/v1/servers/{created['id']}",
                json={"engine_url": PUBLIC_HTTP, "enabled": True},
            )
            assert accepted.status_code == 200, accepted.text  # the owner's own edit: accepted
            assert _row(c, created["id"])["insecure_transport"] is True
            refused = c.patch(f"/admin/api/v1/servers/{created['id']}",
                              json={"engine_url": "http://169.254.169.254/latest/meta-data/"})
            assert refused.status_code == 422
    # One line for the edit that saved; none for the one the guard refused, even though the guard ran
    # and classified that URL as public before raising.
    assert len(_insecure_lines(logs)) == 1, _insecure_lines(logs)


# --------------------------------------------------------------------------- the page
def test_the_card_and_the_connection_block_both_say_it(monkeypatch):
    with TestClient(app) as c:
        _login(c)
        _create(c, url=PUBLIC_HTTP, upstream_api_key="sk-engine-secret")
        page = c.get("/servers").text
        assert "insecure transport" in page
        # The consequence, not just the label: the tooltip names what travels in the clear.
        assert "travel unencrypted" in page
        assert "engine API key" in page, "the key case must be named when the row has a key"
        # The fix, phrased so it reads the same to the owner and to an admin reading a foreign card
        # (#741): the remedy is named, but not as an order to the one reader who cannot perform it.
        assert "should be registered in tunnel mode" in page


def test_the_badge_is_not_shown_for_a_clean_row():
    with TestClient(app) as c:
        _login(c)
        _create(c, url=PUBLIC_HTTPS)
        assert "insecure transport" not in c.get("/servers").text


def test_showing_the_badge_costs_no_dns_lookup(monkeypatch):
    """The whole point of storing the verdict: once saved, no read resolves anything.

    The save happens before the stub, because resolution is exactly what it pays for; the badge on the
    card and the field on the API are then answered from the column, which is the reason the verdict is
    stored rather than re-derived from the URL string.
    """
    with TestClient(app) as c:
        _login(c)
        created = _create(c, url=PUBLIC_HTTP)
        assert created["insecure_transport"] is True

        def explode(*args, **kwargs):
            raise AssertionError("reading a saved verdict must not resolve the engine host (#284)")

        monkeypatch.setattr(ssrf.socket, "getaddrinfo", explode)
        assert "insecure transport" in c.get("/servers").text
        assert _row(c, created["id"])["insecure_transport"] is True


# --------------------------------------------------------------------------- the SSR form
def test_the_form_badges_a_public_http_row_and_clears_it_on_https():
    with TestClient(app) as c:
        _login(c)
        name = _unique("form")
        _form_create(c, url=PUBLIC_HTTP, name=name)
        row = _by_name(c, name)
        assert row is not None and row["insecure_transport"] is True

        _form_update(c, row["id"], url=PUBLIC_HTTPS, name=name)
        assert _row(c, row["id"])["insecure_transport"] is False

        _form_update(c, row["id"], url=PUBLIC_HTTP, name=name)
        assert _row(c, row["id"])["insecure_transport"] is True


def test_the_form_does_not_badge_a_tunnel_rows_engine_url():
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={"public_url": "https://router.example"}).status_code == 200
        name = _unique("formtun")
        _form_create(c, url=PUBLIC_HTTP, mode="tunnel", name=name)
        row = _by_name(c, name)
        assert row is not None and row["insecure_transport"] is False
        _form_update(c, row["id"], url=PUBLIC_HTTPS, name=name)
        assert _row(c, row["id"])["insecure_transport"] is False


# --------------------------------------------------------------------------- bulk config import
def test_an_imported_fleet_carries_the_same_badge():
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={"public_url": "https://router.example"}).status_code == 200
        public, lan, tunnel = _unique("imp"), _unique("implan"), _unique("imptun")
        r = c.post("/admin/api/v1/config", json={"servers": [
            {"name": public, "connect_mode": "direct", "engine_url": PUBLIC_HTTP},
            {"name": lan, "connect_mode": "direct", "engine_url": LAN_HTTP},
            {"name": tunnel, "connect_mode": "tunnel", "engine_url": PUBLIC_HTTP},
        ]})
        assert r.status_code == 200, r.text
        assert r.json()["servers_created"] == 3
        assert _by_name(c, public)["insecure_transport"] is True
        assert _by_name(c, lan)["insecure_transport"] is False
        assert _by_name(c, tunnel)["insecure_transport"] is False


def test_an_import_that_re_points_a_server_refreshes_the_badge():
    with TestClient(app) as c:
        _login(c)
        name = _unique("impmove")
        c.post("/admin/api/v1/config", json={"servers": [
            {"name": name, "connect_mode": "direct", "engine_url": PUBLIC_HTTP}]})
        row = _by_name(c, name)
        assert row["insecure_transport"] is True

        c.post("/admin/api/v1/config", json={"servers": [
            {"name": name, "connect_mode": "direct", "engine_url": PUBLIC_HTTPS}]})
        assert _row(c, row["id"])["insecure_transport"] is False

        c.post("/admin/api/v1/config", json={"servers": [
            {"name": name, "connect_mode": "direct", "engine_url": LAN_HTTP}]})
        assert _row(c, row["id"])["insecure_transport"] is False


# --------------------------------------------------------------------------- the migration's backfill
def _load_backfill():
    """The revision's own classifier, loaded from the file (alembic revisions are not importable)."""
    path = REVISIONS_DIR / "a4c8e2f7d1b5_insecure_transport_badge.py"
    spec = importlib.util.spec_from_file_location("rev_insecure_transport", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._plain_http_to_public_literal


def test_the_backfill_badges_literal_public_hosts_only():
    """Rows written before the column existed are classified without DNS, which means IP literals
    only: a host written as a name is badged by its next save, because a migration must not resolve."""
    backfill = _load_backfill()
    assert backfill(PUBLIC_HTTP) is True
    assert backfill("http://8.8.8.8") is True
    assert backfill(PUBLIC_HTTPS) is False
    assert backfill(LAN_HTTP) is False
    assert backfill(LOOPBACK_HTTP) is False
    assert backfill("http://169.254.169.254/latest/meta-data/") is False  # never storable anyway
    assert backfill("http://engine.example.com:8000") is False  # needs DNS → not this migration's job
    assert backfill("ftp://8.8.8.8") is False
    assert backfill("") is False


def test_the_revision_extends_the_head_and_is_additive():
    source = (REVISIONS_DIR / "a4c8e2f7d1b5_insecure_transport_badge.py").read_text()
    assert "down_revision = 'fa7b2c9e4d15'" in source  # #288's revision
    assert "server_default='0'" in source  # existing rows start unbadged, then backfilled
    assert "connect_mode = 'direct'" in source  # tunnel rows are out of scope
    assert "deleted_at IS NULL" in source  # tombstones have no engine URL left to classify
    # #257 converted every revision to the guarded helpers, so the drop is spelled with its table
    # and the presence check; what the assertion still owes is that the downgrade removes the column.
    assert "add_column_if_missing('server'" in source
    assert "drop_column_if_present('server', 'insecure_transport')" in source


def test_the_column_defaults_to_unbadged():
    """A row written without the guard (a direct database insert, which the guard docs say is outside
    its reach) starts clean rather than warning about something nobody classified."""
    column = models.SQLModel.metadata.tables["server"].columns["insecure_transport"]
    assert column.nullable is False
    assert column.default is not None and column.default.arg is False


# --------------------------------------------------------------------------- what the docs promise
def test_the_documented_rules_match_the_code():
    """`docs/security.md` §6 and §10 and `docs/admin-api.md` state this posture to operators: a
    warning, never a refusal, with both exclusions named (#109's doc-currency rule)."""
    security = (REPO / "docs" / "security.md").read_text()
    section = " ".join(security.split("## 6. SSRF guard")[1].split("## 7.")[0].split())
    for promise in (
        "badged, not refused",
        "stores `insecure_transport = true`",
        "A **tunnel** row is not badged from `engine_url`",
        "tracks whether the generated agent command dials `ws://` rather than `wss://`",
        "**loopback or LAN** engine is never badged",
        "engine_url_insecure",
        "recomputed on every save that re-validates `engine_url`",
        "backfilled where the host is a literal public address",
    ):
        assert promise in section, promise

    assert "insecure_transport" in " ".join(
        security.split("## 10. Transport security")[1].split("## 11.")[0].split())

    api = (REPO / "docs" / "admin-api.md").read_text()
    assert '"insecure_transport": false' in api  # the response shape an agent reads
    assert "insecure_transport: true" in api  # §4.2, where direct mode is explained
    url_row = next(line for line in api.splitlines() if line.startswith("| `engine_url` |"))
    assert "#284" in url_row and "badged" in url_row
