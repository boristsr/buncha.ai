"""Engine + capability surfacing in the web UI.

Discovery fingerprints each server's engine family/version (#87) and enriches each model with a
context window + capability flags (#84, #85), but the server cards and the model browser only ever
rendered the raw model list. On a live deployment (LM Studio, Strata) those facts were reachable
over the admin API yet invisible in the HTML.

The cached fields are seeded directly rather than probed: TestClient runs the router synchronously
on its own thread, so a uvicorn mock started on this test's event loop would never be scheduled to
answer a discovery probe. The unit tests in test_engine_fingerprint.py / test_discovery_enrichment.py
already prove detection + enrichment end-to-end.
"""
from __future__ import annotations

import asyncio
import json
import uuid

from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectMode,
    EngineType,
    ModelStatus,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from llm_router.security import hash_password


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _seed(
    engine_type: str = EngineType.strata.value, engine_version: str | None = "0.1.45",
) -> tuple[str, str, str, str]:
    """A live direct server carrying a detected engine family + version, and one model with a
    context window and capability flags. Returns (username, password, server_name, model_id)."""
    owner_name = f"surf-owner-{uuid.uuid4().hex[:8]}"
    owner_pass = "surfpass123"
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=True)
        session.add(owner)
        await session.commit()
        await session.refresh(owner)
        srv = Server(
            owner_id=owner.id, name=f"surf-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:59999", share_scope=ShareScope.owner, enabled=True,
            status=ServerStatus.online, engine_type=engine_type, engine_version=engine_version,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        session.add(ServerModel(
            server_id=srv.id, model_id="qwen3.8-flash", status=ModelStatus.ready,
            context_length=131072, capabilities_json=json.dumps({"vision": True, "tools": False}),
        ))
        await session.commit()
    return owner_name, owner_pass, srv.name, "qwen3.8-flash"


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": username, "password": password, "csrf_token": csrf},
                    follow_redirects=False)
    assert r.status_code == 303


def test_servers_page_surfaces_engine_and_capabilities():
    owner_name, owner_pass, server_name, model_id = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, owner_name, owner_pass)
        html = c.get("/servers").text
        assert server_name in html
        # Engine badge on the server head: family + version, visible without expanding the card.
        assert "engine: strata" in html
        assert "0.1.45" in html
        # Capabilities column in the collapsed model table: only truthy flags are listed.
        assert "Capabilities" in html
        assert model_id in html
        assert "vision" in html  # tools: False is not shown


def test_model_browser_surfaces_engine_and_capabilities():
    owner_name, owner_pass, _server_name, model_id = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, owner_name, owner_pass)
        html = c.get("/models").text
        assert "Engine" in html
        assert "Capabilities" in html
        # The concrete model row carries the hosting server's engine family and the model's flags.
        assert model_id in html
        assert "strata" in html
        assert "vision" in html


def test_engine_label_filter_maps_the_full_vocabulary():
    """The filter rewrites only the generic floor and passes every other family through
    unchanged, so a genuinely-detected engine is never relabelled (#91)."""
    from llm_router.admin.web import _engine_label

    assert _engine_label(EngineType.openai.value) == "OpenAI-compatible"
    for family in (EngineType.vllm, EngineType.ollama, EngineType.llama_cpp, EngineType.lmstudio,
                   EngineType.strata, EngineType.omlx, EngineType.unknown):
        assert _engine_label(family.value) == family.value
    # No detection yet: an empty label, so the templates fall back to their em dash.
    assert _engine_label(None) == ""
    assert _engine_label("") == ""


def test_servers_page_labels_openai_floor_as_compatible():
    """A server discovery could only floor to the generic OpenAI candidate must read as
    'OpenAI-compatible' on the card, never as a confident 'openai' (#91)."""
    owner_name, owner_pass, _server_name, _model_id = asyncio.run(
        _seed(engine_type=EngineType.openai.value, engine_version=None)
    )
    with TestClient(app) as c:
        _login(c, owner_name, owner_pass)
        html = c.get("/servers").text
        assert "engine: OpenAI-compatible" in html
        assert "engine: openai" not in html


def test_model_browser_labels_openai_floor_as_compatible():
    """The model browser's Engine column uses the same label for the generic floor (#91)."""
    owner_name, owner_pass, _server_name, model_id = asyncio.run(
        _seed(engine_type=EngineType.openai.value, engine_version=None)
    )
    with TestClient(app) as c:
        _login(c, owner_name, owner_pass)
        html = c.get("/models").text
        assert model_id in html
        assert "OpenAI-compatible" in html
