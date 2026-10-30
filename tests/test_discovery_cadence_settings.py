"""#232: discovery has no interval setting of its own, and nothing may claim otherwise.

Two `Settings` fields used to exist for a model-discovery cadence — `discovery_interval_seconds` in the
boot block and `discovery_interval_s` in the health block — and nothing read either. The cadence that
actually runs is the health loop's: `monitor/health.py` sleeps `health_check_interval_s` and each cycle
calls `discover_server`, because the health probe *is* `GET /v1/models`. So an operator who set
`LLM_ROUTER_DISCOVERY_INTERVAL_SECONDS=900` changed nothing, while the settings shape published at
`/openapi.json` implied the knob did something, and the next contributor adding a reader had to pick one
of two names for one concept.

The answer was option 2 — delete both and document the cadence that runs. These tests are what keeps that
from decaying: the names staying gone, the cadence still being the health cycle, and the documentation
pointing at the one interval that exists.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path

from sqlmodel import select

from llm_router.config import ENV_PREFIX, Settings, get_settings
from llm_router.db import get_session_factory
from llm_router.models import ConnectMode, Server, ShareScope, User
from llm_router.monitor.health import health_check_cycle, health_check_loop
from llm_router.settings_runtime import RUNTIME_SETTINGS

REPO = Path(__file__).resolve().parents[1]
DEPLOY_DOC = REPO / "docs" / "deployment.md"

DEAD_NAMES = ("discovery_interval_seconds", "discovery_interval_s")


# --------------------------------------------------------------------------- the dead knobs stay dead
def test_neither_discovery_interval_name_survives_in_settings():
    """Neither field may come back: a settings field with no reader is worse than no field."""
    fields = Settings.model_fields
    for name in DEAD_NAMES:
        assert name not in fields, f"{name} is back in Settings with nothing reading it"
        assert name not in RUNTIME_SETTINGS, f"{name} is registered as runtime-editable but does nothing"


def test_a_deployment_still_setting_the_old_variable_boots_and_is_ignored():
    """`extra="ignore"` means an existing deployment's stale variable cannot break the upgrade.

    It goes from "set, named, and silently ignored" to simply unused — which is what
    `docs/deployment.md` now says out loud rather than leaving an operator to discover.
    """
    os.environ[f"{ENV_PREFIX}DISCOVERY_INTERVAL_SECONDS"] = "900"
    try:
        settings = Settings(_env_file=None)
        assert not hasattr(settings, "discovery_interval_seconds")
        # The cadence that really governs discovery is untouched by the stale variable.
        assert settings.health_check_interval_s == Settings.model_fields["health_check_interval_s"].default
    finally:
        del os.environ[f"{ENV_PREFIX}DISCOVERY_INTERVAL_SECONDS"]


def test_the_settings_shape_publishes_no_discovery_interval():
    """`/openapi.json` is how an agent learns the settings surface (#242), so it must not carry a knob
    that does nothing — which is how this pair was still reachable at all."""
    from llm_router.main import app

    schema_text = str(app.openapi()).lower()
    for name in DEAD_NAMES:
        assert name.lower() not in schema_text, f"the published settings shape still advertises {name}"


# --------------------------------------------------------------------------- the cadence that does run
async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(
            select(User).where(User.username == os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"])
        )).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _direct_server(owner_id: int) -> int:
    async with get_session_factory()() as session:
        server = Server(owner_id=owner_id, name=f"cadence-{owner_id}",
                        connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1",
                        share_scope=ShareScope.owner)
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server.id


async def test_a_health_cycle_is_what_runs_discovery(monkeypatch) -> None:
    """One cycle probes one server by discovering it — no second timer is involved."""
    import llm_router.monitor.health as health

    seen: list[int] = []

    async def fake_discover(server_id: int, force_reprobe: bool = False) -> bool:
        seen.append(server_id)
        return True

    monkeypatch.setattr(health, "discover_server", fake_discover)
    sid = await _direct_server(await _admin_id())
    await health_check_cycle()
    assert seen == [sid], "the health cycle is what calls discovery"


async def test_the_loop_sleeps_on_the_health_interval(monkeypatch) -> None:
    """The interval the loop waits on is `health_check_interval_s`, and nothing else."""
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    task = asyncio.create_task(health_check_loop())
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert slept == [get_settings().health_check_interval_s]


# --------------------------------------------------------------------------- the documentation says so
def test_the_documented_field_count_tracks_the_registry():
    """The settings-count signposts in the docs and in a published docstring (#242) have to move when
    a field is added or removed — deleting two here (#232) is exactly how they go stale, and the
    number is what an agent reads as the size of the settings surface."""
    fields, runtime = len(Settings.model_fields), len(RUNTIME_SETTINGS)
    assert f"Of the {fields} settings fields, {runtime} are runtime-editable" in DEPLOY_DOC.read_text()
    assert f"{runtime} of the {fields} settings fields" in (REPO / "docs" / "admin-api.md").read_text()
    assert f"{runtime} of the router's {fields} settings" in (
        REPO / "packages" / "router" / "src" / "llm_router" / "admin" / "api.py"
    ).read_text()


def test_deployment_doc_states_the_cadence_and_the_way_to_bypass_it():
    """The operator's question ("how often does discovery run, and can I force it?") is answered in
    `docs/deployment.md`, in the section that replaces the two deleted knobs."""
    doc = DEPLOY_DOC.read_text()
    assert "Model discovery has no interval of its own (#232)" in doc, \
        "the section an operator lands on when they go looking for a discovery interval is gone"
    section = doc.split("Model discovery has no interval of its own (#232)", 1)[1].split("\n### ", 1)[0]
    assert "LLM_ROUTER_HEALTH_CHECK_INTERVAL_S" in section, "the cadence is not named"
    assert "60 seconds" in section, "the default is not stated"
    assert "/refresh" in section, "forcing a re-discovery is not stated"
    assert "connect/reconnect" in section, "the eager trigger is not stated"
    for name in DEAD_NAMES:
        assert f"LLM_ROUTER_{name.upper()}" in section, \
            f"{name} is gone from the code but the doc never says the variable is unused"
