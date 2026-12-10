"""#328: an accepted server edit re-tests the engine, the same way *Refresh models* does.

The rule the maintainer stated is not "re-check the fields you know about" but "a configuration
change means the server might have changed in some unexpected way, so retest it", and the retest
already exists: the forced re-probe `POST /servers/{id}/refresh` runs. What was missing is the
condition that triggers it. Before #328 only two edits asked the engine anything — an engine URL
change and a #139 nested-router flip — so an operator who put a key on a keyless server, moved
`max_concurrent`, switched #99 availability, or switched a machine back on kept a route matrix and a
model list gathered from a question that no longer describes the row.

Everything here is about that condition and nothing else:

* **which edits ask** — engine URL, engine key (set, replaced, cleared), `max_concurrent`,
  `single_model_mode`, #99 mode and its model set, the nested gate, and enabling a server;
* **which edits do not** — a display label, a share grant, and any save whose values are exactly
  what the row already held, which is what an ordinary Settings-page Save and a read-modify-write
  REST round trip both are. The comparison is against the pre-write snapshot for that reason:
  `upstream_api_key` in the payload is not the same statement as `upstream_api_key` *changed*;
* **the same path on both surfaces** — the REST PATCH, the web settings form and the enable switch
  all call `discover_server(..., force_reprobe=True)`, and the MCP tool reaches the REST one;
* **what gates a probe is reachability, not `connect_mode`** (#636) — a tunnel engine is asked from
  a save while its agent is connected, because the probe travels the tunnel the *Refresh models*
  button already uses, and nothing is dialled while the agent is away because nobody is there to
  answer. The enable switch keeps asking nothing of a tunnel row: its agent's cycles keep the rows
  fresh while it is disabled (#245), so the switch has nothing left to learn;
* **answers are re-asked, never written from the form** (#239): a save that re-probes replaces the
  matrix from the origin's replies, and `protocols` still has no writer but discovery.
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time
import uuid
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.testclient import TestClient

from buncha_ai.admin import servers as servers_api
from buncha_ai.admin import web as web_pages
from buncha_ai.main import app
from buncha_ai.proxy.route_matrix import ROUTES, SUPPORTED, UNMEASURED
from buncha_ai.tunnel.registry import TunnelConnection, registry

ADMIN_USER = "admin"
ADMIN_PASS = "admin-pass-123"
CONTROL_BODY = "no such route"
ENGINE_KEY = "sk-engine-secret-1"

# The battery's own route paths, so "the battery ran again" is measured as requests to the engine
# rather than as a flag on the row.
ROUTE_PATHS = {r.path for r in ROUTES}


# --------------------------------------------------------------------------- mock origin
def _origin(*, require_key: bool) -> tuple[FastAPI, dict[str, int]]:
    """An engine that answers differently with and without the credential (#319's shape).

    Keyless, every routed surface answers 401 — which the matrix rules call `unmeasured`, not a
    refusal, precisely because a keyed origin would answer differently. Keyed, each surface replies
    with its own validation sentence, the conclusive `supported`. So a key-only edit is a case where
    the correct answers genuinely change, and the test can watch them change.

    Returns the app and a counter of POSTs to routed paths only: the fingerprint's `GET /v1/models`
    and the battery's OPTIONS are not the thing being counted.
    """
    posts = {
        r.path: (400, f"missing required field: {r.required_field}")
        for r in ROUTES
        if r.path != "/v1/audio/transcriptions"
    }
    posts["/v1/audio/transcriptions"] = (415, "expected multipart/form-data with a file part")
    calls: dict[str, int] = {}
    app_ = FastAPI()

    @app_.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": "demo-model", "object": "model", "owned_by": "one"}]}

    @app_.api_route("/{path:path}", methods=["GET", "POST", "OPTIONS"], response_model=None)
    async def catch_all(request: Request, path: str):
        full = f"/{path}"
        if request.method == "POST" and full in posts:
            calls[full] = calls.get(full, 0) + 1
        if require_key and not (
            request.headers.get("authorization") or request.headers.get("x-api-key")
        ):
            return JSONResponse(status_code=401, content={"error": {"message": "API key required"}})
        if request.method == "OPTIONS":
            return JSONResponse(status_code=405, content={})
        status, text = posts.get(full, (404, CONTROL_BODY))
        return PlainTextResponse(text, status_code=status)

    return app_, calls


def _serve_thread(origin: FastAPI) -> tuple[int, uvicorn.Server]:
    """Serve the mock engine on a daemon thread.

    The admin surfaces here are driven by a synchronous `TestClient`, which owns its own event
    loop, so the engine cannot be started as a task in the caller's loop — the same reason #139's
    tests put their upstream on a thread.
    """
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(origin, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(200):
        if server.started:
            return port, server
        time.sleep(0.05)
    raise RuntimeError(f"mock engine on port {port} failed to start")


# --------------------------------------------------------------------------- scaffolding
def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient, path: str = "/servers") -> str:
    client.get(path)
    return client.cookies.get("lr_csrf") or ""


class ProbeRecorder:
    """Stands in for `discover_server` on both admin surfaces and records what each save asked.

    Asserting the call is how this file separates "the save re-probed" from "the row looks
    different": the probe's own effects are #197's contract, and here they would only make a
    no-probe assertion depend on a mock engine's answers.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[int, bool]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake(server_id: int, *, force_reprobe: bool = False) -> bool:
            self.calls.append((server_id, force_reprobe))
            return True

        monkeypatch.setattr(servers_api, "discover_server", fake)
        monkeypatch.setattr(web_pages, "discover_server", fake)

    def forced_for(self, server_id: int) -> int:
        return sum(1 for sid, forced in self.calls if sid == server_id and forced)

    def any_for(self, server_id: int) -> int:
        return sum(1 for sid, _ in self.calls if sid == server_id)


def _create(client: TestClient, engine_url: str, *, mode: str = "direct", **extra: Any) -> int:
    payload = {"name": f"reprobe-{uuid.uuid4().hex[:8]}", "connect_mode": mode,
               "engine_url": engine_url, "max_concurrent": 2}
    payload.update(extra)
    r = client.post("/admin/api/v1/servers", json=payload)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _form(client: TestClient, server_id: int, engine_url: str, **extra: Any) -> None:
    """The settings form's full contract (replace semantics), posted with whatever `extra` names."""
    data: dict[str, Any] = {"name": _name(client, server_id), "engine_url": engine_url,
                            "max_concurrent": 2, "node_type": "auto", "share_scope": "owner",
                            "csrf_token": _csrf(client)}
    data.update(extra)
    r = client.post(f"/servers/{server_id}", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text


def _name(client: TestClient, server_id: int) -> str:
    return client.get(f"/admin/api/v1/servers/{server_id}").json()["name"]


def _switch(client: TestClient, server_id: int, want: str) -> None:
    r = client.post(f"/servers/{server_id}/enabled",
                    data={"enabled": want, "csrf_token": _csrf(client)}, follow_redirects=False)
    assert r.status_code == 303, r.text


# --------------------------------------------------------------------------- which edits ask
def test_a_key_only_edit_re_runs_the_battery_and_rewrites_the_matrix(monkeypatch):
    """#328's sharpest case, measured on the engine's replies rather than on a flag.

    The create's probe is keyless, so the origin's 401s leave every route `unmeasured` and the
    matrix says it was gathered without a credential. Putting the key on afterwards is a change
    only the engine can answer (#319's decision makes a keyless verdict actionable), so the save
    must re-run the battery — and the stored answers, and its `authenticated` flag, must move.
    Clearing the key is the same event in the other direction.
    """
    origin, calls = _origin(require_key=True)
    port, engine = _serve_thread(origin)
    try:
        with TestClient(app) as c:
            _login(c)
            sid = _create(c, f"http://127.0.0.1:{port}")
            body = c.get(f"/admin/api/v1/servers/{sid}").json()
            assert body["route_matrix_authenticated"] is False, body["route_matrix"]
            assert body["route_matrix"]["embeddings"] == UNMEASURED, body["route_matrix"]
            # `/v1/audio/speech` is a path only the battery asks about — the #192 capability probe
            # reaches `/v1/embeddings` too, so counting that one would mix two probes into one
            # number. What is asserted is that the battery ran again, once, per save.
            speech = "/v1/audio/speech"
            asked_once = calls[speech]
            assert asked_once == 1, calls

            keyed = c.patch(f"/admin/api/v1/servers/{sid}", json={"upstream_api_key": ENGINE_KEY})
            assert keyed.status_code == 200, keyed.text
            after = keyed.json()
            assert after["route_matrix_authenticated"] is True, "the battery ran keyed this time"
            assert after["route_matrix"]["embeddings"] == SUPPORTED, after["route_matrix"]
            assert calls[speech] == asked_once + 1, "and the engine was asked again"

            cleared = c.patch(f"/admin/api/v1/servers/{sid}", json={"upstream_api_key": ""})
            assert cleared.json()["route_matrix_authenticated"] is False
            assert cleared.json()["route_matrix"]["embeddings"] == UNMEASURED
            assert calls[speech] == asked_once + 2
    finally:
        engine.should_exit = True
        time.sleep(0.4)


@pytest.mark.parametrize("edit", [
    {"max_concurrent": 3},
    {"single_model_mode": True},
    {"allow_nested_router": True},
    {"model_access_mode": "allowlist", "model_selection": ["demo-model"]},
    {"enabled": False},
])
def test_each_answer_field_moves_the_probe_on_the_rest_patch(monkeypatch, edit: dict[str, Any]):
    """The field set from the ticket, asserted one edit at a time.

    `enabled` is in the list because a disable is followed by an enable in the same test: the
    enable is the direction that asks (nothing routes to a disabled engine), so a save cannot
    spend #328's engine time on the way off.
    """
    recorder = ProbeRecorder()
    recorder.install(monkeypatch)
    with TestClient(app) as c:
        _login(c)
        sid = _create(c, "http://127.0.0.1:59997/")
        recorder.calls.clear()

        r = c.patch(f"/admin/api/v1/servers/{sid}", json=edit)
        assert r.status_code == 200, r.text
        if "enabled" in edit:
            assert recorder.forced_for(sid) == 0, "taking a server out of rotation asks nothing"
            r = c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": True})
            assert r.status_code == 200, r.text
        assert recorder.forced_for(sid) == 1, f"{edit} must re-probe with the forced path"


def test_a_save_that_changes_nothing_probes_nothing(monkeypatch):
    """An ordinary Save is not an edit, on either surface (#259's echoed-field precedent).

    The settings form posts every control and a read-modify-write REST payload names every field,
    so both re-submit values that already match the row. If the trigger were "a field was sent",
    every card on the Servers page would re-fingerprint nine routes and, on a single-model-mode
    machine, move what is resident — which is the cost #328 states and refuses to spend silently.
    """
    recorder = ProbeRecorder()
    recorder.install(monkeypatch)
    url = "http://127.0.0.1:59998/"
    with TestClient(app) as c:
        _login(c)
        sid = _create(c, url)
        recorder.calls.clear()

        # REST: the whole document back, unchanged, including the credential it cannot echo.
        doc = c.get(f"/admin/api/v1/servers/{sid}").json()
        echo = {key: doc[key] for key in (
            "name", "engine_url", "max_concurrent", "node_type", "share_scope", "enabled",
            "model_access_mode", "single_model_mode", "allow_nested_router")}
        assert c.patch(f"/admin/api/v1/servers/{sid}", json=echo).status_code == 200
        assert recorder.calls == [], "an echoed document must not dial the engine"

        # A model set is a set: storing it, then resubmitting the same members in another order,
        # is one edit and then no edit at all.
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={
            "model_access_mode": "allowlist",
            "model_selection": ["demo-model", "second-model"]}).status_code == 200
        assert recorder.forced_for(sid) == 1, recorder.calls
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={
            "model_access_mode": "allowlist",
            "model_selection": ["second-model", "demo-model"]}).status_code == 200
        assert recorder.forced_for(sid) == 1, "the same members in another order are not a change"

        # The label: decoration, and the ticket's own example of an edit that must not ask.
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"display_name": "Renamed"}).status_code == 200
        assert recorder.forced_for(sid) == 1, "a relabelling never changes what the engine can answer"

        # Sharing is attributional too (#141's rule is about access, not about the engine).
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={
            "share_scope": "all", "share_user_ids": []}).status_code == 200
        assert recorder.forced_for(sid) == 1, recorder.calls

        # The web form: every control posted, the same values as the row already holds. The form's
        # allowlist select and its checkboxes are what hold the selection, so the form has to post
        # it back to be a no-op.
        _form(c, sid, url, max_concurrent="2", model_access_mode="allowlist",
              model_selected=["demo-model", "second-model"], display_name="Renamed")
        assert recorder.forced_for(sid) == 1, recorder.calls


def test_the_web_form_and_the_rest_patch_reuse_the_forced_path(monkeypatch):
    """One condition, both surfaces (#328 scope 2) — and the MCP tool needs no own change."""
    recorder = ProbeRecorder()
    recorder.install(monkeypatch)
    url = "http://127.0.0.1:59996/"
    with TestClient(app) as c:
        _login(c)
        sid = _create(c, url)
        recorder.calls.clear()

        _form(c, sid, url, max_concurrent="4")
        assert recorder.forced_for(sid) == 1, recorder.calls

        _form(c, sid, url, max_concurrent="4", upstream_api_key=ENGINE_KEY)
        assert recorder.forced_for(sid) == 2, "a key typed into the box is an edit"

        _form(c, sid, url, max_concurrent="4", clear_engine_key="1")
        assert recorder.forced_for(sid) == 3, "and clearing it with the checkbox is one too"

        # A blank key box with no clear checkbox leaves the stored key alone (#243 A), so it is not
        # an edit either — otherwise saving any other field would re-probe and wipe the answers.
        _form(c, sid, url, max_concurrent="4", display_name="Label only")
        assert recorder.forced_for(sid) == 3, recorder.calls


def test_enabling_a_server_re_probes_and_disabling_it_does_not(monkeypatch):
    """The card's switch is an edit surface too (#33, #194).

    A row that sat disabled got no fresh answer while it was off, so putting it back in rotation is
    exactly when the operator wants its models and routes re-asked. The off direction is not a
    question for the engine.
    """
    recorder = ProbeRecorder()
    recorder.install(monkeypatch)
    with TestClient(app) as c:
        _login(c)
        sid = _create(c, "http://127.0.0.1:59995/")
        recorder.calls.clear()

        _switch(c, sid, "false")
        assert recorder.forced_for(sid) == 0, recorder.calls

        _switch(c, sid, "true")
        assert recorder.forced_for(sid) == 1, recorder.calls

        _switch(c, sid, "true")  # already enabled: a second switch press changes nothing
        assert recorder.forced_for(sid) == 1, recorder.calls


class _StubAgent:
    """The socket half of a connected tunnel agent: present and open, never sent on.

    `registry.is_online` asks only that a connection is registered and not closed, and the probe
    itself is recorded by `ProbeRecorder` rather than run, so this is the whole rig #636's
    reachability gate needs to tell a live host from an absent one.
    """

    async def send_json(self, msg: dict) -> None:  # pragma: no cover - nothing is sent here
        pass

    async def close(self, code: int = 1000, reason: str = "") -> None:  # pragma: no cover
        pass


def _connect_agent(server_id: int) -> TunnelConnection:
    conn = TunnelConnection(_StubAgent(), server_id=server_id)
    asyncio.run(registry.register(conn))
    return conn


def test_a_tunnel_save_re_probes_while_its_agent_is_connected(monkeypatch):
    """#636: a tunnel engine behind a connected agent is asked, exactly as a direct one is.

    #328's carve-out read "the router does not dial this machine" as "nobody can be asked", and the
    two are not the same: while the agent holds the socket, a probe travels the same route the
    *Refresh models* button already travels on that card. The cost of the misreading was live — a
    model loaded on a tunnel host, the row saved, a virtual profile pointed at it, and every request
    still landing on the old cached id until the operator pressed the button by hand.
    """
    recorder = ProbeRecorder()
    recorder.install(monkeypatch)
    with TestClient(app) as c:
        _login(c)
        sid = _create(c, "http://127.0.0.1:59994/", mode="tunnel")
        conn = _connect_agent(sid)
        try:
            recorder.calls.clear()

            assert c.patch(f"/admin/api/v1/servers/{sid}", json={
                "upstream_api_key": ENGINE_KEY, "max_concurrent": 5}).status_code == 200
            assert recorder.forced_for(sid) == 1, recorder.calls

            _form(c, sid, "http://127.0.0.1:59994/", max_concurrent="6")
            assert recorder.forced_for(sid) == 2, recorder.calls

            # The switch is the one save that still asks nothing of a tunnel row (#245): its agent's
            # cycles keep the model rows current while the row is off, so an enable learns nothing.
            _switch(c, sid, "false")
            _switch(c, sid, "true")
            assert recorder.forced_for(sid) == 2, recorder.calls
        finally:
            registry.unregister(sid, conn)


def test_a_tunnel_save_asks_nothing_while_its_agent_is_offline(monkeypatch):
    """The half of #328's carve-out that #636 leaves standing: nobody is away to be asked.

    The gate is reachability rather than mode, so what survives is the case the carve-out was really
    protecting — a save that would otherwise spend its timeouts discovering the tunnel is down. The
    edit lands anyway (this is a change about who is asked, not about whether the row saves), and the
    settings page says out loud that the engine was not re-tested.
    """
    recorder = ProbeRecorder()
    recorder.install(monkeypatch)
    with TestClient(app) as c:
        _login(c)
        sid = _create(c, "http://127.0.0.1:59994/", mode="tunnel")
        recorder.calls.clear()

        assert c.patch(f"/admin/api/v1/servers/{sid}", json={
            "upstream_api_key": ENGINE_KEY, "max_concurrent": 5}).status_code == 200
        assert recorder.any_for(sid) == 0, recorder.calls

        _form(c, sid, "http://127.0.0.1:59994/", max_concurrent="6")
        assert recorder.any_for(sid) == 0, recorder.calls
        page = c.get("/servers").text
        assert "Its agent is not connected, so the engine was not re-tested" in page

        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": False}).status_code == 200
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": True}).status_code == 200
        assert recorder.any_for(sid) == 0, "an enable re-probes an askable engine, not an absent agent"


def test_a_re_probe_rewrites_answers_and_never_stores_them_from_the_form(monkeypatch):
    """#239's rule stands on the new trigger: discovery is still the only writer (#328 scope 4).

    There is no protocol or matrix field on either form, so a save cannot write what the probe
    answered — and the `protocols` column keeps its fingerprint value across a save that re-probes
    only because the stub here leaves discovery alone. What is asserted is the refusal of a hand-
    crafted payload naming them, which is the shape that could have overwritten an answer.
    """
    recorder = ProbeRecorder()
    recorder.install(monkeypatch)
    with TestClient(app) as c:
        _login(c)
        sid = _create(c, "http://127.0.0.1:59993/")
        recorder.calls.clear()

        for payload in ({"protocols": ["openai"]}, {"route_matrix": {"embeddings": "supported"}}):
            r = c.patch(f"/admin/api/v1/servers/{sid}", json=payload)
            assert r.status_code == 422, payload
            assert recorder.calls == [], "a refused payload must not have dialled anything either"
