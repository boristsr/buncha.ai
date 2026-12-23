"""**#745: a numeric box on the admin forms refuses like the REST door, and never clamps quietly.**

Two SSR forms take a number from a text input and mishandled a value the input should not have sent,
and neither mishandling was the refusal this surface had already decided. Measured on `devnext` before
the fix, with `TestClient` and an admin session (the tables are in the ticket):

* **a non-integer answered FastAPI's JSON 422.** `max_concurrent`, `max_uses` and `expires_in_days`
  were typed `int` in the handler signature, so a *cleared* box — which a browser really does send, and
  which `<input type=number>` also sends for `1e2` — produced
  `{"detail":[{"type":"int_parsing","loc":["body","max_concurrent"],…}]}` as the page: no card, no
  flash, nothing naming the field in words. The same card answered a bogus `share_scope` with
  `Unknown share scope 'everyone'.`, and the tokens page answered a bogus `expires_in_days` with a flash
  quoting pydantic (`_parse_token_expiry`, #60's "a browser post and a JSON body refuse the same value
  with the same words"). The control groups are in this file, because a fix that broke them is worse.
* **an out-of-range integer saved behind a success flash.** `max_concurrent=0` flashed **"Server
  updated."** and stored 1; `65` stored 64; invite `max_uses=0` became 1 use and `5000` became 1000,
  and the flash quoted the clamped number as if it had been asked for. On the same router, on the same
  build, `PATCH /admin/api/v1/servers/{id} {"max_concurrent": 0}` answers 422 "Input should be greater
  than or equal to 1", and `POST /admin/api/v1/invite-codes {"expires_in_days": 99999}` answers 422
  naming 365. #660 called a silent fallback on a settings field exactly the wrong thing; #661 removed
  this shape from the Costs page. (#697 has since ruled that `0` means **unlimited**, so it is no
  longer a refusal on either door — `tests/test_unlimited_concurrency.py` covers what it does now, and
  the refusals here are the values the door still refuses.)

The fix is one helper, `_form_number`, that validates the field through the *same pydantic model the
REST door uses*, so the sentence is the door's and a bound that moves in `schemas/admin.py` moves the
flash with it. These tests therefore assert the flash's text, not just that a flash appeared, and read
the row back after every refusal: a refusal that also wrote the row is the failure #660's headline case
was, and it is invisible to a test that stops at the status code.

Requiredness is the part that is easy to break while fixing this, and FastAPI 0.165 makes it sharper
than it looks: an **empty** form value is reported as `missing`, so a box the operator cleared arrives
at the handler exactly like a field the request never contained. Both are then the field's binding —
for the card's cap, a required value, so it is refused loudly with the door's `Field required`
sentence rather than silently keeping the old cap (this card writes replace semantics for every field
it renders); for the invite limits, the model's default, which is what the REST door does with a limit
it was not given. In neither case is the answer a page of JSON, and the invite flash now names both
numbers it applied, so a default is stated rather than assumed.
"""
from __future__ import annotations

import ast
import asyncio
import html as _html
import os
import pathlib
import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, InviteCode, NodeType, Server, ShareScope, User
from buncha_ai.schemas.admin import MAX_CONCURRENT_CEILING

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
WEB_PY = (pathlib.Path(__file__).resolve().parent.parent
          / "packages" / "router" / "src" / "buncha_ai" / "admin" / "web.py")

# What an unparseable value answers on the REST door, quoted rather than re-derived so a change to
# pydantic's wording is a deliberate act rather than a drift nobody noticed.
NOT_AN_INT = "max_concurrent: Input should be a valid integer, unable to parse string as an integer"
INVITE_NOT_AN_INT = (
    "max_uses: Input should be a valid integer, unable to parse string as an integer")
EXPIRES_NOT_AN_INT = (
    "expires_in_days: Input should be a valid integer, unable to parse string as an integer")
# The card's cap is mandatory, so an empty or omitted one is the door's `missing` sentence.
CAP_REQUIRED = "max_concurrent: Field required"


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


def _csrf(client: TestClient, page: str = "/servers") -> str:
    client.get(page)
    return client.cookies.get("lr_csrf")


def _flashes(client: TestClient, path: str) -> list[tuple[str, str]]:
    """Every flash banner on the page the redirect landed on, as (category, text)."""
    html = client.get(path).text
    out = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>', html, re.S):
        text = _html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        out.append((match.group(1), re.sub(r"\s+", " ", text).strip()))
    return out


def _error_flash(client: TestClient, path: str) -> str:
    errors = [text for category, text in _flashes(client, path) if category == "error"]
    assert errors, f"expected an error flash on {path}"
    return " | ".join(errors)


def _success_flash(client: TestClient, path: str) -> str:
    successes = [text for category, text in _flashes(client, path) if category == "success"]
    assert successes, f"expected a success flash on {path}"
    return " | ".join(successes)


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None
            return row.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int, *, slots: int = 4) -> int:
    """Seed a machine directly, so the value being refused has a known starting point.

    `owner_id` is passed in rather than looked up inside: each helper here runs its own `asyncio.run`,
    and one nesting another is an error this module would hit before reaching the fix.
    """
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = Server(name=name, owner_id=owner_id, connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:59999", max_concurrent=slots,
                         node_type=NodeType.auto, share_scope=ShareScope.owner)
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return row.id

    return asyncio.run(_go())


def _server_cap(server_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            return (await s.get(Server, server_id)).max_concurrent

    return asyncio.run(_go())


def _card(server_id: int, client: TestClient, max_concurrent: str) -> tuple[int, str]:
    """POST the server card exactly as the page posts it, with one field changed."""
    r = client.post(f"/servers/{server_id}", data={
        "csrf_token": _csrf(client), "name": f"box-{server_id}", "display_name": "",
        "engine_url": "http://127.0.0.1:59999", "max_concurrent": max_concurrent,
        "node_type": "auto", "share_scope": "owner", "model_access_mode": "blocklist",
    }, follow_redirects=False)
    loc = r.headers.get("location") or "/servers"
    return r.status_code, loc


def _invite(client: TestClient, *, uses: str, days: str | None = "7") -> tuple[int, str]:
    """POST the invite form. `days=None` posts no `expires_in_days` field at all."""
    data = {"csrf_token": _csrf(client, "/users"), "name": "probe", "max_uses": uses}
    if days is not None:
        data["expires_in_days"] = days
    r = client.post("/users/invites", data=data, follow_redirects=False)
    return r.status_code, (r.headers.get("location") or "/users")


def _invite_count() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            return len((await s.exec(select(InviteCode))).all())

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the card
def test_a_valid_cap_still_saves_and_the_page_says_so():
    """The control: this is a guard on refusals, not a change of what a good value does."""
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server("box-valid", _admin_id(), slots=4)
        code, loc = _card(sid, c, "6")
        assert code == 303
        assert "Server updated" in _success_flash(c, loc)
        assert _server_cap(sid) == 6


def test_zero_is_a_cap_that_saves_rather_than_a_value_that_becomes_one():
    """#697: `0` means **no router-side limit**, so the card must store the 0 it was given.

    This is the one value whose meaning changed under this file: the card used to answer "Server
    updated." while storing 1, which was the lie #745 was filed for, and the door agreed by refusing
    it. Both doors now agree the other way. Asserted on the row rather than the flash because a
    successful flash is exactly what the old clamp also produced.
    """
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server("box-zero", _admin_id(), slots=4)
        code, loc = _card(sid, c, "0")
        assert code == 303
        assert "Server updated" in _success_flash(c, loc)
        assert _server_cap(sid) == 0


def test_a_cloud_provider_s_concurrency_is_a_cap_the_card_stores():
    """#995: with the ceiling at 64, "cap it at what my provider allows" had no answer.

    The maintainer's question named a cloud provider that answers ~2500 at once. Under the old bound that
    operator had two wrong choices: 64, which is a quarter of the machine and refuses the rest of the
    allowance the router itself was given, or 0, which #697 rules means *no ceiling at all* — so the
    provider's 429s arrive and the ledger blames the engine. The bound is 4096 now (`schemas/admin.py`
    says why that number and what it actually protects), and this pins the middle it opens: the number
    types, the page accepts it, the row stores it, and the REST door agrees.

    Asserted on the row and on the box, like every case here. The `max=` attribute matters as much as the
    schema: #745's whole point was that the card and the door must refuse the same values, and a bound
    that moves in one and not the other is that bug wearing the opposite face.
    """
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server("box-cloud", _admin_id(), slots=4)
        code, loc = _card(sid, c, "2500")
        assert code == 303
        assert "Server updated" in _success_flash(c, loc)
        assert _server_cap(sid) == 2500

        page = c.get("/servers").text
        assert f'max="{MAX_CONCURRENT_CEILING}"' in page, "the number box still refuses what the door takes"
        assert 'max="64"' not in page, "a second copy of the old ceiling is back in the markup"

        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": MAX_CONCURRENT_CEILING})
        assert r.status_code == 200, r.text
        assert _server_cap(sid) == MAX_CONCURRENT_CEILING


@pytest.mark.parametrize("bad", ["1e2", "1.5", "abc", "NaN", "0x4", "٤"])
def test_a_cap_the_box_cannot_mean_flashes_instead_of_showing_json(bad: str):
    """Every one of these was `{"detail":[{"type":"int_parsing"…}]}` rendered as a page.

    `1e2` is not a hypothetical attack: `<input type="number">` submits it for a typed `1e2`, so this
    is a keyboard, not a fuzzer. `٤` is an Arabic-Indic four, which a browser's own IME produces.
    """
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(f"box-int-{abs(hash(bad)) % 100000}", _admin_id(), slots=4)
        before = _server_cap(sid)
        code, loc = _card(sid, c, bad)
        assert code == 303, f"a bad cap answered {code}: the JSON page is back"
        assert NOT_AN_INT in _error_flash(c, loc)
        assert _server_cap(sid) == before, "a refusal wrote the row it refused"


def test_a_cleared_cap_is_refused_loudly_and_changes_nothing():
    """The box the operator emptied: it posts `""`, which FastAPI called `missing`.

    A cleared value is not "leave it alone" — this card writes replace semantics for every field it
    renders, so quietly keeping the old cap would be the silent success #660 refused. It is refused
    with the door's own `Field required` sentence, on the page, instead of a page of JSON.
    """
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server("box-cleared", _admin_id(), slots=4)
        code, loc = _card(sid, c, "")
        assert code == 303, f"a cleared cap answered {code}: the JSON page is back"
        assert CAP_REQUIRED in _error_flash(c, loc)
        assert _server_cap(sid) == 4


def test_a_card_that_posts_no_cap_at_all_is_still_refused():
    """#660's ruling kept in substance: an omitted cap is not quietly a success.

    The fix binds the field as `str | None`, which is exactly the change that could have made an absent
    cap mean "leave it alone". It must not: this route writes replace semantics for the whole card, so
    both an omitted and a cleared cap are refused and the row is untouched. What changed is where the
    refusal appears — the page's flash, not FastAPI's JSON body.
    """
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server("box-absent", _admin_id(), slots=4)
        r = c.post(f"/servers/{sid}", data={
            "csrf_token": _csrf(c), "name": f"box-{sid}", "display_name": "",
            "engine_url": "http://127.0.0.1:59999", "node_type": "auto",
            "share_scope": "owner", "model_access_mode": "blocklist",
        }, follow_redirects=False)
        assert r.status_code == 303
        assert CAP_REQUIRED in _error_flash(c, r.headers.get("location") or "/servers")
        assert _server_cap(sid) == 4


@pytest.mark.parametrize(("bad", "bound"), [
    ("-5", "greater than or equal to 0"),
    (str(MAX_CONCURRENT_CEILING + 1), f"less than or equal to {MAX_CONCURRENT_CEILING}"),
    ("9" * 30, f"less than or equal to {MAX_CONCURRENT_CEILING}"),
])
def test_a_cap_outside_the_rest_door_s_range_is_refused_not_clamped(bad: str, bound: str):
    """The headline: a cap the door refuses used to answer **"Server updated."** and store something else.

    The clamp and the REST door disagreed about the same field on the same router, and the page that
    disagreed was the one an operator is looking at while they type. `0` was this test's headline value
    until #697 ruled it means unlimited — a negative is what a cap refusal answers now, and it matters
    more than it did: the scheduler no longer clamps a non-positive value to 1, so a stored `-5` would
    read as no ceiling at all.
    """
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(f"box-range-{bad}", _admin_id(), slots=4)
        code, loc = _card(sid, c, bad)
        assert code == 303
        flash = _error_flash(c, loc)
        assert f"max_concurrent: Input should be {bound}" in flash, flash
        assert _server_cap(sid) == 4, "the clamp is still writing, behind a flash that says it refused"


def test_the_words_are_the_rest_door_s_words_for_the_same_value():
    """The parity #60 ruled, pinned on one value rather than asserted in a docstring.

    `_parse_token_expiry` hand-copies these sentences for one field; `_form_number` reads them off
    `ServerUpdate`, so this test is what keeps it honest — if someone reworded the flash locally, the
    two doors would drift apart again and nothing else would notice.
    """
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server("box-parity", _admin_id(), slots=4)
        _, loc = _card(sid, c, "-5")
        web = _error_flash(c, loc)
        rest = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": -5})
        assert rest.status_code == 422
        detail = rest.json()["detail"][0]["msg"]
        assert web == f"max_concurrent: {detail}", (web, detail)


# --------------------------------------------------------------------------- the invite form
def test_a_valid_invite_still_mints_and_quotes_both_numbers():
    """The control, and the ticket's third ask: the flash states what it actually applied.

    An operator who typed 300 days should read 300 days, not a sentence that leaves the expiry out and
    lets them discover it in the list later.
    """
    with TestClient(app) as c:
        _login(c)
        code, loc = _invite(c, uses="5", days="30")
        assert code == 303
        flash = _success_flash(c, loc)
        assert "valid for 5 sign-up(s)" in flash
        assert "expires in 30 day(s)" in flash


def test_omitting_an_invite_limit_keeps_the_default_the_page_renders():
    """A field the request omits is not a refusal: the page posts these defaults on every submit."""
    with TestClient(app) as c:
        _login(c)
        before = _invite_count()
        code, loc = _invite(c, uses="2", days=None)
        assert code == 303
        assert "expires in 7 day(s)" in _success_flash(c, loc)
        assert _invite_count() == before + 1


@pytest.mark.parametrize(("uses", "days", "expect"), [
    ("1e2", "7", INVITE_NOT_AN_INT),
    ("2.5", "7", INVITE_NOT_AN_INT),
    ("٤", "7", INVITE_NOT_AN_INT),
    ("1", "2.5", EXPIRES_NOT_AN_INT),
    ("0", "7", "max_uses: Input should be greater than or equal to 1"),
    ("5000", "7", "max_uses: Input should be less than or equal to 1000"),
    ("1", "0", "expires_in_days: Input should be greater than or equal to 1"),
    ("1", "99999", "expires_in_days: Input should be less than or equal to 365"),
])
def test_a_bad_invite_limit_refuses_and_mints_nothing(uses: str, days: str, expect: str):
    """No row, and no secret in a success flash.

    Every row here used to be a 303 with **"Invite code … created — valid for N sign-up(s)."** where N
    was the clamp, not the number typed. A code is a credential, so a half-accepted one is worse here
    than on the server card.
    """
    with TestClient(app) as c:
        _login(c)
        before = _invite_count()
        code, loc = _invite(c, uses=uses, days=days)
        assert code == 303
        assert expect in _error_flash(c, loc)
        assert _invite_count() == before, "a refused invite still created a working code"


def test_a_cleared_invite_limit_is_the_default_and_the_page_says_so():
    """What a cleared box can mean here, and why it is not a refusal.

    Measured against FastAPI 0.165: an empty form value is reported as `missing`, so a box the operator
    emptied arrives indistinguishable from a field the request never contained — there is no signal at
    the handler to refuse. The door's default therefore stands, exactly as
    `POST /admin/api/v1/invite-codes {}` answers a code of 1 use for 7 days. What changed is that the
    flash now quotes both numbers, so "the default, never questioned" is at least stated: before this,
    an emptied box minted a 1-use code and the success flash said nothing about the expiry at all.
    """
    with TestClient(app) as c:
        _login(c)
        before = _invite_count()
        code, loc = _invite(c, uses="", days="")
        assert code == 303
        flash = _success_flash(c, loc)
        assert "valid for 1 sign-up(s)" in flash and "expires in 7 day(s)" in flash
        assert _invite_count() == before + 1


# --------------------------------------------------------------------------- the drift guard
# Numeric form fields that are not read through `_form_number`, and why they may stay. `list[int]`
# arrives from checkboxes and the values are ones the page writes; the class is the same as the fields
# fixed here, so they are named rather than assumed safe.
NUMERIC_FORM_ALLOWLIST = {
    "servers_update.share_user_ids": "checkbox values the page writes",
    "virtual_create.share_user_ids": "checkbox values the page writes",
    "virtual_update.share_user_ids": "checkbox values the page writes",
}
# `model_params_copy.copy_from` was the fourth entry — "the row id from a select the page writes" — and
# #778 moved it onto `_form_number`, because a value the storage cannot hold used to reach the row lookup
# and answer a browser with 500. It is a text field now, so it belongs to the fixed set, not the allowlist.


def _form_annotations(source: str) -> dict[str, str]:
    """`handler.field` → its annotation, for every route argument whose default is a `Form(...)`."""
    out: dict[str, str] = {}
    for node in ast.parse(source).body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # Defaults line up with the *last* n arguments; zipping from the front mislabels every one of
        # them on a handler whose first parameters are `request` and a path id.
        defaulted = node.args.args[len(node.args.args) - len(node.args.defaults):]
        for arg, default in zip(defaulted, node.args.defaults, strict=True):
            if isinstance(default, ast.Call) and getattr(default.func, "id", "") == "Form":
                out[f"{node.name}.{arg.arg}"] = (
                    ast.unparse(arg.annotation) if arg.annotation else "")
    return out


def _numeric(annotations: dict[str, str]) -> set[str]:
    return {name for name, ann in annotations.items() if re.search(r"\b(int|float)\b", ann)}


def test_no_numeric_form_field_binds_to_a_number_without_a_reason():
    """A typed numeric `Form(...)` decides its own refusal, which is the whole defect.

    Binding `int` hands the malformed value to FastAPI, and FastAPI answers a browser with JSON. So any
    new numeric field must either be text plus `_form_number`, or be added to the allowlist above with
    the reason it is safe — the shape #660's guard used, for the same reason.
    """
    annotations = _form_annotations(WEB_PY.read_text(encoding="utf-8"))
    found = _numeric(annotations)
    unexplained = found - set(NUMERIC_FORM_ALLOWLIST)
    assert not unexplained, f"numeric form fields deciding their own refusals: {sorted(unexplained)}"
    stale = set(NUMERIC_FORM_ALLOWLIST) - found
    assert not stale, f"the allowlist claims fields this file no longer has: {sorted(stale)}"


def test_the_three_fixed_fields_are_text_and_the_guard_sees_a_planted_one():
    """Non-vacuous both ways: the fix is visible in the syntax, and a new typed field is noticed."""
    annotations = _form_annotations(WEB_PY.read_text(encoding="utf-8"))
    for field in ("servers_update.max_concurrent", "users_create_invite.max_uses",
                  "users_create_invite.expires_in_days"):
        assert annotations[field] in ("str", "str | None"), \
            f"{field} is still bound as {annotations[field]!r}"
    assert {"servers_update.share_user_ids", "virtual_create.share_user_ids",
            "virtual_update.share_user_ids"} <= _numeric(annotations), \
        "the parser has to see the fields the allowlist covers, or it guards nothing"
    # #778: read in the handler now, so the guard must see it as text and the allowlist must not claim it.
    assert annotations["model_params_copy.copy_from"] in ("str", "str | None"), \
        f"copy_from is bound as {annotations['model_params_copy.copy_from']!r} again"

    # Appended at module level: a parameter with a default cannot be inserted in front of the
    # handler's `request: Request`, and a source that does not parse would make the guard pass by
    # crashing rather than by seeing.
    planted = _form_annotations(WEB_PY.read_text(encoding="utf-8") + (
        "\n\nasync def planted_handler(numeric_field: int = Form(default=1)) -> None:\n"
        "    pass\n"))
    assert "planted_handler.numeric_field" in _numeric(planted), \
        "the guard would not notice a new typed numeric field"
