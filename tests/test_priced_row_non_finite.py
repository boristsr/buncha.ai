"""#667, the read side: a row priced at infinity must not take the router's own readers down.

The write side is one line in #658's value door (see `tests/test_config_entry_values.py`). This module
is what a deployment that *already* holds the value — written by an older build's `POST /config`, which
answered `200` — meets afterwards. Rows are planted straight into the database because no door in this
build writes them any more, and that is exactly the state that has to survive.

Measured on a throwaway router before the guards landed, with one row holding
`cost_in_per_mtok = 1.5`, `cost_cached_in_per_mtok = inf`:

    GET /model-costs              -> 500   OverflowError: cannot convert float infinity to integer
                                           (raised by the cached-in *discount* at web.py:4281)
    GET /admin/api/v1/config      -> 500   ValueError: Out of range float values are not JSON compliant
    GET /admin/api/v1/config?format=yaml -> 200, writing `cost_cached_in_per_mtok: .inf` into the backup
    GET /admin/api/v1/models      -> 200, the same column printed as `null`

The page is the bitter one: it is how an operator clears the row, so a crash there made a poison the
router wrote unrecoverable from the UI. `NaN` is absent from the shapes below for a reason unrelated to
this router — SQLite has no NaN, so a NaN price is stored as `NULL` and reads back unpriced. That is
#667's quietest half (an import reporting success while deleting a price) and it is refused at the door
with the rest; it cannot be planted.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
import uuid
from typing import NamedTuple

from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import models
from buncha_ai.admin.config_io import build_config, entry_value_refusal
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel, User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
INF = float("inf")


class Planted(NamedTuple):
    """The three things a planted row is named by: the export, the page, and the recovery route."""

    server: str
    model: str
    row_id: int


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": csrf},
                       follow_redirects=False).status_code == 303


def _plant(cost_in: float | None, cost_cached: float | None, cost_out: float | None) -> Planted:
    """One live server hosting one priced model, as the config importer would have left it."""
    tag = uuid.uuid4().hex[:8]

    async def _go() -> Planted:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            srv = Server(owner_id=admin.id, name=f"inf-{tag}", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            row = ServerModel(server_id=srv.id, model_id=f"poisoned-{tag}",
                              cost_in_per_mtok=cost_in, cost_cached_in_per_mtok=cost_cached,
                              cost_out_per_mtok=cost_out)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return Planted(srv.name, row.model_id, row.id)

    return asyncio.run(_go())


def _prices(row_id: int) -> tuple:
    async def _go() -> tuple:
        async with get_session_factory()() as session:
            row = await session.get(ServerModel, row_id)
            return (row.cost_in_per_mtok, row.cost_cached_in_per_mtok, row.cost_out_per_mtok)

    return asyncio.run(_go())


def _forget(planted: Planted) -> None:
    """Delete the planted row and its server — child first, or the parent delete fails on FKs.

    Not tidiness: this database is shared across test modules, and a leftover `ServerModel` turns
    another module's `DELETE FROM server` into a FOREIGN KEY failure.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(ServerModel, planted.row_id)
            if row is None:
                return
            srv = await session.get(Server, row.server_id)
            await session.delete(row)
            await session.commit()
            if srv is not None:
                await session.delete(srv)
                await session.commit()

    asyncio.run(_go())


def _export() -> dict:
    """`GET /admin/api/v1/config`'s document, without the HTTP layer in the way."""
    async def _go() -> dict:
        async with get_session_factory()() as db:
            return await build_config(db)

    return asyncio.run(_go())


def _entry_for(document: dict, server: str, model: str) -> dict | None:
    return next((e for e in document.get("model_costs", [])
                 if e.get("server") == server and e.get("model") == model), None)


def _non_finite_in(node, path: str = "document") -> list[str]:
    """Every non-finite float anywhere in a decoded document, each with the path it sits at."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            found += _non_finite_in(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _non_finite_in(value, f"{path}[{index}]")
    elif isinstance(node, float) and not math.isfinite(node):
        found.append(path)
    return found


# --------------------------------------------------------------------------- the Costs page
def test_a_row_priced_at_infinity_still_renders():
    """The 500 was raised by the *discount*, not the price: `round((1 - inf/1.5) * 100)`.

    So the guard is on the derived number, and the price itself keeps rendering as `$inf` — which is
    the honest display of a poisoned row, and the thing that tells an operator to go and clear it.
    Showing nothing instead would hide the one symptom that makes the row findable.
    """
    planted = _plant(1.5, INF, None)
    try:
        with TestClient(app) as client:
            _login(client)
            r = client.get("/model-costs")
            assert r.status_code == 200, (r.status_code, r.text[:200])
            assert "$inf" in r.text, "the poisoned price should still be visible, not hidden"
    finally:
        _forget(planted)


def test_two_infinite_input_prices_still_render():
    """The second crash on the same line, with a different exception.

    `inf / inf` is `nan`, and `round(nan)` is a `ValueError` where `round(-inf)` was an
    `OverflowError` — measured as a 500 on both shapes, which is why the guard asks both numbers
    whether it is finite rather than catching one exception type.
    """
    planted = _plant(INF, INF, None)
    try:
        with TestClient(app) as client:
            _login(client)
            assert client.get("/model-costs").status_code == 200
    finally:
        _forget(planted)


def test_the_discount_a_finite_pair_describes_is_still_stated():
    """The guard must not have become "never compute a discount".

    #217 put the saved percentage on this page because the relationship between the two in-prices was
    otherwise invisible; a row priced 1.5 in / 0.6 cached says 60% and still has to.
    """
    planted = _plant(1.5, 0.6, None)
    try:
        with TestClient(app) as client:
            _login(client)
            page = client.get("/model-costs").text
            assert "saves 60%" in page, f"{planted.model} rendered no discount for 1.5 / 0.6"
    finally:
        _forget(planted)


# --------------------------------------------------------------------------- the config export
def test_the_export_answers_with_a_poisoned_price_row_present():
    """Both formats, because they failed differently.

    The JSON export died in Starlette's encoder, which is the operator's backup route answering 500;
    the YAML export answered 200 and wrote `.inf` into the file — the spelling `yaml.safe_load` reads
    back as an infinity, which turns the backup into the seed file that bricks the next boot (#667's
    Face 1). So the assertion is that neither document contains the value in either spelling.
    """
    planted = _plant(1.5, INF, 0.4)
    try:
        with TestClient(app) as client:
            _login(client)
            r = client.get("/admin/api/v1/config")
            assert r.status_code == 200, (r.status_code, r.text[:200])
            assert _non_finite_in(r.json()) == [], "the JSON document carried a non-finite price"
            y = client.get("/admin/api/v1/config?format=yaml")
            assert y.status_code == 200, (y.status_code, y.text[:200])
            assert not re.search(r"^\s*cost_[a-z_]*:\s*[.-]?inf", y.text, re.M), (
                [ln for ln in y.text.splitlines() if "inf" in ln][:3])
    finally:
        _forget(planted)


def test_the_export_keeps_the_prices_a_poisoned_neighbour_does_not():
    """One field is dropped, not the entry: the other two prices are still worth a backup.

    Asserted field by field, because `cost_out_per_mtok` being quietly missing from a restored box is
    its own small data-loss bug, and this is the check that says it is not this fix.
    """
    planted = _plant(1.5, INF, 0.4)
    try:
        entry = _entry_for(_export(), planted.server, planted.model)
        assert entry is not None, "the row carries two usable prices"
        assert entry["cost_in_per_mtok"] == 1.5
        assert entry["cost_out_per_mtok"] == 0.4
        assert "cost_cached_in_per_mtok" not in entry
    finally:
        _forget(planted)


def test_a_row_whose_only_price_was_poisoned_exports_no_entry():
    """An entry with no price keys is not a statement about a price, and the importer reads it as one.

    `_apply_costs` writes nothing when all three fields are absent yet still counts the row as priced,
    so emitting the shell of an entry would turn a drop into a phantom update in someone's restore log.
    """
    planted = _plant(None, INF, None)
    try:
        entry = _entry_for(_export(), planted.server, planted.model)
        assert entry is None, entry
    finally:
        _forget(planted)


def test_the_export_names_what_it_dropped():
    """The document gets shorter, so the log has to say by how much and where.

    #325 drops a stored credential from the export without asking, and #666 drops a setting no cast
    accepts; both are tolerable precisely because they are announced. A silently missing price in a
    restored fleet is the failure mode this ticket is about, not a way to fix one.
    """
    planted = _plant(1.5, INF, None)
    try:
        with capture_logs() as logs:
            _export()
        skipped = [e for e in logs if e["event"] == "config_export_price_skipped"]
        assert len(skipped) == 1, skipped
        assert skipped[0]["server"] == planted.server
        assert skipped[0]["model"] == planted.model
        assert skipped[0]["field"] == "cost_cached_in_per_mtok"
    finally:
        _forget(planted)


def test_this_routers_own_export_still_round_trips_with_a_poisoned_row():
    """The document this router writes must stay importable by this router.

    The strongest available check against both directions of over-reach: if the export kept the
    infinity the newly-refused document would 422 on re-import (a backup that cannot be restored), and
    if the drop were broader than the poisoned field the same call would lose real prices.
    """
    planted = _plant(1.5, INF, 0.4)
    try:
        doc = _export()
        assert entry_value_refusal(doc) is None, entry_value_refusal(doc)
    finally:
        _forget(planted)


# --------------------------------------------------------------------------- the way out
def test_the_documented_recovery_clears_the_row_and_the_page_recovers():
    """`DELETE /models/{id}/cost` is the way out, and it has to keep working.

    Measured live on the pre-fix router: with the Costs page answering 500 this call was the only
    route left short of sqlite, which is why the page guard above is not optional polish.
    """
    planted = _plant(1.5, INF, None)
    try:
        with TestClient(app) as client:
            _login(client)
            r = client.delete(f"/admin/api/v1/models/{planted.row_id}/cost")
            assert r.status_code == 200, r.text
            assert _prices(planted.row_id) == (None, None, None)
            assert client.get("/model-costs").status_code == 200
    finally:
        _forget(planted)


def test_the_models_api_still_calls_an_infinite_price_unset():
    """A known disagreement, pinned rather than fixed — the one part of #667 left open on purpose.

    `ModelCostOut.cost_in_per_mtok` is `float | None`, and pydantic serialises a non-finite float to
    `null`, so the API reports as unpriced a row that `routing/virtual.py` sums as infinity and the
    Costs page prints as `$inf`. #661 wrote that sentence about this behaviour when it closed. Fixing
    it here would mean either every read of a poisoned row answering 500, or inventing a fourth
    spelling of the number, so #667 stops the value instead of arbitrating between three readers. If
    someone does settle it, this test is the statement they change.
    """
    planted = _plant(INF, None, None)
    try:
        with TestClient(app) as client:
            _login(client)
            listed = client.get("/admin/api/v1/models").json()
            page = client.get("/model-costs").text
        row = next(r for r in listed if r["id"] == planted.row_id)
        assert row["cost_in_per_mtok"] is None, row
        assert "$inf" in page, "the page is the reader that still tells the truth"
    finally:
        _forget(planted)
