"""#61: server CRUD ergonomics — `enabled` on create + a confirm-routable signal.

Two agent-facing gaps closed:
- `ServerCreate` now accepts `enabled`, so a server can be registered already disabled.
- Every server response carries `model_count` and `routable`, so an agent can confirm a
  server is actually serving (enabled + live + has discovered models) instead of guessing.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

import buncha_ai.admin.servers as srv
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerStatus, utcnow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
# Unused port: direct discovery probes it and fails fast, so a fresh direct server has 0 models.
DEAD_ENGINE = "http://127.0.0.1:59999"
# #332: `_to_out` takes the matrix document as a required argument, because a caller that never loaded the
# verdict rows would otherwise report a probed engine as never probed. These tests are about the routable
# rule, so every row here is the never-probed document — `{}` is what a server with no verdict rows reads
# as (#239's rule), and the matrix itself is asserted in `tests/test_route_matrix.py`.
NEVER_PROBED = "{}"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


# --------------------------------------------------------------------------- routable rule (unit)
def _mk(server_id: int, mode: ConnectMode, status: ServerStatus, *, enabled: bool = True, deleted: bool = False) -> Server:
    server = Server(
        id=server_id, owner_id=1, name=f"s{server_id}", connect_mode=mode,
        engine_url="http://engine.invalid", status=status, enabled=enabled,
    )
    if deleted:
        server.deleted_at = utcnow()
    return server


def test_routable_rule(monkeypatch):
    # Only server id 1 has a live tunnel connection.
    monkeypatch.setattr(srv.registry, "is_online", lambda sid: sid == 1)

    # Tunnel: live only with an online agent connection.
    assert srv._to_out(_mk(1, ConnectMode.tunnel, ServerStatus.online), 3,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is True
    assert srv._to_out(_mk(2, ConnectMode.tunnel, ServerStatus.online), 3,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is False  # no connection

    # #556: and not with a connected agent either, once the health loop has marked the row degraded.
    # That is the engine-dead-inside-a-live-tunnel shape the health cycle probes for (#121), and the
    # badge was already saying "unreachable" while the router kept dispatching to the machine.
    assert srv._to_out(_mk(1, ConnectMode.tunnel, ServerStatus.degraded), 3,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is False

    # Direct: live unless degraded (no tunnel connection involved).
    assert srv._to_out(_mk(3, ConnectMode.direct, ServerStatus.online), 1,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is True
    assert srv._to_out(_mk(3, ConnectMode.direct, ServerStatus.offline), 1,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is True  # direct is live unless degraded
    assert srv._to_out(_mk(3, ConnectMode.direct, ServerStatus.degraded), 1,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is False

    # Disabled, model-less, or tombstoned servers are never routable.
    assert srv._to_out(_mk(1, ConnectMode.tunnel, ServerStatus.online, enabled=False), 3,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is False
    assert srv._to_out(_mk(1, ConnectMode.tunnel, ServerStatus.online), 0,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is False
    assert srv._to_out(_mk(1, ConnectMode.tunnel, ServerStatus.online, deleted=True), 3,
                       owner_active=True, route_matrix=NEVER_PROBED).routable is False

    # #292: a parked owner is the reason a row that reads enabled, online and modelled serves nothing.
    # `owner_active` is a required argument precisely so this cannot default to a yes.
    assert srv._to_out(_mk(1, ConnectMode.tunnel, ServerStatus.online), 3,
                       owner_active=False, route_matrix=NEVER_PROBED).routable is False
    assert srv._to_out(_mk(3, ConnectMode.direct, ServerStatus.online), 1,
                       owner_active=False, route_matrix=NEVER_PROBED).routable is False


# --------------------------------------------------------------------------- REST surface
def test_create_accepts_enabled_false_and_reports_not_routable():
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": "stage-off", "connect_mode": "direct", "engine_url": DEAD_ENGINE, "enabled": False},
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["enabled"] is False
        assert body["model_count"] == 0
        assert body["routable"] is False

        g = c.get(f"/admin/api/v1/servers/{body['id']}")
        assert g.status_code == 200
        assert g.json()["enabled"] is False
        assert g.json()["routable"] is False


def test_create_defaults_enabled_true_but_modelless_direct_is_not_routable():
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": "stage-on", "connect_mode": "direct", "engine_url": DEAD_ENGINE},
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["enabled"] is True  # default
        assert body["model_count"] == 0  # dead engine discovered nothing
        assert body["routable"] is False  # live but no models yet

        # Enabling/disabling is reflected in the confirm signal.
        off = c.post(f"/admin/api/v1/servers/{body['id']}/disable")
        assert off.json()["enabled"] is False and off.json()["routable"] is False
        on = c.post(f"/admin/api/v1/servers/{body['id']}/enable")
        assert on.json()["enabled"] is True and on.json()["routable"] is False  # still 0 models


def test_tunnel_create_defaults_enabled_and_reports_shown_once_secrets():
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/servers", json={"name": "tun-stage", "connect_mode": "tunnel"})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["enabled"] is True
        assert body["online"] is False and body["routable"] is False  # agent not connected yet
        assert body["tunnel_token"] and body["docker_command"]


def test_list_reports_model_count_field():
    with TestClient(app) as c:
        _login(c)
        c.post("/admin/api/v1/servers", json={"name": "listed", "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        r = c.get("/admin/api/v1/servers", params={"deleted": "active"})
        assert r.status_code == 200
        row = next(s for s in r.json() if s["name"] == "listed")
        assert "model_count" in row and "routable" in row
