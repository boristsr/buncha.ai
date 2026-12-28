"""#219 commit 2: one tooltip affordance for the whole admin UI, and headers that explain themselves.

The ticket's complaint about tablets was not only width: *"Tooltips are hover-only in most places, so
on touch there is no way to read what a column means — #170 fixed that for the model-params page only,
and that fix was never generalised."* Three pages had each shipped their own copy of the `#tooltip`
element and its wiring — Settings (#76), the server cards (#140), model params (#170) — so on every
other page an explanation written into a `title` attribute could only be reached by hovering with a
mouse, and not at all on an iPad.

Pinned here is the generalisation, not the rendering (no browser runs under `TestClient`):

* the element and the script are mounted **once**, in `base.html`, so every page gets them;
* no page carries a second implementation of the same wiring;
* the served script binds all three paths — pointer, keyboard, tap — and excludes form controls,
  whose `title` is the browser's submit-validation text rather than an explanation;
* the prose itself is in the markup, so a browser that never runs the script keeps the native
  tooltip, and the focusability a header needs is added by the script that can answer it.

Every page check below renders a page that *has* rows: a page whose table is empty renders no header
at all, and an assertion over no headers would pass by saying nothing.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from html.parser import HTMLParser
from pathlib import Path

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
    RequestLog,
    Server,
    ServerModel,
    User,
    utcnow,
)
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Every page that renders an admin UI, by the path a signed-in operator uses.
PAGES = [
    "/", "/analytics", "/servers", "/models", "/requests", "/model-costs", "/virtual",
    "/keys", "/tokens", "/settings", "/users", "/profile", "/model-params", "/peers",
]
# The pages whose content is a table — the columns #219 says nobody could read on touch.
TABLE_PAGES = ["/", "/analytics", "/servers", "/models", "/requests", "/model-costs",
               "/keys", "/tokens", "/settings", "/users"]

# The template source rather than the served page: a broken attribute is invisible in the served page
# to exactly the checks that read it, so this one reads the files (#545).
TEMPLATES = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/templates"


def _seed_world(tag: str) -> None:
    """A server hosting one priced model, one client key, one agent token, and one attempt
    attributed to both.

    Most of these pages render *no table* when they have nothing to list — the Servers page with no
    server, Model Costs with no priced model, the request log with no row, the Tokens page with no
    credential (#347) — and a header check over a page with no headers passes by saying nothing. One
    row each turns "nothing missing" into "everything explained".
    """
    model = f"tip-model-{tag}"

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
            await session.refresh(admin)
            assert admin.id is not None

            key = ClientKey(user_id=admin.id, name=f"tip-key-{tag}",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-tip")
            session.add(key)
            await session.commit()
            await session.refresh(key)
            assert key.id is not None

            # #347: the Tokens page lists the caller's own agent tokens, so its header needs a row.
            # No expiry keeps it in the live table rather than the expired one.
            session.add(AdminApiToken(user_id=admin.id, created_by=admin.id,
                                      name=f"tip-token-{tag}",
                                      token_hash=hash_token(generate_admin_token())))
            await session.commit()

            srv = Server(owner_id=admin.id, name=f"tip-srv-{tag}",
                         connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None

            session.add(ServerModel(server_id=srv.id, model_id=model,
                                    context_length=8192, cost_in_per_mtok=1.25,
                                    cost_out_per_mtok=2.5))
            session.add(RequestLog(
                ts=utcnow(), model_requested=model, model_resolved=model,
                user_id=admin.id, key_id=key.id, server_id=srv.id, status=200,
                latency_ms=120, ttft_ms=40, queue_wait_ms=15, warm_gate_ms=8,
                prompt_tokens=500, completion_tokens=70, cached_tokens=200, streamed=True,
                client_ip="203.0.113.7", pin_state="created", model_status="ready",
            ))
            await session.commit()

    asyncio.run(_go())


def _csrf(client: TestClient) -> str:
    body = client.get("/login").text
    match = re.search(r'name="csrf_token" value="([^"]+)"', body)
    assert match is not None, "the sign-in page did not render a CSRF token"
    return match.group(1)


def _login(client: TestClient) -> None:
    client.get("/login")
    client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": _csrf(client)},
    )


def _seeded_client() -> TestClient:
    """A signed-in client over a world that has a server, a priced model, a key and one request."""
    _seed_world(uuid.uuid4().hex[:8])
    client = TestClient(app)
    _login(client)
    return client


def _script(client: TestClient) -> str:
    return client.get("/static/ui.js").text


# --------------------------------------------------------------------------- page, split by parts
_SCRIPT_RE = re.compile(r"<script([^>]*)>(.*?)</script>", re.S)

# Elements an author reaches for to *style* prose in a tooltip — the tags that read as emphasis in a
# template and arrive as characters, because `ui.js` writes the tooltip through `textContent`. Command
# snippets are deliberately not here: Settings quotes `docker run … <image>`, where the angle brackets
# are a placeholder the reader substitutes, not a tag anyone expected to render.
_FORMATTING_TAGS = re.compile(
    r"</?(?:script|style|strong|small|abbr|span|div|code|mark|sup|sub|kbd|del|ins"
    r"|link|br|em|img|a|b|i|u|s|p)\b",
    re.I,
)


def _inline_scripts(html: str) -> str:
    """The bodies of this page's own scripts — everything that is not loaded from ``/static``.

    The shared wiring arrives as `<script src="/static/ui.js">`, so an inline script is the page's
    own. That is where a duplicate implementation hides, and where page-specific behaviour the
    shared binding is not meant to replace legitimately lives.
    """
    return "\n".join(body for attrs, body in _SCRIPT_RE.findall(html) if "src=" not in attrs)


def _markup(html: str) -> str:
    """The page's markup with every script block removed."""
    return _SCRIPT_RE.sub("", html)


class _ThCollector(HTMLParser):
    """The `<th>` elements of a page: what each renders, and whether it carries a `title`.

    A regex cannot do this: the explanations themselves quote `server/model` placeholders, so a
    `<th …>` attribute value contains angle brackets — and `</th>` inside one would cut a regex row
    in the wrong place.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.headers: list[tuple[str, bool]] = []
        self._depth = 0
        self._text: list[str] = []
        self._attrs: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "th":
            self._depth, self._text = 1, []
            self._attrs = {k: (v or "") for k, v in attrs}
        elif self._depth:
            self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if not self._depth:
            return
        if tag == "th":
            self.headers.append(("".join(self._text).strip(), "title" in self._attrs))
            self._depth = 0
        else:
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._depth:
            self._text.append(data)


def _headers(html: str) -> list[tuple[str, bool]]:
    collector = _ThCollector()
    collector.feed(html)
    return collector.headers


def _untitled(html: str) -> list[str]:
    """Headers that render a label but carry no explanation.

    An empty `<th>` is an action column: there is nothing to explain, so its lack of a title is not
    a missing tooltip — which is why the check asks for a label rather than for a title.
    """
    return [label for label, has_title in _headers(html) if label and not has_title]


# --------------------------------------------------------------------------- one implementation
def test_every_page_mounts_the_shared_tooltip_and_its_script():
    """`base.html` owns the element and the script, so the affordance exists everywhere (#219).

    One copy of each, and the script after the element it drives. A second copy is exactly what made
    three pages behave differently from the other nine.
    """
    with TestClient(app) as c:
        _login(c)
        for path in PAGES:
            page = c.get(path)
            assert page.status_code == 200, path
            markup = _markup(page.text)
            assert markup.count('id="tooltip"') == 1, f"{path} mounts the tooltip element twice"
            assert page.text.count('src="/static/ui.js"') == 1, f"{path} loads ui.js twice"
            assert page.text.index('src="/static/ui.js"') > page.text.index('id="tooltip"'), (
                f"{path}: ui.js must run after the element it drives exists"
            )


def test_no_page_carries_a_second_tooltip_implementation():
    """Settings, the server cards and model params each used to inline this wiring (#76/#140/#170).

    Three implementations is how the affordance stayed hover-only everywhere else: three scripts
    binding three pages' badges, and nothing at all binding the remaining pages' headers.
    """
    with TestClient(app) as c:
        _login(c)
        for path in PAGES:
            html = c.get(path).text
            own = _inline_scripts(html)
            assert "querySelectorAll('.tip')" not in own, f"{path} still enumerates badges itself"
            assert 'getElementById("tooltip")' not in own and "getElementById('tooltip')" not in own, (
                f"{path} still drives its own tooltip"
            )
            # The reveal's bookkeeping belongs to the script, not to the page: without JS nothing is
            # announced, because without JS the native title is what does the explaining.
            assert "aria-describedby" not in _markup(html), (
                f"{path} claims a reveal JavaScript has to do in markup"
            )


# --------------------------------------------------------------------------- what the script does
def test_the_served_script_reveals_on_pointer_keyboard_and_tap():
    """The three paths #170 proved on one page, now delegated from the document (#219).

    Delegation is the point: a binding enumerated at load would miss titles written *after* the
    script runs — #40's local-time script stamps them onto the time cells.
    """
    script = _script(TestClient(app))
    for event in ("mouseover", "mouseout", "focusin", "focusout", "click", "keydown", "scroll"):
        assert f'addEventListener("{event}"' in script, f"{event}: that path is not bound"
    assert 'e.key === "Escape"' in script, "a revealed tooltip must be dismissible by keyboard"
    assert 'addEventListener("scroll", hide, true)' in script, (
        "capture is what catches a scroll inside a .table-scroll box, not the window"
    )


def test_the_served_script_explains_headers_and_badges_alike():
    """A badge carries its prose in `data-tip`, a header in `title`; both are targets (#219)."""
    script = _script(TestClient(app))
    assert "[data-tip]" in script and "[title]" in script
    assert "data-help" in script, "a revealed title must stay readable after the title is moved aside"
    assert 'setAttribute("tabindex", "0")' in script, "a <th> is not focusable without this"


def test_a_form_controls_title_is_never_a_tooltip_target():
    """An `input`'s `title` is the bubble the browser shows when its `pattern` fails at submit.

    Swallowing that string into the shared tooltip would take the validation message away exactly
    when the operator needs it, so a control keeps its own title and is never a tooltip target.
    """
    script = _script(TestClient(app))
    assert re.search(r'var CONTROLS = "input, select, textarea";', script)
    assert "el.matches(CONTROLS)" in script

    with TestClient(app) as c:
        _login(c)
        users = c.get("/users").text
        assert 'title="At least ' in users, "the create-user validation prose is gone"
        assert 'data-help="At least ' not in users, "a validation message was taken as an explanation"


# --------------------------------------------------------------------------- the prose is in markup
def test_every_column_header_that_names_something_explains_itself():
    """#219: a column's meaning was unreadable on touch, because nothing outside three pages wired
    the reveal — so the meanings are now written into the markup.

    The explanations are what make an em dash, a masked row (#206) and a withheld cell (#159)
    tellable apart from a zero, which is the difference an operator reads on an iPad.
    """
    with _seeded_client() as c:
        for path in TABLE_PAGES:
            html = c.get(path).text
            assert "<thead>" in html, f"{path} rendered no table header to check"
            missing = _untitled(html)
            assert not missing, f"{path} has headers with no explanation: {missing}"


class _TipCollector(HTMLParser):
    """Every `data-tip` a page serves, as the browser will read it.

    `convert_charrefs` is the point: an author who escapes a tag as `&lt;em&gt;` gets it decoded back
    to `<em>` here, which is exactly what the tooltip shows. A guard that read the raw bytes would
    pass on prose that renders tags.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tips: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name == "data-tip" and value:
                self.tips.append(value)


def _tips(html: str) -> list[str]:
    collector = _TipCollector()
    collector.feed(html)
    return collector.tips


def test_a_tooltip_carries_prose_and_no_element():
    """`ui.js` writes a badge's `data-tip` through `textContent`, so markup in it is *shown*, not rendered.

    #439 shipped exactly this: a residency tooltip written `a request from a <em>different</em>
    conversation`, which every reader — the maintainer's tablet included — saw as the tags. The
    tooltip is mounted once in `base.html` and driven by one shared script, so this is not one badge's
    quirk: any author who reaches for a formatting tag in a plain-text field gets it printed.

    The guard asks for the class, not for angle brackets. A tooltip that quotes a command may name a
    placeholder the reader is meant to substitute — Settings shows `docker run … <image>` — and that
    prose is correct, so it is not what this catches. What it catches is an element someone expected
    to be styled.
    """
    seen = 0
    with _seeded_client() as c:
        for path in PAGES:
            tips = _tips(_markup(c.get(path).text))
            seen += len(tips)
            for tip in tips:
                offending = _FORMATTING_TAGS.findall(tip)
                assert not offending, f"{path}: tooltip carries markup, and shows it: {tip!r}"
        assert seen, "no page served a tooltip, so this check is measuring nothing"

        # Named rather than swept, because this is the sentence that shipped broken: the guard fails
        # if it is re-tagged, and also if the box it explains disappears from the card. Located on the
        # ticket number rather than on a phrase, so rewording the rule (#441 bounded it) does not make
        # the guard quietly stop checking the one tooltip that was once rendered as markup.
        residency = [t for t in _tips(_markup(c.get("/servers").text))
                     if "model pair" in t and "Residency enforcement" in t]
        assert residency, "the residency box lost its explanation"
        assert "another conversation" in residency[0], "the residency prose reverted to markup"

    # The guard checked in both directions, at the granularity the bug needed: the exact string that
    # shipped is caught, and the prose that is allowed through is the kind a sweep of the whole UI
    # would otherwise have to be told to ignore.
    assert _FORMATTING_TAGS.findall("a request from a <em>different</em> conversation")
    assert _FORMATTING_TAGS.findall("docker run … <image>") == []


def test_the_no_js_path_keeps_the_native_title():
    """Progressive enhancement, the same contract #76 shipped: the explanation is a `title` in the
    served markup, so a browser that never runs ui.js still shows the native tooltip. The
    focusability the keyboard path needs is added by the script that can answer it, never served."""
    with _seeded_client() as c:
        head = c.get("/requests").text.split("<thead>", 1)[1].split("</thead>", 1)[0]
        titled = [label for label, has_title in _headers(head) if label and has_title]
        assert len(titled) >= 10, f"the request log lost its column explanations: {titled}"
        assert "tabindex" not in head, "focusability is added by ui.js, not served in markup"


class _SwallowedAttributes(HTMLParser):
    """Attribute values of a template file, as a browser reads them.

    A missing closing `"` is not a parse error and not a Jinja error: the attribute's value runs past
    the tag's `>` and swallows the rest of the element, so the header the tooltip was attached to
    renders as *part of the tooltip* and the column loses its name. #489 shipped that on the
    Dashboard's speed table (#545) — `<th class="num" title="… prints as a number.>Tok/s avg …</th>` —
    and every page-level check passed: the label is still in the served body, inside the attribute, and
    a substring assertion cannot tell it from a header.

    `</` is the signature, not `<` or `>`: prose legitimately quotes a placeholder a reader substitutes
    (`clients address name/<model>`), which reaches here unescaped from `&lt;model&gt;` and carries no
    slash. A closing tag inside a value is only ever markup that got eaten.
    """

    def __init__(self, name: str) -> None:
        super().__init__(convert_charrefs=True)
        self.name = name
        self.offenders: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if value and "</" in value:
                self.offenders.append(
                    f"{self.name}:{self.getpos()[0]} — <{tag} {key}=…> holds a closing tag: {value[:70]!r}"
                )


def test_no_attribute_swallows_the_tag_it_labels():
    """One unbalanced quote deletes a column header, and no served-page check can see it (#545).

    Swept over every template on disk, including the partials no page serves, because the defect is a
    character in a file rather than a behaviour of one route. The named case is the Dashboard's
    per-server speed column: its header has to *render*, not merely exist somewhere in the body — which
    is what the shipped line did, and what this assertion would have caught.
    """
    offenders: list[str] = []
    for template in sorted(TEMPLATES.glob("*.html")):
        scanner = _SwallowedAttributes(template.name)
        scanner.feed(template.read_text(encoding="utf-8"))
        offenders.extend(scanner.offenders)
    assert not offenders, (
        "a quoted attribute whose closing quote is missing ate the tag after it, so the element "
        "prints inside the tooltip instead of on the page:\n  " + "\n  ".join(offenders)
    )

    with _seeded_client() as c:
        headers = [label for label, _ in _headers(c.get("/").text)]
        assert any("Tok/s avg" in label for label in headers), (
            f"the Dashboard's speed column has no header, only a tooltip that ends in its name: {headers}"
        )
