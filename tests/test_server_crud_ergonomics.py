"""#61: server CRUD ergonomics — `enabled` on create + a confirm-routable signal.

Two agent-facing gaps closed:
- `ServerCreate` now accepts `enabled`, so a server can be registered already disabled.
- Every server response carries `model_count` and `routable`, so an agent can confirm a
  server is actually serving (enabled + live + has discovered models) instead of guessing.

#934 added the third field this file pins, and it is here rather than in a file of its own because it is
the same rule read one level down: `routable` is a conjunction of five facts, and a row that reported only
the conjunction could say `status: online`, `online: true`, `model_count: 1`, `routable: false` about a
machine whose switch had been off for a month. `routable_reason` names the first failing half, and it is
produced by the same call that decides `routable` — which is what the 48-shape invariant at the end of the
unit section is for. The eligibility gate behind four of those six codes is `proxy/eligibility.py`, and one
of the tests pins that its `_is_live` and `liveness_reason` are one rule and not two.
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


# ------------------------------------------------------------------ the reason beside the signal (#934)
def test_routable_reason_names_the_half_that_is_false(monkeypatch):
    """One code per failing half, so a row never says only "no" (#934).

    #934 measured the cost of the field this adds: the busiest box on a live fleet read `status: online`,
    `online: true`, `model_count: 1`, `routable: false`, `guard_reason: null`, and the reading available to
    the operator was "the tunnel is dead". Its switch had been off since 2026-11-24. Each case below is one
    of the five facts, with every *other* fact true, so the reason can only have come from that half.
    """
    monkeypatch.setattr(srv.registry, "is_online", lambda sid: sid == 1)

    def out(s: Server, n: int = 3, active: bool = True):
        return srv._to_out(s, n, owner_active=active, route_matrix=NEVER_PROBED)

    tun = _mk(1, ConnectMode.tunnel, ServerStatus.online)
    assert out(tun).routable_reason is None  # the control: a row that routes says nothing

    assert out(_mk(2, ConnectMode.tunnel, ServerStatus.online)).routable_reason == "link_down"
    assert out(_mk(1, ConnectMode.tunnel, ServerStatus.degraded)).routable_reason == "degraded"
    assert out(_mk(3, ConnectMode.direct, ServerStatus.degraded), 1).routable_reason == "degraded"
    assert out(_mk(1, ConnectMode.tunnel, ServerStatus.online, enabled=False)).routable_reason == "disabled"
    assert out(_mk(1, ConnectMode.tunnel, ServerStatus.online), 0).routable_reason == "no_available_model"
    assert out(_mk(1, ConnectMode.tunnel, ServerStatus.online, deleted=True)).routable_reason == "deleted"
    assert out(tun, active=False).routable_reason == "owner_parked"

    # Direct rows are not link-gated (#556), so `offline` is not a reason there — the models are.
    assert out(_mk(3, ConnectMode.direct, ServerStatus.offline), 1).routable_reason is None


def test_routable_reason_is_the_first_fault_in_the_order_routing_declines(monkeypatch):
    """Several faults at once still report one code, and it is the first one routing would hit (#934).

    Order matters because the field answers "what do I do first". A tombstoned, disabled, model-less row of
    a parked owner reports the tombstone; clear it and it reports the account; clear that and it reports the
    switch. This is the order `proxy/eligibility.py::liveness_reason` checks its gates in, plus the row's
    own two halves around it.
    """
    monkeypatch.setattr(srv.registry, "is_online", lambda sid: False)

    def out(s: Server, n: int = 3, active: bool = True):
        return srv._to_out(s, n, owner_active=active, route_matrix=NEVER_PROBED)

    everything = _mk(9, ConnectMode.tunnel, ServerStatus.degraded, enabled=False, deleted=True)
    assert out(everything, 0, active=False).routable_reason == "deleted"
    everything.deleted_at = None
    assert out(everything, 0, active=False).routable_reason == "owner_parked"
    assert out(everything, 0, active=True).routable_reason == "disabled"
    everything.enabled = True
    assert out(everything, 0, active=True).routable_reason == "degraded"
    everything.status = ServerStatus.online
    assert out(everything, 0, active=True).routable_reason == "link_down"
    # ...and only once the wire is back does the model count get to be the answer.
    monkeypatch.setattr(srv.registry, "is_online", lambda sid: sid == 9)
    assert out(everything, 0, active=True).routable_reason == "no_available_model"
    assert out(everything, 1, active=True).routable_reason is None


def test_routable_is_the_reason_read_as_a_boolean(monkeypatch):
    """The signal and its explanation are one call, so they cannot disagree (#934).

    `routable` used to be a second expression beside the row's other fields, and a reader who disagreed with
    it had nothing to check it against. These are the same shapes as `test_routable_rule`, asserted as the
    invariant instead of as twelve literals: `routable` is true exactly where `routable_reason` is None.
    """
    monkeypatch.setattr(srv.registry, "is_online", lambda sid: sid == 1)
    for mode in (ConnectMode.tunnel, ConnectMode.direct):
        for status in (ServerStatus.online, ServerStatus.offline, ServerStatus.degraded):
            for enabled in (True, False):
                for deleted in (True, False):
                    for models in (0, 3):
                        for active in (True, False):
                            row = srv._to_out(_mk(1, mode, status, enabled=enabled, deleted=deleted),
                                              models, owner_active=active, route_matrix=NEVER_PROBED)
                            assert row.routable is (row.routable_reason is None), (
                                mode, status, enabled, deleted, models, active, row.routable_reason
                            )


def test_liveness_reason_and_the_eligibility_gate_are_one_rule(monkeypatch):
    """#934 moved `_is_live` behind `liveness_reason` rather than writing a second copy of the gate.

    Pinned directly, because the whole value of the row's reason is that it is the same code that excluded
    the machine from routing: a reason computed beside the gate would be a third definition of liveness,
    which is the failure `auth/account_state.py` warns about in as many words.
    """
    from buncha_ai.proxy import eligibility

    monkeypatch.setattr(eligibility.registry, "is_online", lambda sid: sid == 1)
    for mode in (ConnectMode.tunnel, ConnectMode.direct):
        for status in (ServerStatus.online, ServerStatus.offline, ServerStatus.degraded):
            for enabled in (True, False):
                for active in (True, False):
                    server = _mk(1, mode, status, enabled=enabled)
                    reason = eligibility.liveness_reason(server, owner_active=active)
                    assert eligibility._is_live(server, owner_active=active) is (reason is None)
                    if reason is not None:
                        # Every gate names itself; none of them says just "offline" (#934's point, which is
                        # why the row's vocabulary is finer than the admission note's collapsed one).
                        assert reason in {"owner_parked", "disabled", "degraded", "link_down"}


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
        # #934: the reason travels on the write response and on the read, so an agent that never polled
        # `GET /servers/{id}` still learns which half it created.
        assert body["routable_reason"] == "disabled"

        g = c.get(f"/admin/api/v1/servers/{body['id']}")
        assert g.status_code == 200
        assert g.json()["enabled"] is False
        assert g.json()["routable"] is False
        assert g.json()["routable_reason"] == "disabled"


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
        assert body["routable_reason"] == "no_available_model"

        # Enabling/disabling is reflected in the confirm signal.
        off = c.post(f"/admin/api/v1/servers/{body['id']}/disable")
        assert off.json()["enabled"] is False and off.json()["routable"] is False
        assert off.json()["routable_reason"] == "disabled"  # the switch, not the missing models
        on = c.post(f"/admin/api/v1/servers/{body['id']}/enable")
        assert on.json()["enabled"] is True and on.json()["routable"] is False  # still 0 models
        assert on.json()["routable_reason"] == "no_available_model"


def test_tunnel_create_defaults_enabled_and_reports_shown_once_secrets():
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/servers", json={"name": "tun-stage", "connect_mode": "tunnel"})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["enabled"] is True
        assert body["online"] is False and body["routable"] is False  # agent not connected yet
        # #934: the reason distinguishes this from the row above. Both read `routable: false` with an
        # enabled row and a live account; only one of them is waiting for an agent to dial in.
        assert body["routable_reason"] == "link_down"
        assert body["tunnel_token"] and body["docker_command"]


def test_list_reports_model_count_field():
    with TestClient(app) as c:
        _login(c)
        c.post("/admin/api/v1/servers", json={"name": "listed", "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        r = c.get("/admin/api/v1/servers", params={"deleted": "active"})
        assert r.status_code == 200
        row = next(s for s in r.json() if s["name"] == "listed")
        assert "model_count" in row and "routable" in row
        # #934: the list view is the one an operator reads first, so the reason travels there too —
        # `GET /servers` builds its rows through the same `_to_out`.
        assert row["routable_reason"] == "no_available_model"
