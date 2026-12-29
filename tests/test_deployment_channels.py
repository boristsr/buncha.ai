"""#1230: deployment-wide notification channels — the sentinel rows (`user_id IS NULL`).

The maintainer ruled 2026-12-29 (comment 39436): deployment channels live in the same
`notify_channel` table as account channels, as rows with `user_id IS NULL` — one table, one
delivery path, one masking rule. The tests follow the ruling's three claims, each a behaviour
rather than a table:

1. **The sentinel holds #683's owner-only rule structurally.** Every account-facing query filters
   `WHERE user_id = ?`, and SQL never matches NULL against `= ?` — so a sentinel row appears in
   nobody's account list, and the account door answers `404` for one exactly as it does for another
   account's row, an administrator included.
2. **The deployment door is admin-only.** A sentinel row has no owner, so the surface that manages
   it is the people who run the deployment: `403` for everyone else, and `404` for any row that
   carries a `user_id`.
3. **Every event reaches every deployment channel**, the way it reaches the router-wide settings
   channel — extra recipients beside it, not a replacement (#683 Q2). Fleet-wide events like
   `traffic_spike`, which reach no account, are exactly what these rows are for.

Plus the migration the ruling needs: `user_id` nullable in a new revision, and a downgrade that
removes the rows the revision made possible rather than inventing an owner for them.

The harness is `test_notify_channels.py`'s — the same doors, the same loopback targets.
"""
from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlmodel import select

import test_notify_channels as nc
from buncha_ai.engine_keys import encrypt_credential
from buncha_ai.main import app
from buncha_ai.models import NotifyChannel
from buncha_ai.notify import channels as ch
from buncha_ai.notify.events import TrafficSpike
from buncha_ai.notify.manager import ProbeNotApplicable
from db_states import ALEMBIC_DIR, isolated_database, revision_of, stamp, sync_engine

USER_PASS = nc.USER_PASS
TARGET = nc.TARGET
WEBHOOK = nc.WEBHOOK

# The revision before this ticket's: the shape `notify_channel` had before #1230 made `user_id`
# nullable. The migration round trip stamps this and upgrades from it.
PRE_DEPLOYMENT_REVISION = "a7d3e5b8c2f4"


@pytest.fixture(autouse=True)
def _no_sentinel_leftovers():
    """Start each test with no deployment channels in the table.

    The conftest's autouse sweep tombstones server names and stops there — `notify_channel` rows
    survive a test, and a sentinel row left standing is a row every later test's list, fan-out and
    ceiling sees. Deleted before the test rather than after, so the module's first test is clean
    even when the suite ran before it, and a test that fails half-way cannot poison the next.
    """

    async def _go() -> None:
        async with nc.get_session_factory()() as s:
            rows = (await s.exec(
                select(NotifyChannel).where(NotifyChannel.user_id.is_(None))
            )).all()
            for row in rows:
                await s.delete(row)
            await s.commit()

    asyncio.run(_go())
    yield


# --------------------------------------------------------------------------- harness
def _add_deployment(*, provider: str = "discord", label: str = "team alerts",
                    target: str = WEBHOOK, token: str = "") -> int:
    """Store a sentinel row directly (`user_id=None`), bypassing the doors."""

    async def _go() -> int:
        async with nc.get_session_factory()() as s:
            row = NotifyChannel(
                user_id=None,
                provider=provider,
                label=label,
                target_enc=encrypt_credential(target),
                token_enc=encrypt_credential(token) if token else None,
            )
            s.add(row)
            await s.commit()
            return row.id

    return asyncio.run(_go())


def _alembic(action: str, revision: str = "head") -> None:
    """One Alembic command against the isolated database, built the way #257's tests build it."""
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    getattr(command, action)(config, revision)


def _legacy_notify_channel(db) -> None:
    """The table exactly as `e7b3c9d04a12` left it: `user_id NOT NULL`, one ordinary row."""
    with sync_engine(db) as engine, engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE notify_channel ("
            " id INTEGER NOT NULL, user_id INTEGER NOT NULL,"
            " provider VARCHAR(16) NOT NULL, label VARCHAR(80) NOT NULL,"
            " target_enc VARCHAR NOT NULL, token_enc VARCHAR, created_at DATETIME NOT NULL,"
            " PRIMARY KEY (id)"
            ")"
        ))
        conn.execute(sa.text(
            "INSERT INTO notify_channel (id, user_id, provider, label, target_enc, created_at)"
            " VALUES (1, 42, 'discord', 'my phone', 'x', '2026-12-20 00:00:00.000000')"
        ))


def _column_nullable(db, table: str, column: str) -> bool:
    with sync_engine(db) as engine:
        for col in sa.inspect(engine).get_columns(table):
            if col["name"] == column:
                return bool(col["nullable"])
    raise AssertionError(f"{table}.{column} not found")


def _rows_with_user_id(db, user_id: int | None) -> list[int]:
    with sync_engine(db) as engine, engine.connect() as conn:
        stmt = sa.text("SELECT id FROM notify_channel WHERE user_id IS :uid")
        return [row[0] for row in conn.execute(stmt, {"uid": user_id})]


# --------------------------------------------------------------------------- 1. the sentinel holds #683 structurally
def test_a_sentinel_row_never_appears_in_an_account_s_channel_list() -> None:
    """`WHERE user_id = ?` is the whole guarantee: a NULL row is in nobody's list, no code needed."""
    user_id = nc._create_user(f"dc-list-{uuid.uuid4().hex[:8]}")
    nc._add(user_id, label="my phone")
    sentinel = _add_deployment(label="team alerts")
    with TestClient(app) as client:
        nc._login(client, username=nc.username_of(user_id))
        listed = client.get("/admin/api/v1/channels").json()
    assert [c["id"] for c in listed] == [c["id"] for c in listed if c["id"] != sentinel]
    assert sentinel not in [c["id"] for c in listed]
    assert len(listed) == 1


def test_an_account_cannot_fire_or_remove_a_sentinel_row() -> None:
    """The account door's `row.user_id != user_id` check answers 404 for a sentinel: `None != 5`."""
    user_id = nc._create_user(f"dc-acc-{uuid.uuid4().hex[:8]}")
    sentinel = _add_deployment()
    with TestClient(app) as client:
        nc._login(client, username=nc.username_of(user_id))
        assert client.delete(f"/admin/api/v1/channels/{sentinel}").status_code == 404
        assert client.post(f"/admin/api/v1/channels/{sentinel}/test").status_code == 404
    assert nc._row(sentinel) is not None, "a refused test must not have fired the webhook"


def test_an_administrator_cannot_reach_a_sentinel_row_through_the_account_door() -> None:
    """#683's override holds in both directions: the account door has no administrator path, and a
    sentinel has no owner for one to act as."""
    sentinel = _add_deployment()
    with TestClient(app) as admin:
        nc._login_admin(admin)
        assert admin.get("/admin/api/v1/channels").json() == []
        assert admin.delete(f"/admin/api/v1/channels/{sentinel}").status_code == 404
        assert admin.post(f"/admin/api/v1/channels/{sentinel}/test").status_code == 404
    assert nc._row(sentinel) is not None


# --------------------------------------------------------------------------- 2. the deployment door is admin-only
def test_a_non_administrator_is_refused_by_every_deployment_door() -> None:
    user_id = nc._create_user(f"dc-forbid-{uuid.uuid4().hex[:8]}")
    sentinel = _add_deployment()
    with TestClient(app) as client:
        nc._login(client, username=nc.username_of(user_id))
        assert client.get("/admin/api/v1/deployment-channels").status_code == 403
        assert client.post("/admin/api/v1/deployment-channels",
                           json={"provider": "discord", "label": "sneaky",
                                 "target": WEBHOOK}).status_code == 403
        assert client.delete(f"/admin/api/v1/deployment-channels/{sentinel}").status_code == 403
        assert client.post(f"/admin/api/v1/deployment-channels/{sentinel}/test").status_code == 403
    assert nc._row(sentinel) is not None


def test_an_administrator_adds_lists_and_removes_a_deployment_channel() -> None:
    with TestClient(app) as admin:
        nc._login_admin(admin)
        r = admin.post("/admin/api/v1/deployment-channels",
                       json={"provider": "discord", "label": "team alerts", "target": WEBHOOK})
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["provider"] == "discord"
        assert out["readable"] is True
        # The webhook's path is its credential: the read carries neither the path nor its parts.
        assert "api/webhooks" not in out["target_masked"]
        assert "a-very-secret-token" not in r.text
        assert set(out) == {"id", "provider", "label", "target_masked", "has_token", "readable",
                            "created_at"}

        listed = admin.get("/admin/api/v1/deployment-channels").json()
        assert [c["id"] for c in listed] == [out["id"]]

        assert admin.delete(f"/admin/api/v1/deployment-channels/{out['id']}").status_code == 204
        assert admin.get("/admin/api/v1/deployment-channels").json() == []
    assert nc._row(out["id"]) is None


def test_a_deployment_duplicate_target_is_refused() -> None:
    with TestClient(app) as admin:
        nc._login_admin(admin)
        body = {"provider": "discord", "label": "first", "target": WEBHOOK}
        assert admin.post("/admin/api/v1/deployment-channels", json=body).status_code == 201
        again = admin.post("/admin/api/v1/deployment-channels",
                           json={**body, "label": "second"})
        assert again.status_code == 409, again.text
        # A trailing slash is the same target, which is how a person ends up with two identical rows.
        assert admin.post("/admin/api/v1/deployment-channels",
                          json={"provider": "discord", "label": "third",
                                "target": WEBHOOK + "/"}).status_code == 409


def test_the_deployment_ceiling_is_enforced() -> None:
    """Every event reaches every row, so an unbounded list would make one fleet event cost an
    unbounded number of outbound posts."""
    with TestClient(app) as admin:
        nc._login_admin(admin)
        for n in range(ch.MAX_DEPLOYMENT_CHANNELS):
            r = admin.post("/admin/api/v1/deployment-channels",
                           json={"provider": "discord", "label": f"c{n}",
                                 "target": f"{TARGET}/{n}"})
            assert r.status_code == 201, r.text
        over = admin.post("/admin/api/v1/deployment-channels",
                          json={"provider": "discord", "label": "one too many",
                                "target": f"{TARGET}/over"})
        assert over.status_code == 409, over.text


def test_a_gotify_deployment_channel_without_a_token_is_refused() -> None:
    with TestClient(app) as admin:
        nc._login_admin(admin)
        r = admin.post("/admin/api/v1/deployment-channels",
                       json={"provider": "gotify", "label": "l", "target": TARGET})
        assert r.status_code == 422, r.text
        assert "token" in r.text.lower()


def test_the_deployment_door_refuses_an_account_s_channel() -> None:
    """The two doors stay disjoint: the deployment door manages `user_id IS NULL` and nothing else,
    and an account's id answers the same 404 an unknown id does."""
    user_id = nc._create_user(f"dc-mine-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        nc._login(client, username=nc.username_of(user_id))
        account_channel = client.post("/admin/api/v1/channels",
                                      json={"provider": "discord", "label": "my phone",
                                            "target": WEBHOOK}).json()["id"]
    with TestClient(app) as admin:
        nc._login_admin(admin)
        assert admin.delete(f"/admin/api/v1/deployment-channels/{account_channel}").status_code == 404
        assert admin.post(f"/admin/api/v1/deployment-channels/{account_channel}/test").status_code == 404
    assert nc._row(account_channel) is not None


def test_a_deployment_test_reads_its_result_from_the_provider_s_answer() -> None:
    """#390's rule: the send is the answer. Nothing listens on the loopback target, so the honest
    outcome is `failed` — and the button must say so rather than report a row exists."""
    _add_deployment()
    with TestClient(app) as admin:
        nc._login_admin(admin)
        listed = admin.get("/admin/api/v1/deployment-channels").json()
        r = admin.post(f"/admin/api/v1/deployment-channels/{listed[0]['id']}/test")
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["ok"] is False
        assert out["outcome"] == "failed"
        assert out["detail"]


# --------------------------------------------------------------------------- 3. every event reaches every channel
def test_every_event_reaches_every_deployment_channel_including_fleet_ones() -> None:
    """The deployment's contract is "receives everything": a `traffic_spike` — which reaches no
    account by design (#683 Q1) — dials every sentinel row."""
    discord_id = _add_deployment(label="discord side")
    gotify_id = _add_deployment(provider="gotify", label="gotify side", target=TARGET,
                                token="app-token")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    async def _go() -> None:
        provider = ch.DeploymentChannelsProvider(transport=httpx.MockTransport(handler))
        await provider.send(TrafficSpike(window_s=60, requests=200, baseline_rpm=20.0, factor=3.0))

    asyncio.run(_go())
    assert discord_id and gotify_id
    assert len(seen) == 2, [str(r.url) for r in seen]
    hosts = {r.url.host for r in seen}
    assert hosts == {"127.0.0.1"}


def test_a_failing_deployment_channel_does_not_silence_the_others() -> None:
    failing = f"{TARGET}/fail"
    _add_deployment(label="healthy")
    _add_deployment(label="sick", target=failing)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/fail"):
            return httpx.Response(500)
        return httpx.Response(200, json={})

    async def _go() -> None:
        provider = ch.DeploymentChannelsProvider(transport=httpx.MockTransport(handler))
        # Must not raise: one dead channel is a log line, not a dead bus.
        await provider.send(TrafficSpike(window_s=60, requests=200, baseline_rpm=20.0, factor=3.0))

    asyncio.run(_go())
    assert len(seen) == 2


def test_a_deployment_with_no_channels_dials_nothing() -> None:
    seen: list[httpx.Request] = []

    async def _go() -> None:
        provider = ch.DeploymentChannelsProvider(
            transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)))
        await provider.send(TrafficSpike(window_s=60, requests=200, baseline_rpm=20.0, factor=3.0))

    asyncio.run(_go())
    assert seen == []


def test_the_deployment_provider_answers_the_router_wide_probe_as_not_applicable() -> None:
    """Each channel carries its own button on the Settings page; a `sent` here would report a
    delivery that never happened, and a skip reason would flash red on every install that has not
    added a channel yet (#390's lesson, pointed this way)."""
    reason = ch.DeploymentChannelsProvider().probe()
    assert isinstance(reason, ProbeNotApplicable)
    assert "Settings page" in reason.reason


def test_the_router_wide_probe_names_the_deployment_provider() -> None:
    """The provider is on the bus on every deployment, so the button has to speak about it."""
    outcomes = asyncio.run(nc.get_manager().test_providers(nc.ProbeNotification(actor_name="button")))
    named = dict(outcomes)
    assert "deployment_channels" in named, "the provider is on the bus, so the button has to name it"
    assert named["deployment_channels"].startswith("n/a:"), named["deployment_channels"]


# --------------------------------------------------------------------------- 4. the Settings page door
def test_the_settings_page_lists_deployment_channels_for_an_administrator() -> None:
    _add_deployment(label="team alerts")
    with TestClient(app) as admin:
        nc._login_admin(admin)
        r = admin.get("/settings")
        assert r.status_code == 200, r.text
        assert "Deployment channels" in r.text
        assert "team alerts" in r.text
        # The masked shape only: the webhook's credential parts are its path, and they never reach
        # the page — the add form's placeholder shows the generic shape, which is no one's secret.
        assert "a-very-secret-token" not in r.text
        assert "1234567890" not in r.text


def test_the_settings_page_refuses_an_account() -> None:
    """The page is admin-gated, and the rows are the deployment's — an account never sees them."""
    user_id = nc._create_user(f"dc-page-{uuid.uuid4().hex[:8]}")
    _add_deployment(label="team alerts")
    with TestClient(app) as client:
        nc._login(client, username=nc.username_of(user_id))
        r = client.get("/settings", follow_redirects=False)
        assert r.status_code == 303, r.text
        # Where the refusal lands, and what it lands on: the dashboard, which carries no channel list.
        assert r.headers["location"] == "/"
        assert "team alerts" not in client.get("/").text


def test_an_administrator_adds_a_deployment_channel_from_the_settings_page() -> None:
    with TestClient(app) as admin:
        nc._login_admin(admin)
        r = admin.post("/settings/deployment-channels", data={
            "provider": "discord", "label": "team alerts", "target": WEBHOOK,
            "csrf_token": admin.cookies.get("lr_csrf"),
        }, follow_redirects=False)
        assert r.status_code == 303, r.text
        page = admin.get("/settings").text
        assert "team alerts" in page
        assert "a-very-secret-token" not in page
        rows = _deployment_rows()
        assert any(row.label == "team alerts" for row in rows)


def test_a_non_administrator_cannot_add_a_deployment_channel_from_the_settings_page() -> None:
    user_id = nc._create_user(f"dc-post-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        nc._login(client, username=nc.username_of(user_id))
        r = client.post("/settings/deployment-channels", data={
            "provider": "discord", "label": "sneaky", "target": WEBHOOK,
            "csrf_token": client.cookies.get("lr_csrf"),
        }, follow_redirects=False)
        assert r.status_code == 303, r.text
    rows = _deployment_rows()
    assert all(row.label != "sneaky" for row in rows)


def test_an_administrator_removes_and_tests_from_the_settings_page() -> None:
    sentinel = _add_deployment(label="team alerts")
    with TestClient(app) as admin:
        nc._login_admin(admin)
        token = admin.cookies.get("lr_csrf")
        # The test button: the send is the answer, and nothing listens on the target, so the flash
        # says so — but the row survives, because a test is a probe and not a remedy.
        r = admin.post("/settings/deployment-channels/test",
                       data={"channel_id": str(sentinel), "csrf_token": token},
                       follow_redirects=False)
        assert r.status_code == 303, r.text
        assert nc._row(sentinel) is not None
        r = admin.post("/settings/deployment-channels/remove",
                       data={"channel_id": str(sentinel), "csrf_token": token},
                       follow_redirects=False)
        assert r.status_code == 303, r.text
    assert nc._row(sentinel) is None


def test_the_settings_page_answers_an_account_s_channel_id_as_not_the_deployment_s() -> None:
    """One sentence for an unknown id and an account's id: the card is the deployment's."""
    user_id = nc._create_user(f"dc-foreign-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        nc._login(client, username=nc.username_of(user_id))
        account_channel = client.post("/admin/api/v1/channels",
                                      json={"provider": "discord", "label": "my phone",
                                            "target": WEBHOOK}).json()["id"]
    with TestClient(app) as admin:
        nc._login_admin(admin)
        r = admin.post("/settings/deployment-channels/remove", data={
            "channel_id": str(account_channel), "csrf_token": admin.cookies.get("lr_csrf"),
        }, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert nc._row(account_channel) is not None


def _deployment_rows() -> list[NotifyChannel]:
    async def _go() -> list[NotifyChannel]:
        async with nc.get_session_factory()() as s:
            return list((await s.exec(
                select(NotifyChannel).where(NotifyChannel.user_id.is_(None))
            )).all())

    return asyncio.run(_go())


# --------------------------------------------------------------------------- 5. the migration itself
def test_upgrade_flips_user_id_to_nullable_and_keeps_the_rows(tmp_path) -> None:
    """The round trip the ruling rests on: a database stamped at the revision before this one, with
    the table as that revision left it, comes out nullable with its rows intact."""
    from buncha_ai import schema_gate

    with isolated_database(tmp_path) as db:
        _legacy_notify_channel(db)
        with sync_engine(db) as engine:
            stamp(engine, PRE_DEPLOYMENT_REVISION)
        _alembic("upgrade", "head")
        assert _column_nullable(db, "notify_channel", "user_id") is True
        assert _rows_with_user_id(db, 42) == [1], "an upgrade must not touch the rows"
        assert revision_of(db) == schema_gate.head_revision()


def test_downgrade_removes_the_sentinel_rows_rather_than_inventing_owners(tmp_path) -> None:
    """A deployment channel has no account to reattribute to; the downgrade deletes them, the way
    every credential table here carries when it is rolled back."""
    with isolated_database(tmp_path) as db:
        _legacy_notify_channel(db)
        with sync_engine(db) as engine:
            stamp(engine, PRE_DEPLOYMENT_REVISION)
        _alembic("upgrade", "head")
        with sync_engine(db) as engine, engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO notify_channel (id, user_id, provider, label, target_enc, created_at)"
                " VALUES (2, NULL, 'discord', 'team alerts', 'x', '2026-12-29 00:00:00.000000')"
            ))
        _alembic("downgrade", PRE_DEPLOYMENT_REVISION)
        assert _column_nullable(db, "notify_channel", "user_id") is False
        assert _rows_with_user_id(db, None) == [], "the sentinel rows go, not an invented owner"
        assert _rows_with_user_id(db, 42) == [1], "the rows that had an owner keep it"
        assert revision_of(db) == PRE_DEPLOYMENT_REVISION