"""#1071: operator-declared context length outranks engine-read, with absent staying unknown."""
from __future__ import annotations

import asyncio
import json
import uuid

from fastapi.testclient import TestClient

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ServerModel
from buncha_ai.proxy.advertised import advertised_view
from buncha_ai.storage_range import SQLITE_INT_MAX
from test_model_capabilities import _admin_id, _cleanup, _login, _seed_model, _seed_server


def _set(row: int, **fields) -> dict:
    with TestClient(app) as c:
        _login(c)
        r = c.patch(f"/admin/api/v1/model-capabilities/{row}", json=fields)
        assert r.status_code == 200, r.text
        return r.json()


def test_declared_context_length_outranks_engine_and_can_be_cleared():
    admin = _admin_id()
    sid = _seed_server(f"ctx-{uuid.uuid4().hex[:8]}", admin)
    row = _seed_model(sid, "deepseek-chat", reported={"tools": True})
    try:
        # seed an engine-reported context value directly
        async def _engine_ctx():
            async with get_session_factory()() as s:
                sm = await s.get(ServerModel, row)
                sm.context_length = 65536
                sm.capabilities_json = json.dumps({"tools": True})
                s.add(sm)
                await s.commit()

        asyncio.run(_engine_ctx())

        out = _set(row, declared_context_length=131072)
        assert out["reported_context_length"] == 65536
        assert out["declared_context_length"] == 131072
        assert out["context_length"] == 131072

        with TestClient(app) as c:
            _login(c)
            entry = next(e for e in c.get("/admin/api/v1/model-catalog").json()
                         if e["model_id"] == "deepseek-chat" and e["server_id"] == sid)
            assert entry["context_length"] == 131072
            assert entry["declared_context_length"] == 131072

        # null clears the declaration, falling back to the engine value
        out = _set(row, declared_context_length=None)
        assert out["declared_context_length"] is None
        assert out["context_length"] == 65536

        # invalid values are refused and do not store
        with TestClient(app) as c:
            _login(c)
            for bad in (0, -1, True):
                assert c.patch(f"/admin/api/v1/model-capabilities/{row}",
                               json={"declared_context_length": bad}).status_code in (400, 422)
        out = _set(row)
        assert out["declared_context_length"] is None
    finally:
        _cleanup([sid])


def test_declared_context_length_fills_an_absent_engine_value():
    admin = _admin_id()
    sid = _seed_server(f"absent-{uuid.uuid4().hex[:8]}", admin)
    row = _seed_model(sid, "deepseek-reasoner")
    try:
        out = _set(row, declared_context_length=128000)
        assert out["reported_context_length"] is None
        assert out["declared_context_length"] == 128000
        assert out["context_length"] == 128000
    finally:
        _cleanup([sid])


def test_advertised_window_uses_the_declared_value_over_the_engine_value():
    row = ServerModel(server_id=1, model_id="m", context_length=65536,
                      declared_context_length=131072)
    _caps, ctx = advertised_view([row], "openai")
    assert ctx == 131072


def test_declared_context_length_is_bounded_by_the_storable_integer_range():
    admin = _admin_id()
    sid = _seed_server(f"ctx-bound-{uuid.uuid4().hex[:8]}", admin)
    row = _seed_model(sid, "deepseek-chat")
    try:
        out = _set(row, declared_context_length=SQLITE_INT_MAX)
        assert out["declared_context_length"] == SQLITE_INT_MAX

        with TestClient(app) as c:
            _login(c)
            too_big = SQLITE_INT_MAX + 1
            assert c.patch(
                f"/admin/api/v1/model-capabilities/{row}",
                json={"declared_context_length": too_big},
            ).status_code in (400, 422)

            # The HTML form path goes through the same validator and leaves the stored value alone.
            csrf = c.cookies.get("lr_csrf")
            r = c.post(
                f"/models/{row}/context",
                data={"declared_context_length": str(too_big), "csrf_token": csrf},
                follow_redirects=True,
            )
            assert r.status_code == 200
        assert _set(row)["declared_context_length"] == SQLITE_INT_MAX

        # A valid form value is stored.
        with TestClient(app) as c:
            _login(c)
            csrf = c.cookies.get("lr_csrf")
            r = c.post(
                f"/models/{row}/context",
                data={"declared_context_length": "131072", "csrf_token": csrf},
                follow_redirects=True,
            )
            assert r.status_code == 200
        assert _set(row)["declared_context_length"] == 131072
    finally:
        _cleanup([sid])
