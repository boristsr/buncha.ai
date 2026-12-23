"""#1039: the generated tunnel command and row posture.

The ruled changes: bridge networking by default with a loopback ``ENGINE_URL`` rewritten to
``host.docker.internal``, hardening and resource-limit flags, the token-exposure warning, the
``ws://`` insecure badge and instructions warning, and the free supply-chain pins.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import tomllib
import uuid
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.command import (
    BRIDGE_ENGINE_NOTE,
    TUNNEL_TOKEN_WARNING,
    TUNNEL_WS_WARNING,
    generate_docker_command,
    rewrite_engine_url_for_bridge,
    tunnel_command_warnings,
    tunnel_router_url_insecure,
)
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import reset_runtime_settings

REPO = Path(__file__).resolve().parents[1]
ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
LOOPBACK = "http://127.0.0.1:8000/v1"


def _ensure_admin() -> int:
    async def _go() -> int:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True))
                await session.commit()
                assert admin.id is not None
                return admin.id
            return admin.id or 0

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    _ensure_admin()
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


@pytest.fixture(autouse=True)
def _settings_at_env_defaults():
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


def test_bridge_network_is_default_and_loopback_url_is_rewritten() -> None:
    command = generate_docker_command(Settings(), "tun-abc", LOOPBACK, None, "gpu1", 7)
    words = shlex.split(command)
    assert "--network" not in words, "host networking must be an opt-in fallback, not the default"
    assert "--network=host" not in words
    assert "--add-host=host.docker.internal:host-gateway" in words
    assert "-e" in words
    env = [words[i + 1] for i, word in enumerate(words) if word == "-e"]
    assert "ENGINE_URL=http://host.docker.internal:8000/v1" in env, env
    assert rewrite_engine_url_for_bridge(LOOPBACK) == "http://host.docker.internal:8000/v1"
    assert rewrite_engine_url_for_bridge("http://localhost:9000/x?y=1") == ("http://host.docker.internal:9000/x?y=1")
    assert rewrite_engine_url_for_bridge("http://[::1]:8000") == "http://host.docker.internal:8000"
    # A non-loopback URL is left untouched.
    assert rewrite_engine_url_for_bridge("http://192.168.1.20:8000/v1") == ("http://192.168.1.20:8000/v1")


def test_hardening_and_resource_caps_are_stamped_into_the_command() -> None:
    settings = Settings(tunnel_memory_limit="2g", tunnel_cpus="1.5")
    command = generate_docker_command(settings, "tun-abc", LOOPBACK, None, "gpu1", 7)
    words = shlex.split(command)
    for flag in (
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--tmpfs",
        "/tmp",
        "--add-host=host.docker.internal:host-gateway",
    ):
        assert flag in words, f"missing hardening flag {flag!r} in {command}"
    assert words[words.index("-m") + 1] == "2g"
    assert words[words.index("--cpus") + 1] == "1.5"
    default = generate_docker_command(Settings(), "tun-abc", LOOPBACK, None, "gpu1", 7)
    default_words = shlex.split(default)
    assert default_words[default_words.index("-m") + 1] == "1g"
    assert default_words[default_words.index("--cpus") + 1] == "1.0"


@pytest.mark.parametrize(
    "value",
    [
        "512m",
        "1g",
        "1.5g",
        "1GB",
        "256M",
        "1000b",
        "2",
    ],
)
def test_tunnel_memory_limit_accepts_docker_sizes(value: str) -> None:
    with TestClient(app) as c:
        _login(c)
        r = c.put("/admin/api/v1/settings", json={"tunnel_memory_limit": value})
        assert r.status_code == 200, r.text
        assert get_settings().tunnel_memory_limit == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0",
        "0g",
        "abc",
        "-1g",
        "1g --privileged",
        "1gg",
        "1bb",
        "1 g",
    ],
)
def test_tunnel_memory_limit_refuses_non_docker_values(value: str) -> None:
    with TestClient(app) as c:
        _login(c)
        r = c.put("/admin/api/v1/settings", json={"tunnel_memory_limit": value})
        assert r.status_code == 422, f"HTTP {r.status_code}: {value!r} was accepted"
        assert "tunnel_memory_limit" in r.json()["detail"]
        assert get_settings().tunnel_memory_limit == "1g"


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1 --privileged", ""])
def test_tunnel_cpus_refuses_non_positive_values(value: str) -> None:
    with TestClient(app) as c:
        _login(c)
        r = c.put("/admin/api/v1/settings", json={"tunnel_cpus": value})
        assert r.status_code == 422, f"HTTP {r.status_code}: {value!r} was accepted"
        assert "tunnel_cpus" in r.json()["detail"]
        assert get_settings().tunnel_cpus == "1.0"


def test_token_warning_and_ws_warning_reach_the_command_and_instructions() -> None:
    settings = Settings(public_url=None)
    command = generate_docker_command(settings, "tun-abc", LOOPBACK, None, "gpu1", 7)
    for phrase in ("shell history", "process args", "docker inspect", "/proc/<pid>/environ"):
        assert phrase in command, f"the command must warn about {phrase!r}"
    assert "ws://" in command
    assert "in the clear" in command
    warnings = tunnel_command_warnings("ws://router.example/tunnel", LOOPBACK)
    assert TUNNEL_TOKEN_WARNING in warnings
    assert TUNNEL_WS_WARNING in warnings
    assert BRIDGE_ENGINE_NOTE in warnings
    assert tunnel_router_url_insecure(settings, None) is True
    # An https public_url yields wss:// and no ws warning.
    secure = Settings(public_url="https://router.example")
    secure_command = generate_docker_command(secure, "tun-abc", LOOPBACK, None, "gpu1", 7)
    assert "ROUTER_URL=wss://router.example/tunnel" in secure_command
    assert "in the clear" not in secure_command
    assert tunnel_router_url_insecure(secure, None) is False


def _create_tunnel_via_api(client: TestClient, engine_url: str = LOOPBACK) -> dict:
    name = f"posture-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/admin/api/v1/servers",
        json={
            "name": name,
            "connect_mode": "tunnel",
            "engine_url": engine_url,
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_connect_instructions_carry_the_token_and_ws_warnings() -> None:
    with TestClient(app) as c:
        _login(c)
        created = _create_tunnel_via_api(c)
        # http:// and no public_url: the generated command dials ws://, so the row is badged and
        # connect-instructions says the token travels in the clear.
        assert created["insecure_transport"] is True
        info = c.get(f"/admin/api/v1/servers/{created['id']}/connect-instructions").json()
        note = info["note"]
        assert "shell history" in note
        assert "/proc/<pid>/environ" in note
        assert "in the clear" in note
        assert "host.docker.internal" in info["docker_command"]
        # Setting an https public_url makes a newly created row secure.
        assert c.put("/admin/api/v1/settings", json={"public_url": "https://router.example"}).status_code == 200
        secure = _create_tunnel_via_api(c)
        assert secure["insecure_transport"] is False
        secure_info = c.get(f"/admin/api/v1/servers/{secure['id']}/connect-instructions").json()
        assert "in the clear" not in secure_info["note"]


def test_tunnel_row_badge_and_ws_flash_render_on_the_servers_page() -> None:
    with TestClient(app) as c:
        _login(c)
        _create_tunnel_via_api(c)
        page = c.get("/servers?lang=en").text
        assert "Tunnel agent command over plain ws://" in page
        # The create response's command carries the ws:// instruction line.
        r = c.post(
            "/servers",
            data={
                "name": f"posture-form-{uuid.uuid4().hex[:10]}",
                "display_name": "",
                "connect_mode": "tunnel",
                "engine_url": LOOPBACK,
                "csrf_token": c.cookies.get("lr_csrf"),
            },
            follow_redirects=True,
        )
        assert r.status_code == 200, r.text
        assert "This command uses ws://" in r.text
        assert "host.docker.internal" in r.text


# ----------------------------------------------------------------- supply chain (#1039)
def test_every_workflow_action_is_pinned_to_a_full_commit_sha() -> None:
    for path in (REPO / ".github" / "workflows").glob("*.yml"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in (doc.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                ref = str(step.get("uses") or "")
                if not ref:
                    continue
                assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}(?:\s+#\s*v\d+)?", ref), (
                    f"{path.name}: action {ref!r} is not pinned to a full-length commit SHA"
                )


def test_the_publish_workflow_publishes_provenance() -> None:
    text = (REPO / ".github" / "workflows" / "images.yml").read_text(encoding="utf-8")
    assert "provenance: true" in text
    assert "provenance: false" not in text


def test_the_build_backend_is_pinned_in_uv_lock() -> None:
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    packages = {pkg["name"]: pkg for pkg in lock.get("package", [])}
    assert "hatchling" in packages, "uv.lock has no pinned hatchling build backend"
    assert any(
        constraint.get("name") == "hatchling" for constraint in lock.get("manifest", {}).get("build-constraints", [])
    ), "uv.lock carries no build constraint for hatchling"
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert any(
        dep.split(">=")[0].split("==")[0].strip() == "hatchling"
        for dep in pyproject.get("dependency-groups", {}).get("dev", [])
    )
    constraints = pyproject.get("tool", {}).get("uv", {}).get("build-constraint-dependencies", [])
    assert any(str(dep).startswith("hatchling") for dep in constraints)


def test_tunnel_posture_docs_match_the_generated_command() -> None:
    guide = (REPO / "docs" / "tunnel-agent.md").read_text(encoding="utf-8")
    for phrase in (
        "--add-host=host.docker.internal:host-gateway",
        "--read-only",
        "--cap-drop=ALL",
        "-m 1g --cpus 1.0",
        "host.docker.internal:8000",
        "shell history",
        "docker inspect",
        "--network host",
        "unencrypted",
    ):
        assert phrase in guide, f"docs/tunnel-agent.md does not mention {phrase!r}"
