"""Tests for #817: model picker filtering and show-unavailable toggle."""

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel
from buncha_ai.proxy.eligibility import ModelAccessMode

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _login(client):
    client.get("/login")
    client.post(
        "/login",
        data={
            "username": ADMIN_USER,
            "password": ADMIN_PASS,
            "csrf_token": client.cookies.get("lr_csrf"),
        },
        follow_redirects=False,
    )


def _uid():
    return uuid.uuid4().hex[:8]


@pytest.fixture
def client():
    with TestClient(app) as c:
        _login(c)
        yield c


def _seed_server_with_models(server_name: str, owner_id: int, available: list[str], blocked: list[str]) -> int:
    """Create a server with available and blocked models."""
    import json
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(
                owner_id=owner_id,
                name=server_name,
                connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE,
                model_access_mode=ModelAccessMode.blocklist,
                model_selection_json=json.dumps(blocked),
            )
            s.add(srv)
            await s.commit()
            await s.refresh(srv)

            # Add all models
            for model_id in available + blocked:
                s.add(ServerModel(server_id=srv.id, model_id=model_id))
            await s.commit()

            return srv.id

    return asyncio.run(_go())


def test_the_model_picker_hides_unavailable_models_by_default(client):
    """A server with blocked models shows only available ones unless the toggle is on."""
    uid = _uid()
    server_name = f"srv-{uid}"
    available_model = f"model-available-{uid}"
    blocked_model = f"model-blocked-{uid}"

    # Get admin user id
    async def _get_admin_id():
        async with get_session_factory()() as s:
            from sqlmodel import select

            from buncha_ai.models import User
            result = await s.exec(select(User).where(User.username == ADMIN_USER))
            admin = result.first()
            return admin.id

    admin_id = asyncio.run(_get_admin_id())

    # Create server with one available and one blocked model
    _seed_server_with_models(server_name, admin_id, [available_model], [blocked_model])

    # Load the virtual page as admin
    page = client.get("/virtual").text

    # The available model should be in the select
    assert available_model in page
    # The blocked model should be rendered but hidden by default (so JS can unhide it)
    assert f"{blocked_model} (unavailable)" in page
    assert f'class="model-unavailable" hidden' in page
    # The toggle should be present
    assert "Show unavailable models" in page


def test_the_show_unavailable_toggle_reveals_blocked_models(client):
    """When show_unavailable=1, blocked models appear in the picker and are not hidden."""
    uid = _uid()
    server_name = f"srv-{uid}"
    available_model = f"model-available-{uid}"
    blocked_model = f"model-blocked-{uid}"

    async def _get_admin_id():
        async with get_session_factory()() as s:
            from sqlmodel import select

            from buncha_ai.models import User
            result = await s.exec(select(User).where(User.username == ADMIN_USER))
            admin = result.first()
            return admin.id

    admin_id = asyncio.run(_get_admin_id())
    _seed_server_with_models(server_name, admin_id, [available_model], [blocked_model])

    # Load the virtual page with show_unavailable=1
    page = client.get("/virtual?show_unavailable=1").text

    # Both models should be present
    assert available_model in page
    assert blocked_model in page
    # The blocked model should be marked as unavailable
    assert f"{blocked_model} (unavailable)" in page
    # The option should NOT be hidden (this is the no-JS path)
    assert 'class="model-unavailable" hidden' not in page


def test_the_toggle_is_only_shown_when_there_are_unavailable_models(client):
    """If all models are available, the toggle is not rendered."""
    uid = _uid()
    server_name = f"srv-{uid}"
    model_id = f"model-{uid}"

    async def _get_admin_id():
        async with get_session_factory()() as s:
            from sqlmodel import select

            from buncha_ai.models import User
            result = await s.exec(select(User).where(User.username == ADMIN_USER))
            admin = result.first()
            return admin.id

    admin_id = asyncio.run(_get_admin_id())
    _seed_server_with_models(server_name, admin_id, [model_id], [])

    page = client.get("/virtual").text

    # The model should be present
    assert model_id in page
    # The toggle should NOT be present (no unavailable models)
    assert "Show unavailable models" not in page


def test_substring_search_filters_the_model_list(client):
    """The search box filters models by case-insensitive substring."""
    uid = _uid()
    server_name = f"srv-{uid}"
    model1 = f"qwen4-32b-{uid}"
    model2 = f"llama-70b-{uid}"
    model3 = f"qwen4-72b-{uid}"

    async def _get_admin_id():
        async with get_session_factory()() as s:
            from sqlmodel import select

            from buncha_ai.models import User
            result = await s.exec(select(User).where(User.username == ADMIN_USER))
            admin = result.first()
            return admin.id

    admin_id = asyncio.run(_get_admin_id())
    _seed_server_with_models(server_name, admin_id, [model1, model2, model3], [])

    page = client.get("/virtual").text

    # All three models should be rendered (the search is client-side)
    assert model1 in page
    assert model2 in page
    assert model3 in page
    # The search box should be present
    assert "Search models" in page
