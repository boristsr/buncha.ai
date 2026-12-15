"""#656: a config section of the wrong shape is refused, and never takes the router down.

Two failure modes measured before either was fixed, on the same malformed document:

* **the route answered 500.** `{"settings": [{...}]}` — the shape an operator writes when they
  confuse the export with the `PUT /settings` body — reached `(section or {}).items()` in
  `_apply_settings` and raised `AttributeError`. The route's own docstring promises 422 for a body
  "that is not an object", and `_read_config_document` already holds that line for the whole
  document; nothing held it one level down.
* **the same file stopped the box booting.** `seed_config_from_yaml` calls `_apply_settings`
  directly, so the identical shape raised inside `main.py`'s lifespan and uvicorn exited — against
  `_load_yaml`'s stated rule that a malformed seed must not block startup. Unparseable YAML already
  degraded to "no seed, boot anyway"; a section with the wrong *type* walked past that.

The other four sections fail differently and are not better for it: they open with
`for entry in section or []:` and skip anything that is not a dict, so `"servers": {"name": "gpu1"}`
iterates the dict's **keys**, misses every entry, and answers **200** having imported nothing. Silence
is a quieter bug than a 500, not a safer one.

So the shape check is one function (`malformed_sections`) reached by every door that reads a
document: both import routes through the `_read_config_document` they already share, and the seed.
The routes refuse the whole document — the caller is watching, and a partial apply would leave them
believing the file landed. The seed drops only the bad section and boots anyway — there is no caller
to answer, and a router that will not start is not a router.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import yaml
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, delete, select
from structlog.testing import capture_logs

from buncha_ai.admin.config_io import (
    malformed_sections,
    section_shape_refusal,
    seed_config_from_yaml,
)
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Server, Setting
from buncha_ai.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
ADMIN_POST = "/admin/api/v1/config?format=json"
SCOPED_POST = "/admin/api/v1/config/account?format=json"


# --------------------------------------------------------------------------- helpers
def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": csrf},
                       follow_redirects=False).status_code == 303


def _tables_ready() -> None:
    """The schema this module reads, recreated after another module's `drop_all`."""
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    asyncio.run(_go())


def _wipe_servers() -> None:
    """Empty the server table. The seed's server section is guarded by `_table_empty(Server)`, so a
    leftover row would silently stop the path under test from running at all."""
    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(delete(Server))
            await s.commit()

    asyncio.run(_go())


def _server_names() -> set[str]:
    async def _go() -> set[str]:
        async with get_session_factory()() as s:
            return {r.name for r in (await s.exec(select(Server))).all()}

    return asyncio.run(_go())


def _write_seed(document: dict) -> None:
    get_settings().config_yaml_path.write_text(yaml.safe_dump(document), encoding="utf-8")


def _remove_seed() -> None:
    get_settings().config_yaml_path.unlink(missing_ok=True)


def _skips(logs: list[dict]) -> list[dict]:
    return [e for e in logs if e["event"] == "config_seed_section_skipped"]


# --------------------------------------------------------------------------- the check itself
def test_the_check_names_every_wrong_section_and_says_what_each_expected():
    """Both mistakes in one document are reported. A caller who is told about one and re-posts is
    being charged a round trip for the other, and the shapes are named in the words `GET /config`
    writes them in, so the fix is visible from the answer alone."""
    doc = {"version": 2,
           "settings": [{"key": "queue_wait_timeout_s", "value": 30}],
           "servers": {"name": "gpu1", "connect_mode": "tunnel"}}
    bad = malformed_sections(doc)
    assert {name for name, _, _ in bad} == {"settings", "servers"}

    refusal = section_shape_refusal(doc)
    assert refusal is not None
    assert "`settings` is a list, not an object" in refusal
    assert "`servers` is a dict, not a list" in refusal


def test_absent_and_null_sections_are_not_wrong_sections():
    """`settings: null` means "this document says nothing about settings", which is what an export of
    a router with no overrides writes. A validator that called it wrong would refuse this router's
    own document — the one artifact guaranteed to be re-imported."""
    assert malformed_sections({"version": 2}) == []
    assert malformed_sections({"version": 2, "settings": None, "servers": None,
                               "virtual_profiles": None, "model_costs": None,
                               "model_capabilities": None}) == []
    assert section_shape_refusal({"version": 2, "settings": None}) is None


# --------------------------------------------------------------------------- the admin route
def test_a_list_shaped_settings_section_is_422_not_a_crash():
    """The ticket's first face. Before the fix this request raised
    `AttributeError: 'list' object has no attribute 'items'` out of `_apply_settings` and FastAPI
    answered 500, while the route's own docstring promises 422 for a body that is not an object."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={
            "version": 2,
            "settings": [{"key": "queue_wait_timeout_s", "value": 30}],
        })
        assert r.status_code == 422, r.text
        assert "settings" in r.json()["detail"]


def test_a_dict_shaped_servers_section_is_422_rather_than_a_silent_200():
    """The quieter face. A dict iterates its keys, each key misses the entry isinstance guard, and
    the import used to answer 200 having created nothing — the operator's fleet did not arrive and
    nothing in the answer said so."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        before = _server_names()
        r = client.post(ADMIN_POST, json={
            "version": 2,
            "servers": {"name": f"shaped-{uuid.uuid4().hex[:8]}", "connect_mode": "tunnel"},
        })
        assert r.status_code == 422, r.text
        assert "servers" in r.json()["detail"]
        assert _server_names() == before, "a refused document must create nothing"


def test_the_scoped_route_refuses_the_same_shape_as_the_admin_one():
    """#336 made the two routes share one parse so their caps and their 422s cannot drift; the
    section shape belongs to that same shared line, not to a second copy of it."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        r = client.post(SCOPED_POST, json={
            "version": 2,
            "servers": {"name": f"shaped-{uuid.uuid4().hex[:8]}", "connect_mode": "tunnel"},
        })
        assert r.status_code == 422, r.text
        assert "servers" in r.json()["detail"]


def test_the_routers_own_export_still_imports_after_the_check_lands():
    """The regression this fix could itself introduce: a validator too strict to accept the document
    `GET /config` writes. That document is the one artifact an operator replays onto a rebuilt box,
    so refusing it would be worse than the bug it fixed."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        exported = client.get("/admin/api/v1/config?format=json")
        assert exported.status_code == 200, exported.text
        doc = exported.json()
        assert malformed_sections(doc) == [], list(doc)
        r = client.post(ADMIN_POST, json=doc)
        assert r.status_code == 200, r.text


# --------------------------------------------------------------------------- first boot
def test_a_seed_file_with_a_bad_section_does_not_stop_the_router_booting():
    """The ticket's severe face, and the one that decides where the check lives.

    Measured before the fix: this same file, in a throwaway data directory, printed
    `AttributeError: 'list' object has no attribute 'items'` and
    `ERROR: Application startup failed. Exiting.` — one edited section of `data/config.yaml`
    bricked a box, unreachable without shell access.

    What is asserted here is only that `main.py`'s lifespan ran to completion with that file in
    place, which is exactly what the same document used to prevent. The log line and the "the good
    section still seeded" half are asserted by the next test, against `seed_config_from_yaml()`
    called directly: entering `TestClient` re-runs `configure_logging()`, which replaces structlog's
    processors, so anything `capture_logs()` was holding when the client started is gone by the time
    the seed runs. Asserting a log line inside this block would pass vacuously.
    """
    _tables_ready()
    _wipe_servers()
    name = f"seedshape-{uuid.uuid4().hex[:8]}"
    _write_seed({
        "version": 2,
        "settings": [{"key": "queue_wait_timeout_s", "value": 30}],
        "servers": [{"name": name, "connect_mode": "tunnel", "max_concurrent": 2}],
    })
    try:
        with TestClient(app) as client:
            assert client.get("/login").status_code == 200
    finally:
        _remove_seed()


def test_the_seed_names_the_section_it_dropped_and_keeps_the_good_ones():
    """The bad section is skipped, said aloud, and paid for by nothing else in the file.

    Driven through `seed_config_from_yaml()` directly rather than a client's lifespan, so the log
    capture is still armed when the seed runs. The file's `servers` section is valid and names a
    machine: dropping the bad section must not cost the good one, which is the difference between
    skipping a section and giving up on the file.
    """
    _tables_ready()
    _wipe_servers()
    name = f"seednamed-{uuid.uuid4().hex[:8]}"
    _write_seed({
        "version": 2,
        "settings": [{"key": "queue_wait_timeout_s", "value": 30}],
        "servers": [{"name": name, "connect_mode": "tunnel", "max_concurrent": 2}],
    })
    try:
        with capture_logs() as logs:
            asyncio.run(seed_config_from_yaml())
        skips = _skips(logs)
        assert [e["section"] for e in skips] == ["settings"], skips
        assert skips[0]["expected"] == "an object"
        assert skips[0]["found"] == "list"
        assert name in _server_names(), "the bad section must not cost the good one"
    finally:
        _remove_seed()


def test_a_good_seed_file_seeds_without_the_skip_line():
    """The other half of the same guard: a well-shaped seed is not slowed, skipped, or announced. If
    this test fails, the validator is rejecting what it should accept, and the box is silently
    not-seeding. Same reason as above for calling the seed directly: a `capture_logs()` entered
    before `TestClient` is disarmed by the time a lifespan seed would run."""
    _tables_ready()
    _wipe_servers()
    name = f"seedclean-{uuid.uuid4().hex[:8]}"
    _write_seed({"version": 2, "settings": {}, "servers": [
        {"name": name, "connect_mode": "tunnel", "max_concurrent": 2}]})
    try:
        with capture_logs() as logs:
            asyncio.run(seed_config_from_yaml())
        assert _skips(logs) == []
        assert name in _server_names()
    finally:
        _remove_seed()


def test_a_settings_override_written_through_the_route_still_lands():
    """The fix refuses a *wrong shape*, not the settings section. A real object-valued import must
    still write, or the check has quietly become a settings import that does nothing.

    `queue_wait_timeout_s` rather than a pretty name: it is a real catalog key with no pair rule
    around it, so `settings` counting 1 means the write happened rather than that a row was skipped
    for a reason unrelated to this ticket."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={"version": 2, "settings": {"queue_wait_timeout_s": 42}})
        assert r.status_code == 200, r.text
        assert r.json()["settings"] == 1, r.json()

        async def _read() -> str | None:
            async with get_session_factory()() as s:
                row = (await s.exec(select(Setting).where(
                    Setting.key == "queue_wait_timeout_s"))).first()
                return row.value_json if row else None

        # `value_json`, and the stored text is the JSON encoding. A float field round-trips through
        # JSON as `42.0`, not `42`: the assertion reads what the row holds, not what was sent.
        assert asyncio.run(_read()) == "42.0"

        # The override is process state; do not hand it to the next module — which is only true if it is
        # **awaited**. `reset_runtime_settings` is `async def`, so the bare call built a coroutine,
        # dropped it, and the reset never ran; the suite reported the fact as a `never awaited`
        # RuntimeWarning and carried on. What leaks is the in-memory value rather than the row:
        # conftest's per-module wipe drops and recreates the tables, so the `Setting` row goes at the
        # next module boundary, but nothing rebuilds the cached `get_settings()` object. Un-awaited,
        # this `42` was still here for every module that happened to run after this one in a randomised
        # `make test-quick`, where the documented default is 600 s (#893).
        asyncio.run(reset_runtime_settings())
        assert get_settings().queue_wait_timeout_s == 600.0, (
            "the reset did not run: this module's override is now every later module's default"
        )
