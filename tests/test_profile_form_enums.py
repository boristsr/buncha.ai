"""#660: the virtual-profile form refuses a bad enum instead of 500ing or quietly ignoring it.

Measured on a throwaway router (2026-12-11) with a fresh session per POST, reading the flash rather
than the status code — because 303 back to `/virtual` is what both a success and a refusal look like.
Two of `virtual_create`'s and `virtual_update`'s fields come in as strings and become enums, and each
route handled a wrong one differently, and neither handling was survivable:

* **a bogus `strategy` was a 500 page.** `VirtualStrategy(strategy)` sat bare in the create's
  constructor (`web.py:4049`) and bare again in the update's (`web.py:4086`):
  `ValueError: 'roundrobin' is not a valid VirtualStrategy`, and the operator's browser said
  "Internal Server Error" with no word about the field they had just sent.
* **a bogus `share_scope` was silently dropped, behind a success flash.** Create tested the value
  against `ShareScope.__members__` and replaced a failure with `owner` while flashing
  "Profile … created."; update used the same test as a *guard* — `if share_scope in __members__:
  profile.share_scope = …` — whose else-branch is "change nothing", and then flashed
  **"Profile updated."** The row kept its old scope (`all` before the request, `all` after) and the
  page reported the thing the operator asked for had happened.

Sharing state is the field where that is most expensive, which is why the fix refuses rather than
chooses: the same `_enum_choice` the server form has used since #141, shared, with the accepted values
read off the enum so the sentence cannot go stale. The server form is the control group in these tests
— it already behaved, on the same page, in the same build.
"""
from __future__ import annotations

import asyncio
import html as _html
import json
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ShareScope, User, VirtualProfile, VirtualStrategy

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# One bad value per enum, each a plausible mistake rather than a random token: `roundrobin` is what a
# caller who has read the words "any"/"best"/"fastest" and not the values would write, and `everyone`
# is what `all` sounds like in English.
BAD_STRATEGY = "roundrobin"
BAD_SCOPE = "everyone"
STRATEGY_SET = "'any' or 'preferred_order' or 'fastest' or 'custom'"
SCOPE_SET = "'owner' or 'specific' or 'all'"


@pytest.fixture(autouse=True)
def _ensure_schema():
    with TestClient(app):
        yield


# --------------------------------------------------------------------------- helpers
def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _csrf(client: TestClient, page: str = "/virtual") -> str:
    client.get(page)
    return client.cookies.get("lr_csrf")


def _flashes(client: TestClient, path: str) -> list[tuple[str, str]]:
    """Every flash banner on the page the redirect landed on, as (category, text).

    Reading the flash is the whole method of this module: `virtual_create` answers a refusal and a
    success with the same 303 to the same page, so a test that stops at the status code passes on the
    bug. Tags are stripped and entities unescaped because the message is rendered inside a span, and
    Jinja escapes the value it quotes — asserting `'roundrobin'` against `&#39;roundrobin&#39;` would
    fail on a refusal that is working exactly as intended.
    """
    html = client.get(path).text
    out = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>', html, re.S):
        text = _html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        out.append((match.group(1), re.sub(r"\s+", " ", text).strip()))
    return out


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None
            return row.id

    return asyncio.run(_go())


def _seed_profile(name: str, scope: ShareScope, owner_id: int,
                  strategy: VirtualStrategy = VirtualStrategy.any) -> int:
    """Seed a pool directly, so the row's starting state is not itself under test.

    `owner_id` is passed in rather than looked up inside: every helper here runs its own `asyncio.run`,
    and one nesting another is the error this module would otherwise produce before reaching the fix.
    """
    async def _go() -> int:
        async with get_session_factory()() as s:
            p = VirtualProfile(owner_id=owner_id, name=name, strategy=strategy,
                               entries_json=json.dumps([]), share_scope=scope)
            s.add(p)
            await s.commit()
            await s.refresh(p)
            return p.id

    return asyncio.run(_go())


def _row(name: str) -> VirtualProfile | None:
    async def _go():
        async with get_session_factory()() as s:
            return (await s.exec(select(VirtualProfile).where(
                VirtualProfile.name == name,
                VirtualProfile.deleted_at.is_(None)))).first()

    return asyncio.run(_go())


def _remove(names: list[str]) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for row in (await s.exec(select(VirtualProfile).where(
                    VirtualProfile.name.in_(names)))).all():
                await s.delete(row)
            await s.commit()

    asyncio.run(_go())


def _post(client: TestClient, path: str, data: dict) -> tuple[int, str, list[tuple[str, str]]]:
    """POST one profile form and return (status, redirect target, flashes found there)."""
    r = client.post(path, data={**data, "csrf_token": _csrf(client)}, follow_redirects=False)
    loc = r.headers.get("location") or ""
    return r.status_code, loc, (_flashes(client, loc) if r.status_code in (302, 303) else [])


def _error_flash(flashes: list[tuple[str, str]]) -> str:
    errors = [text for category, text in flashes if category == "error"]
    assert errors, f"expected an error flash, saw {flashes}"
    return " | ".join(errors)


def _success_flash(flashes: list[tuple[str, str]]) -> str:
    successes = [text for category, text in flashes if category == "success"]
    assert successes, f"expected a success flash, saw {flashes}"
    return " | ".join(successes)


# --------------------------------------------------------------------------- face 1: the 500s
def test_a_bogus_strategy_on_create_is_a_flash_and_never_a_500():
    """`strategy=roundrobin` was `ValueError: 'roundrobin' is not a valid VirtualStrategy` at web.py:4049.

    The sentence has to name both the value sent and the values that exist: "Internal Server Error" and
    "invalid strategy" both leave the operator with the same problem they came in with.
    """
    name = f"strat-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _login(client)
        try:
            status, _loc, flashes = _post(client, "/virtual", {
                "name": name, "strategy": BAD_STRATEGY, "entries": "", "share_scope": "owner"})
            assert status == 303, f"a 500 here is the #660 crash; {status}"
            message = _error_flash(flashes)
            assert BAD_STRATEGY in message, message
            assert STRATEGY_SET in message, message
            assert _row(name) is None, "a refused create must not leave a pool behind"
        finally:
            _remove([name])


def test_a_bogus_strategy_on_update_is_a_flash_and_never_a_500():
    """The same constructor, unguarded a second time at `web.py:4086`, on the route that *edits*."""
    name = f"stratupd-{uuid.uuid4().hex[:8]}"
    pid = _seed_profile(name, ShareScope.owner, _admin_id())
    with TestClient(app) as client:
        _login(client)
        status, _loc, flashes = _post(client, f"/virtual/{pid}", {
            "strategy": BAD_STRATEGY, "entries": "", "share_scope": "owner"})
        assert status == 303, f"a 500 here is the #660 crash; {status}"
        message = _error_flash(flashes)
        assert BAD_STRATEGY in message and STRATEGY_SET in message, message
        assert _row(name).strategy == VirtualStrategy.any, "a refused update changed the row"


def test_a_refused_update_changes_nothing_it_was_not_asked_about():
    """Half a refusal is the #325 rule in another building.

    The update handler used to write `strategy` and `entries_json` and only *then* discover the scope was
    unacceptable. With a strategy that is valid and a scope that is not, the pre-fix route left the pool
    holding the new entries and the old scope — and flashed about neither. Asserting the untouched field
    is the point: a test that only checks the scope would pass on the half-applied write.
    """
    name = f"atomic-{uuid.uuid4().hex[:8]}"
    pid = _seed_profile(name, ShareScope.owner, _admin_id())
    with TestClient(app) as client:
        _login(client)
        status, _loc, flashes = _post(client, f"/virtual/{pid}", {
            "strategy": "preferred_order", "entries": "some-model\nother-model", "share_scope": BAD_SCOPE})
        assert status == 303
        _error_flash(flashes)
        row = _row(name)
        assert row.strategy == VirtualStrategy.any, "the strategy was written before the scope was refused"
        assert json.loads(row.entries_json) == [], "the entries were written before the scope was refused"
        assert row.share_scope == ShareScope.owner


# --------------------------------------------------------------------------- face 2: the silent swallow
def test_a_bogus_scope_on_update_is_refused_and_the_scope_unchanged():
    """The face that makes this a ticket rather than a status-code tidy-up.

    Measured pre-fix: `share_scope=everyone` answered 303 with **"Profile updated."**, and the row's
    `share_scope` was `all` before the request and `all` after. `if value in __members__:` is a guard
    whose else-branch is "do nothing", so the page confirmed a sharing change that had not happened.
    Both halves are asserted: the refusal, and the row being *deliberately* unchanged rather than
    unchanged as a side effect of a crash.
    """
    name = f"scope-{uuid.uuid4().hex[:8]}"
    pid = _seed_profile(name, ShareScope.all, _admin_id())
    with TestClient(app) as client:
        _login(client)
        status, _loc, flashes = _post(client, f"/virtual/{pid}", {
            "strategy": "any", "entries": "", "share_scope": BAD_SCOPE})
        assert status == 303
        message = _error_flash(flashes)
        assert BAD_SCOPE in message and SCOPE_SET in message, message
        assert _row(name).share_scope == ShareScope.all, "the row must be unchanged *and say why*"


def test_a_bogus_scope_on_create_is_refused_and_creates_no_pool():
    """Pre-fix, the create route replaced `everyone` with `owner` and flashed "created."

    So an operator who asked to share a pool with everyone got a private pool and a green light. Create
    is where a silent fallback is worse than on update: the object did not exist a moment ago, so
    nothing about it can be checked against a previous state later.
    """
    name = f"scopecreate-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _login(client)
        try:
            status, _loc, flashes = _post(client, "/virtual", {
                "name": name, "strategy": "any", "entries": "", "share_scope": BAD_SCOPE})
            assert status == 303
            message = _error_flash(flashes)
            assert BAD_SCOPE in message and SCOPE_SET in message, message
            assert _row(name) is None
        finally:
            _remove([name])


# --------------------------------------------------------------------------- the rule still works
def test_every_real_value_still_saves_on_both_routes():
    """The fix must not become a profile page that cannot save.

    All four strategies and all three scopes, so a guard that accidentally rejects one member — the
    `__members__` bug was exactly a name-vs-value confusion — cannot pass this module.
    """
    made = []
    with TestClient(app) as client:
        _login(client)
        try:
            for strategy in VirtualStrategy:
                name = f"ok-{strategy.value}-{uuid.uuid4().hex[:6]}"
                made.append(name)
                status, _loc, flashes = _post(client, "/virtual", {
                    "name": name, "strategy": strategy.value, "entries": "",
                    "share_scope": ShareScope.owner.value})
                assert status == 303, (strategy, status)
                _success_flash(flashes)
                assert _row(name).strategy == strategy, (strategy, _row(name).strategy)

            for scope in ShareScope:
                name = f"ok-{scope.value}-{uuid.uuid4().hex[:6]}"
                made.append(name)
                status, _loc, flashes = _post(client, "/virtual", {
                    "name": name, "strategy": "any", "entries": "", "share_scope": scope.value})
                assert status == 303, (scope, status)
                _success_flash(flashes)
                assert _row(name).share_scope == scope, (scope, _row(name).share_scope)

            row = _row(made[-1])
            _loc_status, _l, flashes = _post(client, f"/virtual/{row.id}", {
                "strategy": "fastest", "entries": "", "share_scope": ShareScope.owner.value})
            _success_flash(flashes)
            row = _row(made[-1])
            assert row.strategy == VirtualStrategy.fastest
            assert row.share_scope == ShareScope.owner
        finally:
            _remove(made)


def test_case_and_surrounding_space_are_read_as_the_value_they_mean():
    """#659's ruling applied to a form field: noise the caller cannot see is not a wrong value.

    `Fastest` was a 500 and `" all "` was silently dropped, both for a caller who had the right value
    the whole time. Tolerating them is what makes refusing `everyone` safe to ship: the refusal is now
    reserved for a request that really did name something that does not exist.
    """
    name = f"tol-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as client:
        _login(client)
        try:
            status, _loc, flashes = _post(client, "/virtual", {
                "name": name, "strategy": " FASTEST ", "entries": "", "share_scope": " All "})
            assert status == 303
            _success_flash(flashes)
            row = _row(name)
            assert row.strategy == VirtualStrategy.fastest, row.strategy
            assert row.share_scope == ShareScope.all, row.share_scope
        finally:
            _remove([name])


def test_a_blank_field_means_the_default_on_create_and_the_page_refuses_it_on_update():
    """#757: blank takes the default on create; on update a blanked mandatory field is the page's refusal.

    Pre-#757 a whitespace value was a 500 on *both* routes (whitespace survives `Form`, so it reached
    the bare constructor). Then create kept its default and update left the row be — silence read as
    "whatever the field's own default is". #755's sweep made the mandatory form fields refuse a blank
    with the page's own sentence, and #757's ruling brought `strategy` on the update route into that
    sweep: it is mandatory there — create applies its default, update refuses — so a cleared or
    whitespace-only box answers `strategy: Field required` and writes nothing, as loud as #660 required
    and in #745's shape. `share_scope` is *not* mandatory on this form; it has a default, so a blank
    scope on update still leaves the column be — the no-quiet-narrowing half this test keeps.
    """
    created, held = f"blank-new-{uuid.uuid4().hex[:8]}", f"blank-held-{uuid.uuid4().hex[:8]}"
    pid = _seed_profile(held, ShareScope.all, _admin_id(), strategy=VirtualStrategy.preferred_order)
    with TestClient(app) as client:
        _login(client)
        try:
            status, _loc, flashes = _post(client, "/virtual", {
                "name": created, "strategy": "   ", "entries": "", "share_scope": "   "})
            assert status == 303
            _success_flash(flashes)
            row = _row(created)
            assert row.strategy == VirtualStrategy.any, "blank on create takes the pool default"
            assert row.share_scope == ShareScope.owner, "blank on create takes the scope default"

            status, _loc, flashes = _post(client, f"/virtual/{pid}", {
                "strategy": "  ", "entries": "", "share_scope": ShareScope.all.value})
            assert status == 303
            assert _error_flash(flashes) == "strategy: Field required"
            row = _row(held)
            assert row.strategy == VirtualStrategy.preferred_order, "the refusal rewrote the strategy"
            assert row.share_scope == ShareScope.all, "the refusal touched the sharing"

            status, _loc, flashes = _post(client, f"/virtual/{pid}", {
                "strategy": "fastest", "entries": "", "share_scope": " "})
            assert status == 303
            _success_flash(flashes)
            row = _row(held)
            assert row.strategy == VirtualStrategy.fastest, "the named field was written"
            assert row.share_scope == ShareScope.all, "blank on update must not quietly narrow sharing"
        finally:
            _remove([created, held])


# --------------------------------------------------------------------------- drift guard
ENUM_CONSTRUCTORS = {"ShareScope", "VirtualStrategy", "NodeType", "ConnectMode", "ModelAccessMode"}


def test_no_admin_form_handler_constructs_an_enum_from_raw_input():
    """Every enum built from a form value in `web.py` goes through the guard, or this test is red.

    A field this guard forgets is a 500 page or a silent fallback waiting on a crafted or stale post,
    and nothing in the test suite would notice until someone hits it in a live panel — the same
    invisible-drift failure #658's guard exists for, on the other door. So read the module's own syntax
    rather than trusting this comment: an `Enum(value)` call is allowed only inside `_enum_choice`
    itself, or inside a `try` (the server form's #141 guard, which is the pattern being shared).

    Attribute reads — `ShareScope.owner`, `VirtualStrategy.any` — are not calls and are not matched:
    a constant cannot name a value the browser sent.
    """
    import ast
    import inspect

    from buncha_ai.admin import web

    source = inspect.getsource(web)
    tree = ast.parse(source)

    allowed_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for stmt in node.body:
                allowed_lines.update(range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_enum_choice":
            allowed_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))

    unguarded = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id not in ENUM_CONSTRUCTORS or not node.args:
            continue
        if node.lineno not in allowed_lines:
            unguarded.append((node.func.id, node.lineno))
    assert not unguarded, (
        "these enum casts take a value straight from a form field with nothing around them; "
        f"route them through _enum_choice: {unguarded}")
