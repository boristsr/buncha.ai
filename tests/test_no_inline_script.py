"""#281 commit 2: nothing a page needs is written inside the page.

A strict `script-src 'self'` — the policy this ticket's next commit serves — refuses an inline
`<script>` block and refuses an inline event-handler attribute. Both were in use: ten inline blocks
(`base.html` five, then `keys_config.html`, `models.html`, `settings.html`, `signup.html`,
`virtual.html`) and fifteen inline handlers — six Settings Reset buttons calling a global
`resetSetting()` through `onclick`, and nine destructive forms carrying
`onsubmit="return confirm('…')"`.

The risk in moving them is not the CSP, it is losing a control silently. A revoke button whose
confirmation stops firing looks exactly like a revoke button whose confirmation was never asked for,
and a pool editor that never runs leaves a form submitting something else. So this file pins three
things, in that order:

* **no page serves inline JavaScript**, in the rendered HTML and in the template source — a template
  that reintroduces one is a page that breaks the moment the policy lands, not a lint complaint;
* **what moved is still there**, in a file the page that needs it loads, with the markup side of each
  affordance still in the markup (`data-copy`, `data-reset-setting`, `data-confirm`,
  `data-min-password-len`) so the page still says what a button does;
* **the order the scripts load in is the order they ran in**, because two of these behaviours *are* an
  order: the theme must resolve before the stylesheet applies (#153's no-flash contract) and `ui.js`
  must run after `base.js` has moved the tables and stamped the local times (#219's binding).

No browser runs under `TestClient`, so what is asserted about a script is what it does with the markup
it is given — the delegation, the attribute it reads, the sentence it asks — not a rendered page's
behaviour.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import uuid
from html.parser import HTMLParser
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_admin_token, generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    ModelAccessMode,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.names import countered, is_generated_name, suggested_server_name
from buncha_ai.security import MIN_PASSWORD_LEN, hash_password
from buncha_ai.settings_runtime import clear_runtime_setting, set_runtime_setting

# Long set (#354): 6.2 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
# What the seeded accounts in this file get as a password: any value above the minimum works, and one
# constant keeps `_seed` and the test that signs in as a seeded account honest about the same account.
USER_PASS = "passw0rd123"

TEMPLATE_DIR = (pathlib.Path(__file__).resolve().parents[1]
                / "packages/router/src/buncha_ai/templates")
STATIC_DIR = (pathlib.Path(__file__).resolve().parents[1]
              / "packages/router/src/buncha_ai/static")

# The pages that need a session. `/` is the dashboard, taken signed in: it is the page with a nav
# drawer, a table and a graph, which is what `base.js` drives.
ADMIN_PAGES = ("/", "/servers", "/keys", "/tokens", "/models", "/model-params", "/model-costs",
               "/virtual", "/analytics", "/requests", "/settings", "/users", "/profile", "/peers")
# A page whose confirmation or copy button this ticket moved, and which needs a row to exist.
KEY_CONFIG_PAGE = "/keys/{id}/config"
SERVER_EDITS_PAGE = "/servers/{id}/edits"

# Which page may load which script. A shared chrome file belongs on every page; a widget's script
# belongs only on the page with the widget, or every page pays for parsing it.
SHARED_SCRIPTS = ("/static/theme.js", "/static/base.js", "/static/ui.js")
PAGE_SCRIPTS = {
    "/static/dashboard.js": ("/",),
    "/static/share-picker.js": ("/servers", "/virtual"),
    "/static/settings.js": ("/settings",),
    "/static/signup.js": ("/signup",),
    "/static/pool-editor.js": ("/virtual",),
}

_SCRIPT_RE = re.compile(r"<script([^>]*)>(.*?)</script>", re.S)
_JINJA_COMMENT_RE = re.compile(r"\{#.*?#\}", re.S)


DEAD_ENGINE = "http://127.0.0.1:9/"


async def _free_generated_name(session: Any, suggestion: str) -> str:
    """A generated server name nobody holds yet.

    The rename confirmation only exists on a name the router offered (#220 — a hand-typed name is a
    deliberate choice and gets no dice), so seeding `nomove-srv-1` would render a card with no rename
    form and this file would quietly stop covering it. Names are unique among live servers globally,
    hence the counter.
    """
    name = suggestion
    for counter in range(2, 40):
        if (await session.exec(select(Server).where(Server.name == name))).first() is None:
            return name
        name = countered(suggestion, counter)
    raise AssertionError(f"no free generated name in 38 attempts from {suggestion}")


def _seed(tag: str) -> dict[str, int]:
    """A small world, because most of these controls only render where a row makes them meaningful.

    Written directly rather than through the UI: these pages are here for their markup, and a form is
    the same form whatever produced the row behind it. Each row exists for a specific control this
    ticket moved — the rename confirm needs a *generated* name (#220), the copy button needs a model
    id, `time.ts` needs a request, the users page's asymmetry needs an inactive account beside the
    active one. A page with no rows would render neither the control nor its absence, so it would
    prove nothing either way.

    Nothing here is a settings override: the Settings page shows a Reset button only on an overridden
    row, and that test writes and clears its own two overrides rather than leaving any for the rest of
    the suite's shared database.
    """
    async def _go() -> dict[str, int]:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None, "the bootstrap admin is missing"
            name = await _free_generated_name(session, suggested_server_name())
            assert is_generated_name(name), "a hand-typed name renders no rename form"
            server = Server(owner_id=admin.id, name=name, connect_mode=ConnectMode.direct,
                            engine_url=DEAD_ENGINE, share_scope=ShareScope.owner,
                            protocols_json=json.dumps([]),
                            model_access_mode=ModelAccessMode.blocklist,
                            model_selection_json=json.dumps([]))
            session.add(server)
            key = ClientKey(user_id=admin.id, name=f"nomove-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-nmv")
            session.add(key)
            # A disabled account too: the users page's enable/disable form confirms on one half only,
            # and that asymmetry is only visible when both states are on the page.
            off_name = f"nomove-user-{tag}"
            off = User(username=off_name, password_hash=hash_password(USER_PASS),
                       is_active=False)
            session.add(off)
            # #347: the Tokens page's revoke form renders per row, so a page with no token renders no
            # confirmation to check — and `/users` carries the mint-for-another form on every account
            # row, which needs a live account beside it. One credential of each shape is enough.
            session.add(AdminApiToken(user_id=admin.id, created_by=admin.id,
                                      name=f"nomove-token-{tag}",
                                      token_hash=hash_token(generate_admin_token())))
            await session.commit()
            # Re-read by name rather than refreshing the instances: after a commit the objects this
            # session added are expired, and reading the row back is what the page will do anyway.
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            row = (await session.exec(select(ClientKey).where(ClientKey.name == key.name))).first()
            assert srv is not None and row is not None and srv.id and row.id
            session.add(ServerModel(server_id=srv.id, model_id=f"nomove-model-{tag}"))
            session.add(RequestLog(
                ts=utcnow(), model_requested=f"nomove-model-{tag}",
                model_resolved=f"nomove-model-{tag}", user_id=admin.id, key_id=row.id,
                server_id=srv.id, status=200, latency_ms=120, prompt_tokens=11,
                completion_tokens=7, cached_tokens=0,
            ))
            await session.commit()
            return {"server": srv.id, "key": row.id, "off": off_name}

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    _login_as(client, ADMIN_USER, ADMIN_PASS)


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    client.post("/login", data={"username": username, "password": password,
                                "csrf_token": csrf}, follow_redirects=False)


def _pages() -> dict[str, str]:
    """Every HTML page the router answers, signed in where a page needs it.

    `/login` and `/signup` are read signed out on a second client: signing in redirects them, and the
    page worth reading is the form. `/signup` is also the page that carries `signup.js`, so reading
    the redirect target would prove nothing.

    The world is seeded per call rather than once for the file: `conftest` tombstones every active
    server after each test (the active-scoped name index) and rebuilds the schema per module, so rows
    seeded once would be gone or tombstoned by the second test. A tombstoned server renders no card, so
    the rename and delete confirmations, the copy button and the request row would simply stop
    appearing — and a page with nothing on it reads as a pass.
    """
    with TestClient(app) as c:
        _login(c)                      # first request runs startup, which bootstraps the admin
        info = _seed(uuid.uuid4().hex[:8])
        pages = {path: c.get(path).text for path in ADMIN_PAGES}
        for template, row in ((KEY_CONFIG_PAGE, info["key"]), (SERVER_EDITS_PAGE, info["server"])):
            path = template.format(id=row)
            pages[path] = c.get(path).text
    with TestClient(app) as anon:
        pages["/login"] = anon.get("/login").text
        pages["/signup"] = anon.get("/signup").text
    return pages


class _TagCollector(HTMLParser):
    """Every tag and attribute the page actually serves.

    A regex cannot do this reliably here: the `title` attributes on the per-server table quote
    `server/model` placeholders, so a pattern over the raw HTML sees angle brackets that are text, not
    tags. The parser sees the attributes a browser would see.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, {k: (v or "") for k, v in attrs}))


def _tags(html: str) -> list[tuple[str, dict[str, str]]]:
    collector = _TagCollector()
    collector.feed(html)
    return collector.tags


def _script(name: str) -> str:
    return TestClient(app).get(f"/static/{name}").text


def _scripts_in(html: str) -> list[str]:
    return re.findall(r'<script src="([^"]+)"', html)


# --------------------------------------------------------------------------- nothing inline
def test_no_page_serves_an_inline_script():
    """Every `<script>` on every page is a file. This is the property #281's CSP commit depends on."""
    for path, html in _pages().items():
        inline = [body for attrs, body in _SCRIPT_RE.findall(html) if "src=" not in attrs]
        assert not inline, f"{path} serves {len(inline)} inline script block(s)"


def test_no_page_serves_an_inline_event_handler():
    """`onclick` and `onsubmit` are inline JavaScript too — and these were the dangerous ones.

    The nine `onsubmit` attributes were confirmations on revoke, delete, disable and global sign-out.
    Under a strict policy they stop firing with nothing visible to indicate it: the button still
    submits, it just no longer asks. They are `data-confirm` now, answered by one delegated handler.
    """
    for path, html in _pages().items():
        handlers = [f"{tag}.{name}" for tag, attrs in _tags(html)
                    for name in attrs if name.lower().startswith("on")]
        assert not handlers, f"{path} still carries inline handlers: {handlers}"


def test_no_template_carries_inline_javascript_of_any_kind():
    """The source, not only the pages this run renders: every template is a page some route answers.

    Jinja comments are stripped first — several of them quote the `onsubmit="return confirm('…')"`
    they replaced, which is prose about the old markup rather than markup.
    """
    for template in sorted(TEMPLATE_DIR.glob("*.html")):
        source = _JINJA_COMMENT_RE.sub("", template.read_text(encoding="utf-8"))
        blocks = _SCRIPT_RE.findall(source)
        assert all("src=" in attrs for attrs, _body in blocks), (
            f"{template.name} has a <script> block with no src")
        assert not re.search(r"<[a-zA-Z][^>]*\son[a-z]+\s*=", source), (
            f"{template.name} has an inline on… handler attribute")


def test_no_page_keeps_a_fragment_of_what_moved():
    """A half-moved page behaves two ways, so nothing of the old inline code is left in the HTML."""
    moved = ("function resetSetting", 'localStorage.getItem("lr-theme")',
             "addEventListener('input', markDirty)", "navigator.clipboard.writeText",
             "return confirm(", "var min = ")
    for path, html in _pages().items():
        for gone in moved:
            assert gone not in html, f"{path} still carries part of a moved script: {gone!r}"


# --------------------------------------------------------------------------- the files that replaced them
def test_every_script_a_page_loads_exists_and_is_served():
    """A `<script src>` pointing at nothing is a page with a silently dead control."""
    with TestClient(app) as c:
        for path, html in _pages().items():
            for src in _scripts_in(html):
                assert src.startswith("/static/"), f"{path} loads {src}, which is not a static asset"
                assert (STATIC_DIR / src[len("/static/"):]).is_file(), (
                    f"{path} loads {src}, which is not on disk")
                served = c.get(src)
                assert served.status_code == 200, f"{src} answers {served.status_code}"
                assert len(served.text) > 120, f"{src} is served too short to be the wiring"
                assert "{" in served.text and "}" in served.text, f"{src} is not JavaScript"


def test_a_page_loads_only_the_scripts_it_needs():
    """The chrome is everywhere; a widget's script is only where the widget is.

    The pool editor is 200 lines driving one widget on one page. Loading it on every page would make
    ten pages parse an editor they have nothing to edit, on a ticket whose point is page weight too.
    """
    pages = _pages()
    for src, allowed in PAGE_SCRIPTS.items():
        for path, html in pages.items():
            loaded = f'src="{src}"' in html
            assert loaded == (path in allowed), (
                f"{path} {'loads' if loaded else 'does not load'} {src}; it is allowed on {allowed}")
    for path, html in pages.items():
        for src in SHARED_SCRIPTS:
            assert f'src="{src}"' in html, f"{path} does not load the shared {src}"


def test_the_scripts_load_in_the_order_that_makes_them_work():
    """Two of these behaviours *are* an order, so the order is a contract and not a preference.

    theme.js before the stylesheet is #153's no-flash guarantee — a script blocks parsing where it
    sits, so `data-theme` is on the document before the CSS applies. ui.js after base.js is #219's:
    base.js wraps tables in `.table-scroll` and stamps local times into `title` attributes (#40), and
    ui.js binds and reads what that produced.
    """
    for path, html in _pages().items():
        assert html.index("/static/theme.js") < html.index("/static/style.css"), (
            f"{path}: the theme resolves after the stylesheet, which is the flash #153 removed")
        assert html.index("/static/base.js") < html.index("/static/ui.js"), (
            f"{path}: ui.js runs before base.js has moved the tables and stamped the times")
        assert html.index('id="tooltip"') < html.index("/static/ui.js"), (
            f"{path}: ui.js runs before the element it drives exists")


def test_no_page_loads_a_script_twice():
    """An external load is easier to repeat by accident than an inline block was."""
    for path, html in _pages().items():
        loads = _scripts_in(html)
        assert len(loads) == len(set(loads)), f"{path} loads {loads} more than once"


# --------------------------------------------------------------------------- what each moved piece still does
def _template_confirms(template: str) -> list[str]:
    """Every confirmation sentence a template still carries, as the row's own markup.

    Read from the source rather than a rendered page, because two of these forms only exist on a row
    this file does not seed (a pending invite, a virtual profile) and a form that renders only when a
    row is present is still a form that must carry its prose. The Jinja is kept: the sentence travels
    with `{{ u.username }}`, so a hardcoded generic would not match.
    """
    source = _JINJA_COMMENT_RE.sub("", (TEMPLATE_DIR / template).read_text(encoding="utf-8"))
    return re.findall(r'data-confirm="([^"]*)"', source)


def test_every_confirmation_that_was_inline_is_now_attribute_markup() -> None:
    """The nine `onsubmit="return confirm('…')"` strings, sentence for sentence, as `data-confirm`.

    Comparing the sentences rather than counting the attributes is the point: a rewrite into a generic
    "Are you sure?" would keep the count and lose the judgement, which is exactly what an operator
    reading a delete button needs (#247's sign-out names what it does *not* touch, #140's delete says
    the metrics are kept, #220's rename says clients must change their config).
    """
    expected = {
        # #353 wrapped this one in `{% trans %}`, so the attribute carries the trans block rather than
        # the bare sentence: the name still travels with the question, which is what this guard is for.
        # The other eight sit in templates Phase 1 has not wrapped yet, so they stay literal.
        "keys.html": ["{% trans name=k.name %}Revoke {{ name }}?{% endtrans %}"],
        # #391 wrapped both, so the attributes carry their trans blocks rather than the bare sentences —
        # the same shape `keys.html` above and `users.html` / `virtual.html` below. What the guard asks
        # is unchanged and still holds: the rename question names the id a client has to change, and the
        # delete question names what is *not* destroyed, which is the judgement an operator makes while
        # their hand is on the button. The server name now reaches each sentence as `%(name)s` rather
        # than an inline `{{ s.name }}`, which is what lets a locale move it within the sentence at all.
        "servers.html": ["{% trans name=s.name %}Rename {{ name }} to a new generated name? Clients "
                         "that address {{ name }}/<model> must change it.{% endtrans %}",
                         "{% trans name=s.name %}Delete server {{ name }}? Its metrics and history "
                         "are kept.{% endtrans %}"],
        "settings.html": ["{% trans %}Reset all settings to their environment defaults?{% endtrans %}",
                          "{% trans trimmed %}Sign every browser session out? Your own session ends too. "
                          "Client keys, admin API tokens and tunnel agent connections keep working."
                          "{% endtrans %}"],
        # #391 wrapped all three, so each attribute carries its trans block rather than the bare
        # sentence — the same shape `keys.html` above. What the guard asks is unchanged and still
        # holds: the name of the thing being acted on travels inside the question, so a locale that
        # reorders the sentence cannot separate the verb from its object. The username now reaches
        # the sentence as `%(name)s` instead of an inline `{{ u.username }}`, which is what lets a
        # translation move it at all.
        "users.html": ["{% trans name=u.username %}Disable {{ name }}? Their servers leave routing "
                       "and their client keys are refused, and they cannot create or enable "
                       "anything new. Nothing is written to their servers, so reactivating "
                       "brings back exactly what they had enabled. They still sign in and manage "
                       "what they own.{% endtrans %}",
                       "{% trans name=u.username %}Delete {{ name }}? Their keys are revoked, their "
                       "servers and virtual models are tombstoned, and request history is kept. "
                       "It cannot be restored.{% endtrans %}",
                       "{% trans name=inv.name or inv.code %}Expire invite {{ name }} now?{% endtrans %}"],
        # #391 wrapped this one too, so the attribute carries the trans block rather than the bare
        # sentence — the same shape `keys.html` above. The public id still travels with the question,
        # which is what this guard is for: `Delete profile X?` names the profile being destroyed, and
        # a locale that reorders the sentence cannot lose the name.
        "virtual.html": ["{% trans name=public %}Delete virtual model {{ name }}?{% endtrans %}"],
        # #294 added the tenth: an account erasing itself asks in the attribute and explains on the
        # page, so the question here is short and the consequence is the paragraph above it.
        # #391 wrapped it with `{{ _(...) }}` rather than `{% trans %}` — a one-line sentence with no
        # interpolation reads clearer that way — so the attribute carries the call, exactly as
        # `keys.html` above carries its trans block. The sentence is unchanged either way, which is
        # all this guard has ever asked.
        "profile.html": ["{{ _('Delete this account? It cannot be restored.') }}"],
    }
    for template, sentences in expected.items():
        found = _template_confirms(template)
        for sentence in sentences:
            assert sentence in found, f"{template} lost the confirmation {sentence[:40]!r}…"
        assert not re.search(r"onsubmit=", _JINJA_COMMENT_RE.sub("",
                              (TEMPLATE_DIR / template).read_text(encoding="utf-8"))), template


def test_a_confirmation_is_markup_and_one_handler_answers_it():
    """On the pages where those forms render, the sentence is an attribute and `ui.js` asks it.

    The wording sits on the form as `data-confirm` — readable in the HTML, assertable, and inert
    without JavaScript, exactly as the handler string was inert when JavaScript was off — and one
    document-level submit handler asks it and prevents the submit when the answer is no.
    """
    expect = {
        "/keys": ("Revoke ",),
        # #347: a token's value cannot be read back (#247), so both of its acts ask first — revoking
        # says the agent dies on its next call, minting says the value prints once.
        "/tokens": ("Revoke ",),
        "/servers": ("Delete server ", "Rename "),
        # #822 removed the mint form from this page with the hand-out, so its confirmation left
        # too; the two destructive acts here still ask.
        "/users": ("Disable ", "Delete "),
        "/settings": ("Reset all settings to their environment defaults?",
                      "Sign every browser session out?"),
    }
    pages = _pages()
    for path, needles in expect.items():
        html = pages[path]
        confirmed = [attrs["data-confirm"] for tag, attrs in _tags(html)
                     if tag == "form" and "data-confirm" in attrs]
        assert confirmed, f"{path} has a destructive form with no confirmation left"
        for needle in needles:
            assert any(needle in message for message in confirmed), (
                f"{path} lost the confirmation that contains {needle!r}")

    script = _script("ui.js")
    assert 'form[data-confirm]' in script, "the delegated handler no longer selects confirmed forms"
    assert "window.confirm(" in script
    handler = script[script.index("form[data-confirm]"):script.index("form[data-confirm]") + 400]
    assert "e.preventDefault()" in handler, "answering no does not stop the submit"


def test_only_the_active_state_of_a_toggle_action_needs_asking():
    """Users' enable/disable form confirms only on the half that destroys something.

    The template carried `{% if u.is_active %}` around the handler: disabling an account disables its
    live servers, enabling one destroys nothing. The attribute keeps that asymmetry, so an enable
    button does not start asking a question it never asked.
    """
    pages = _pages()
    forms = [attrs for tag, attrs in _tags(pages["/users"])
             if tag == "form" and "toggle-active" in attrs.get("action", "")]
    assert forms, "the enable/disable form is not on the users page"
    asked = [attrs for attrs in forms if "data-confirm" in attrs]
    assert asked and len(asked) < len(forms), "both halves of the toggle now ask, or neither does"


def test_the_prose_asks_about_the_thing_being_destroyed():
    """The sentences survive as sentences, not as a generic "are you sure".

    #247's sign-out confirm names what it does *not* touch — keys, tokens and tunnel connections keep
    working — because an operator reaching for that button mid-rotation needs to know inference
    continues. #140's delete says the metrics and history are kept. Losing the wording would take the
    judgement out of the button while leaving the button looking the same.
    """
    pages = _pages()
    assert "Client keys, admin API tokens and tunnel agent connections keep working" in pages["/settings"]
    assert "Its metrics and history are kept" in pages["/servers"]
    assert "Their keys are revoked, their servers and virtual models are tombstoned, and request " \
        "history is kept. It cannot be restored" in pages["/users"]
    # #292 rewrote the disable confirmation, because the sentence it told was false: nothing is
    # written to the account's servers, and the account does not lose its own pages.
    assert "Nothing is written to their servers, so reactivating brings back exactly what they had " \
        "enabled" in pages["/users"]
    assert "They still sign in and manage what they own" in pages["/users"]
    # #294: the same facts said to the account itself, on its own page — the erasure is not something
    # an administrator has to do on somebody's behalf. `_pages()` reads every page as the bootstrap
    # admin, who is the only active admin, so that page shows the lockout constraint and no control at
    # all (also pinned here). The prose below has to be read as an account that *can* erase itself: the
    # seeded one is deactivated, which is #292's point — a parked account is exactly who needs this.
    assert "This is the only active admin account" in pages["/profile"]
    assert "/profile/delete" not in pages["/profile"]
    with TestClient(app) as own:
        _login_as(own, _seed(uuid.uuid4().hex[:8])["off"], USER_PASS)
        own_profile = own.get("/profile").text
    assert 'action="/profile/delete"' in own_profile
    assert "Your keys are revoked, your servers and virtual models are tombstoned, and request " \
        "history is kept" in own_profile
    assert "This cannot be undone" in own_profile


def test_the_reset_buttons_say_which_key_they_reset():
    """`onclick="resetSetting('{{ f.key }}')"` became `data-reset-setting="{{ f.key }}"`.

    Which setting a button resets is a fact about the row, so it stays in the row. The sentence asking,
    and the POST it builds against `#reset-one`, are in `/static/settings.js`.

    A Reset button renders only on an overridden row, so this writes two overrides through the app's
    own write path and clears them again: leaving a `Setting` row behind would change the queue or
    pin behaviour of every later test in this suite's shared database.
    """
    overridden = {"log_level": "warning", "pin_ttl_s": 120}
    try:
        for key, value in overridden.items():
            asyncio.run(set_runtime_setting(key, value))
        html = _pages()["/settings"]
    finally:
        for key in overridden:
            asyncio.run(clear_runtime_setting(key))

    buttons = [attrs["data-reset-setting"] for tag, attrs in _tags(html)
               if tag == "button" and "data-reset-setting" in attrs]
    assert set(buttons) == set(overridden), (
        f"Reset buttons on {sorted(buttons)}, overridden rows are {sorted(overridden)}")
    assert len(buttons) == len(set(buttons)), "one key offers two Reset buttons"
    assert 'id="reset-one"' in html, "the POST target the buttons reuse is gone"

    script = _script("settings.js")
    assert "/settings/reset/" in script, "the script no longer builds the reset URL"
    assert "window.confirm(" in script, "the reset stopped asking"
    assert 'getElementById("reset-one")' in script


def test_the_password_length_is_written_once_and_read_twice():
    """signup used to interpolate `MIN_PASSWORD_LEN` into a script; now the input carries it once.

    The browser enforces `minlength` and the script writes its sentence from the same attribute, so the
    explanation cannot disagree with the constraint — and no template value reaches a script, which is
    what an external file makes possible at all.
    """
    html = _pages()["/signup"]
    pw = next(attrs for tag, attrs in _tags(html)
              if tag == "input" and attrs.get("name") == "password")
    assert pw["minlength"] == str(MIN_PASSWORD_LEN)
    assert pw["data-min-password-len"] == str(MIN_PASSWORD_LEN)

    script = _script("signup.js")
    assert "data-min-password-len" in script, "the script no longer reads the attribute"
    # Comments are excluded because they name tickets — `#281` contains the digit this asserts absent.
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("//"))
    assert str(MIN_PASSWORD_LEN) not in code, "the script froze a value that is a setting"


def test_the_copy_button_has_one_implementation_for_two_shapes():
    """`models.html` and `keys_config.html` each had their own clipboard script; one now answers both.

    Two shapes: `data-copy` is the text itself (a model id cell), `data-copy-target` is the id of a
    block to copy wholesale (a curl snippet on a key's configuration page). Both pages still offer the
    button, and where the clipboard is unavailable the text is selected instead — a button that fails
    silently is not a fallback.
    """
    script = _script("ui.js")
    assert "data-copy-target" in script and "data-copy" in script
    assert "navigator.clipboard.writeText" in script
    assert "selectNodeContents" in script, "the no-clipboard select fallback is gone"
    assert "Copied" in script, "the button stopped saying it worked"

    pages = _pages()
    key_config = next(path for path in pages if path.startswith("/keys/"))
    assert 'data-copy-target="' in pages[key_config]
    assert 'data-copy="' in pages["/models"]


def test_the_pool_editor_is_a_file_and_the_no_js_mirror_is_still_the_form():
    """The 190-line editor moved without changing what it does; the textarea it mirrors still submits.

    Without the script the page submits the availability an operator wrote into
    `textarea.pool-data`, so the editor is an enhancement and its absence is not a broken form — which
    is what makes moving it safe rather than a behaviour change.
    """
    script = _script("pool-editor.js")
    for kept in ("syncPool", "modelsIn", "makeItem", "addModel", "dragstart", "dragover",
                 "pointerdown", "pointermove", "pool-remove", "pool-move-up", "pool-move-down",
                 "model-add-custom",
                 # #711's searchable picker: the box, the filter it runs, and the select it mirrors.
                 "model-search", "rankModel", "is-filtered"):
        assert kept in script, f"the pool editor lost {kept}"
    assert "\n(function () {" in script or script.lstrip().startswith("//")

    html = _pages()["/virtual"]
    assert 'class="pool-data" hidden' in html, "the mirror textarea the server parses is gone"
    assert "data-pool-list" in html
    # The search is the enhancement, the select is the form: both have to survive, or a browser
    # without the script loses the control it would have submitted.
    assert 'class="model-search"' in html, "the searchable picker lost its box"
    assert '<select class="model-add"' in html, "the searchable picker replaced the dropdown"


def test_the_chrome_behaviours_moved_without_disappearing():
    """Drawer, table wrapping, local times, theme control: each is still wired, by one shared file."""
    script = _script("base.js")
    for kept in ("nav-toggle", "Escape", "table-scroll", "time.ts", "data-utc", "theme-toggle",
                 'localStorage.setItem("lr-theme"', 'removeAttribute("data-theme")'):
        assert kept in script, f"base.js lost the wiring for {kept}"

    bootstrap = _script("theme.js")
    assert 'localStorage.getItem("lr-theme")' in bootstrap
    assert 'classList.add("js")' in bootstrap

    # The server still ships the UTC text the script replaces, so a browser without it keeps a time.
    # (`<time class="ts" datetime="…">` — the script rewrites that element's text, and the selector
    # `time.ts` above is what it queries.)
    assert '<time class="ts"' in _pages()["/requests"]


def test_the_shared_script_still_has_one_tooltip_and_no_second_copy_of_anything():
    """Consolidating the pages' scripts must not duplicate what `ui.js` already owns.

    The clipboard binding, the confirm handler and the tooltip are the three shared affordances now;
    each exists once, and a page that carries its own is what made #219's tooltips hover-only.
    """
    shared = _script("ui.js")
    assert shared.count('getElementById("tooltip")') == 1
    assert shared.count("form[data-confirm]") == 1
    assert shared.count('"use strict"') == 1
    # The clipboard is guarded before it is used — `if (navigator.clipboard && …) { writeText(…) }` —
    # so the name appears twice while there is exactly one call site. Counting the name would pin the
    # guard's spelling rather than the behaviour.
    assert shared.count("navigator.clipboard.writeText(") == 1
    assert shared.count("if (navigator.clipboard && navigator.clipboard.writeText)") == 1
