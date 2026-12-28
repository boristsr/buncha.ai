"""#219: the tablet band, a content column that gives wide tables room, and the keep-list.

The admin UI had one width breakpoint (`max-width: 640px`) and a content column capped at 720 px at
every viewport, so an iPad at 768–1024 px got the desktop layout — the same column a 27-inch monitor
gets — and the desktop layout is what breaks there: the shared per-server table squeezed instead
of scrolling (thirteen columns then, twelve after #489 merged the two failure columns, and back to
thirteen since #752 added the route-level one), and up to
five stat tiles crammed across 720 px with their values wrapping.

Commit 1 pinned the width contract: the pages whose content is a wide table opt into a wider column,
the scroll wrapper now has a rule that makes it do something, and the tablet band exists with the tile
and graph behaviour in it. Commit 3 pins the **keep-list** the maintainer chose on this ticket
(comment 7480): the glance-at columns visible in the 641–1100 px band — eight of thirteen when #219
ruled it, seven after #489 merged the two failure columns, and still seven now that #752's route-level
column is the thirteenth — with six behind a tap-to-expand row.

Pinned here is the contract, not the rendering: what the markup carries, what the stylesheet hides and
where, and that an expansion repeats its own column's values rather than restating them. How it *feels*
at 768 px is a human check — this ticket deliberately does not claim a browser-side measurement.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import RequestLog, Server, User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# The pages whose content is a wide table: the three sharing `_server_stats.html`, plus the model
# browser, the request log, model costs, the key list and the agent-token list (#347). The dashboard
# is the home page for a signed-in visitor (`GET /`), which is why `/` is here rather than in the
# narrow set.
WIDE_PAGES = {
    "/": "Dashboard",
    "/analytics": "Analytics",
    "/servers": "Servers",
    "/models": "Model Browser",
    "/requests": "Request log",
    "/model-costs": "Model Costs",
    "/keys": "Client Keys",
    "/tokens": "Agent Tokens",
}
# Prose and form pages keep the 720 px measure: an input or a paragraph should not stretch to
# 1100 px just because a table on another page needed the room.
NARROW_PAGES = {"/settings": "Settings", "/users": "Users", "/profile": "Profile"}
# Signed-out pages, checked with a separate client: `/login` redirects to the dashboard once the
# session is authenticated, so it cannot be fetched from the logged-in client.
ANONYMOUS_PAGES = {"/login": "Sign in", "/": "Share your AI."}


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _css(client: TestClient) -> str:
    css = client.get("/static/style.css").text
    assert css, "the stylesheet is not served"
    return css


def _media_blocks(css: str, header: str) -> list[str]:
    """Every declaration block written under `header`, braces balanced by hand.

    Two things make a split on `}` the wrong tool: some headers are written more than once
    (`@media (max-width: 640px)` appears twice), and a block's own rules close with `}` mid-line, so
    the first split stops inside the block. The guards below ask which rules the *band* carries, so
    the band has to be read as far as its own closing brace.
    """
    blocks: list[str] = []
    for match in re.finditer(re.escape(header), css):
        depth = 0
        i = css.index("{", match.start())
        start = i
        while i < len(css):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        assert depth == 0, f"unbalanced braces after `{header}`"
        blocks.append(" ".join(css[start + 1:i].split()))
    assert blocks, f"no `{header}` block in the served stylesheet"
    return blocks


def test_wide_pages_opt_into_the_wider_content_column():
    with TestClient(app) as c:
        _login(c)
        for path, heading in WIDE_PAGES.items():
            page = c.get(path)
            assert page.status_code == 200, path
            assert heading in page.text, path
            assert '<main class="wide">' in page.text, f"{path} did not opt into the wide column"


def test_prose_and_form_pages_keep_the_reading_measure():
    """The hook is per-page, so widening the table pages cannot stretch a form to 1100 px."""
    with TestClient(app) as c:
        _login(c)
        for path, heading in NARROW_PAGES.items():
            page = c.get(path)
            assert page.status_code == 200, path
            assert heading in page.text, path
            assert '<main class="wide">' not in page.text, f"{path} should stay at 720 px"
            assert '<main class=""' in page.text, f"{path} lost the empty content class"


def test_signed_out_pages_keep_the_reading_measure():
    """The landing page is prose and the sign-in form is a form — neither takes the wide column.

    Checked without a session: `/login` and `/` both redirect to the dashboard once signed in.
    """
    with TestClient(app) as c:
        for path, marker in ANONYMOUS_PAGES.items():
            page = c.get(path)
            assert page.status_code == 200, path
            assert marker in page.text, path
            assert '<main class="wide">' not in page.text, f"{path} should stay at 720 px"


def test_the_wider_cap_is_a_ceiling_not_an_removal():
    css = _css(TestClient(app))
    assert "main { max-width: 720px" in css, "the default measure disappeared"
    assert "main.wide { max-width: 1100px; }" in css


def test_the_scroll_wrapper_now_has_a_rule_that_does_something():
    """#68 wrapped every `table.data` in `.table-scroll`, but `table.data` is `width: 100%`, so a
    table never exceeded its container and the wrapper scrolled nothing. Inside the wrapper the
    table takes its intrinsic width and at least the container's, which is what makes a wide table
    scrollable and still lets a narrow one fill the card."""
    css = _css(TestClient(app))
    rule = [line for line in css.splitlines() if line.startswith("main.wide .table-scroll > table.data")]
    assert rule, "no intrinsic-width rule for tables inside the scroll wrapper"
    assert "width: auto" in rule[0] and "min-width: 100%" in rule[0]
    # Scoped to the wide pages: the Settings tables stay `width: 100%` at the narrow measure.
    assert ".table-scroll > table.data" not in css.replace("main.wide .table-scroll > table.data", "")


def test_the_tablet_band_exists_between_the_phone_and_desktop_rules():
    """`max-width: 640px` was the only width breakpoint, so 641–1100 px had no rules of its own."""
    css = _css(TestClient(app))
    band = " ".join(_media_blocks(css, "@media (min-width: 641px) and (max-width: 1100px)"))
    # Two tiles per row rather than five crammed ones. #917 rebuilt the tile row on a grid, so the
    # band now says so on `.stats` — `repeat(2, 1fr)` — where #219 set `calc(50% - 0.375rem)` on each
    # `.stat` inside a flex row. Same contract at the same measure, different rule because the
    # container is no longer flex and no longer half-row-sized.
    assert ".stats { grid-template-columns: repeat(2, 1fr); }" in band, (
        "the tablet band no longer forces two tiles per row"
    )


def test_the_last_hour_graph_still_spans_its_figure_at_the_wide_measure():
    """The graph SVG scales its height from its width, so a cap below the wide column's natural
    height binds and `xMidYMid meet` letterboxes the drawing inside a wider empty box — the graph
    would stop short of the figure it is drawn in."""
    css = _css(TestClient(app))
    base = [line for line in css.splitlines() if line.startswith(".graph svg")]
    wide = [line for line in css.splitlines() if line.startswith("main.wide .graph svg")]
    assert base and wide, "the graph lost one of its two rules"

    def cap_of(rule: str) -> float:
        found = re.search(r"max-height: (\d+(?:\.\d+)?)px", rule)
        assert found, rule
        return float(found.group(1))

    # The narrow measure is ~656 px inside the figure, whose natural height is ~186 px, so the
    # original cap never binds there either: it stays exactly as #120 shipped it.
    assert cap_of(base[0]) == 210, "the original cap was changed, and it never bound"
    natural_at_wide = (1100 - 40 - 24) * 170 / 600  # column minus main and figure padding
    assert cap_of(wide[0]) >= natural_at_wide, (
        "the wide cap binds, so the drawing letterboxes instead of spanning"
    )


def test_the_phone_breakpoint_is_untouched():
    """The ticket is about the band above the phone layout, not about changing the phone layout.

    What #68 ruled for the phone measure — stat tiles two-up — still holds, and #917 said so on the
    band rather than leaving it to chance: `.stat`'s `min-width: 45%` assumed a flex row, and the tile
    row is a grid now, so the phone band carries `repeat(2, 1fr)` on `.stats`. Pinned as the band's
    rule, because two-up is the contract and the flex floor was only ever one way to write it — and
    pinned as *gone*, because a floor a grid ignores is the kind of dead rule that gets re-added.
    """
    css = _css(TestClient(app))
    phone = " ".join(_media_blocks(css, "@media (max-width: 640px)"))
    assert ".stats { grid-template-columns: repeat(2, 1fr); }" in phone, (
        "the phone measure lost its two-up tile row"
    )
    assert ".stat { min-width: 45%; }" not in css


def test_a_checkbox_label_row_wraps_instead_of_squeezing_its_words():
    """#566: a Chinese checkbox label collapsed to one glyph per line because the row could only shrink.

    `label.checkbox` is one flex line — the box, the label's words, and its hint. A line that cannot
    wrap answers the shortage by shrinking, and the item that can shrink furthest wins: a run of Han
    text has no space to stop at, so its minimum content width is a single character. The hint's long
    sentence therefore pushed the label's own words down to seven line boxes of 14 px, where the same
    row in English stopped at word boundaries and used three. `flex-wrap` breaks the wide hint onto a
    line of its own at its base size, before any shrink is applied to anything.

    This pins the stylesheet contract, not a rendering — the kind of check this file already writes for
    the width bands, and the reason #566 was invisible to the suite: nothing here measures a browser, and
    the defect only appears in a locale whose copy has no word boundaries.
    """
    css = _css(TestClient(app))
    rule = [line for line in css.splitlines() if line.startswith("label.checkbox {")]
    assert rule, "no label.checkbox rule to check"
    assert "flex-wrap: wrap" in rule[0], "the checkbox row can only shrink again"
    # The fix is the wrap, not a looser word-break rule. These are the machine-named id break sites —
    # a long value cell, a model id in the picker, a pool's model id (#916), and since #1203 a peer's
    # address and its identity facts (instance id and key fingerprint) — where breaking a long id
    # mid-token is the point, and none of them is the checkbox row.
    #
    # Counted as the rules that declare it rather than as occurrences of the text: #916 documented its
    # `.pool-model` rule in a stylesheet comment that quotes the property, and a count that read the
    # prose as a declaration would have been red for a comment and green for a real loosening of the
    # checkbox row. Naming the selectors rather than a bare number says which site moved.
    breakers = sorted(
        selector.strip().splitlines()[-1].strip()
        for selector, body in re.findall(r"([^{}]+)\{([^}]*)\}", css)
        if "overflow-wrap: anywhere" in body
    )
    assert breakers == [
        ".model-select label", ".peer-address", ".peer-facts dd", ".pool-model", "table.data.kv td",
    ], (
        f"the machine-id word-break sites moved: {breakers}"
    )
    assert not any("label.checkbox" in selector for selector in breakers)


# --------------------------------------------------------------------------- #219 commit 3: the keep-list
# The maintainer's decision on this ticket (comment 7480): the columns a tablet reader glances at,
# and the rest behind a tap-to-expand row — five as #219 ruled it, six since #752 — in the order they
# sit in the table. Pinned as the exact labels the
# table serves, because the label is what says which window a figure covers and which measurement it
# is — `Tok/s avg` and `Tok/s (live)` are not interchangeable (#204). #487 is what lets a label be
# a name again: the window now sits in one statement above the table instead of on six headers.
#
# #219 settled the split at eight of thirteen. #489 merged the two failure columns into one cell, so a
# reader now glances at seven of twelve; the split itself is unchanged, since the same five figures
# you read deliberately are still behind the expand control, and the maintainer asked for the merge
# knowing it takes a column away. #752 restores the count to thirteen with the route-level column, and
# puts it behind the expand control rather than in the keep-list: the ruling asked for the fact on the
# machine's row, not for a second number competing for a tablet reader's first glance.
KEEP = ["Server", "Status", "Active / Queued", "Serving", "Requests",
        "Errors / Unsupported", "Tok/s avg"]
EXPAND = ["Failed chain reads", "In / Out tok", "Queue / TTFT / Latency avg (ms)",
          "TTFT / Latency (ms)", "Tok/s (live)", "Pin · Warm"]

# The three pages that render the shared per-server table, all on the same 24 h window so the labels
# above have one meaning (#204: a page contributes only the window it measured).
STATS_PAGES = ("/", "/analytics?window=24", "/servers")


def _seed(tag: str) -> int:
    """One server this account owns, with logged traffic, so the stats table has a real row to read.

    Written directly rather than through a discovery probe. The numbers only have to be *numbers*: the
    assertions below compare an expanded figure against its own hidden cell, which holds whatever the
    rollup produced.
    """
    model = f"tablet-model-{tag}"

    async def _go() -> int:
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

            srv = Server(owner_id=admin.id, name=f"tablet-srv-{tag}",
                         engine_url="http://127.0.0.1:9/")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None

            for i, status in enumerate((200, 200, 500)):
                session.add(RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model, user_id=admin.id,
                    server_id=srv.id, status=status, latency_ms=120 + i * 10, ttft_ms=40 + i,
                    queue_wait_ms=12, warm_gate_ms=6, prompt_tokens=500, completion_tokens=70,
                    streamed=i > 0, client_ip="203.0.113.7",
                    pin_state="hit" if i else "created", model_status="ready",
                ))
            await session.commit()
            return srv.id

    return asyncio.run(_go())


def _seeded_client() -> TestClient:
    c = TestClient(app)
    _login(c)
    _seed(uuid.uuid4().hex[:8])
    return c


class _StatsParser(HTMLParser):
    """The shared table's rows as they are served: each `<tr>`'s class and each cell's tag, class, text.

    A regex cannot do this: the column explanations quote `server/model` placeholders, so an attribute
    value contains angle brackets, and the cells now contain nested elements (`<details>`, `<dl>`) whose
    own tags a `<td[^>]*>(.*?)</td>` pattern would cut at the wrong depth.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[str, list[tuple[str, str, str]]]] = []
        self._cells: list[tuple[str, str, list[str]]] | None = None
        self._text: list[str] | None = None
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        cls = dict(attrs).get("class", "")
        if tag == "br" and self._text is not None:
            # #489: the merged `Errors / Unsupported` heading is written on two lines. A line break is
            # one space to a label comparison, so the break survives normalisation instead of gluing
            # `Unsupported` to `(24 h)`. `br` is a void element — html.parser calls both handlers for
            # it — so this increment pairs with the existing decrement and keeps the cell-depth
            # counter, which decides when a cell's text stops being collected, honest.
            self._text.append(" ")
            self._depth += 1
        elif tag == "tr":
            self._cells = []
            self.rows.append((cls, self._cells))
        elif tag in ("th", "td") and self._cells is not None:
            self._text = []
            self._cells.append((tag, cls, self._text))
            self._depth = 1
        elif self._text is not None:
            self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self._text is None:
            return
        if tag in ("th", "td"):
            self._depth -= 1
            if self._depth == 0:
                self._text = None
        else:
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._text is not None:
            self._text.append(data)


def _stats_rows(html: str) -> list[tuple[str, list[tuple[str, str, str]]]]:
    """Rows of the shared per-server table only, with cell text normalised to one line."""
    start = html.index('<table class="data server-stats">')
    parser = _StatsParser()
    parser.feed(html[start:html.index("</table>", start)])
    return [(cls, [(tag, cell_cls, re.sub(r"\s+", " ", "".join(text)).strip())
                  for tag, cell_cls, text in cells]) for cls, cells in parser.rows]


def _header_cells(html: str) -> list[tuple[str, str, str]]:
    """The shared table's header row: `(tag, class, label)` per column."""
    return _stats_rows(html)[0][1]


def _data_rows(html: str) -> list[list[tuple[str, str, str]]]:
    """The per-server rows — every row after the header row that is not an expand row."""
    return [cells for cls, cells in _stats_rows(html)[1:] if cls == ""]


def _expand_rows(html: str) -> list[list[tuple[str, str, str]]]:
    """The rows #219 adds at tablet width, one per server row."""
    return [cells for cls, cells in _stats_rows(html)[1:] if cls == "tablet-more"]


def _headers(html: str) -> list[tuple[str, str]]:
    """`(label, class)` for every column header of the shared table."""
    return [(text, cls) for tag, cls, text in _header_cells(html) if tag == "th"]


def _media_bodies(css: str, query: str) -> list[str]:
    """Every rule block written under one media query — the rules that apply only at that width."""
    bodies: list[str] = []
    for match in re.finditer(re.escape(query), css):
        start = css.index("{", match.end())
        depth = 0
        for i in range(start, len(css)):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
                if depth == 0:
                    bodies.append(css[start + 1:i])
                    break
    return bodies


def _expansion(html: str) -> str:
    """The body of the first row's `<details>` control."""
    body = re.search(r'<details class="stats-more"[^>]*>(.*?)</details>', html, re.S)
    assert body, "the row's expand control is missing"
    return body.group(1)


def test_the_header_carries_the_kept_columns_and_six_to_expand():
    """The keep-list is what a reader sees without tapping, so it is pinned column by column, in order."""
    with _seeded_client() as c:
        for path in STATS_PAGES:
            headers = _headers(c.get(path).text)
            assert len(headers) == 13, f"{path}: the shared table gained or lost a column"
            kept = [label for label, cls in headers if "tablet-hide" not in cls]
            hidden = [label for label, cls in headers if "tablet-hide" in cls]
            assert kept == KEEP, path
            assert hidden == EXPAND, path


def test_the_columns_are_hidden_by_width_and_not_by_the_template():
    """Desktop and the phone band get the same markup: hiding is a stylesheet rule, so all thirteen
    columns are served everywhere and only the tablet band takes six of them out of sight."""
    with _seeded_client() as c:
        for path in STATS_PAGES:
            html = c.get(path).text
            for label in EXPAND:
                assert label in html, f"{path} dropped {label} from the served markup"
            cells = _data_rows(html)[0]
            assert len(cells) == 13, f"{path}: a data row lost a cell as well as a header"
            assert sum(1 for tag, cls, _ in cells if "tablet-hide" in cls) == 6, path


def test_the_band_hides_the_six_and_shows_the_expand_row():
    css = _css(TestClient(app))
    bands = _media_bodies(css, "@media (min-width: 641px) and (max-width: 1100px)")
    assert bands, "the tablet band is gone"
    assert any(".tablet-hide { display: none; }" in b for b in bands)
    assert any(".tablet-more { display: table-row; }" in b for b in bands)
    # Outside the band nothing hides a column: the base rule collapses the expand row, and no rule
    # anywhere else takes a column out of sight — otherwise desktop would silently lose six figures.
    outside = css
    for body in bands:
        outside = outside.replace(body, "")
    assert ".tablet-hide" not in outside, ".tablet-hide applies outside the tablet band"
    assert ".tablet-more { display: none; }" in outside


def test_the_phone_band_gains_no_part_of_the_keep_list():
    """Below 641 px the table already scrolls and shows all thirteen columns (comment 7480)."""
    css = _css(TestClient(app))
    phone = _media_bodies(css, "@media (max-width: 640px)")
    assert len(phone) == 2, "the phone block the ticket quotes is not the one it was written in"
    for body in phone:
        assert "tablet-hide" not in body
        assert "tablet-more" not in body


def test_every_data_row_gains_one_expand_row():
    """An explicit control on each row, not a hidden detail: a reader who does not know it exists has
    lost six figures with nothing to indicate they are missing."""
    with _seeded_client() as c:
        for path in STATS_PAGES:
            html = c.get(path).text
            data, expand = _data_rows(html), _expand_rows(html)
            assert expand and len(data) == len(expand), f"{path}: rows and controls disagree"
            assert expand[0][0][0] == "td", f"{path}: the control is not in a table cell"


def test_the_expansion_holds_the_six_figures_with_their_definitions():
    """A definition list rather than a second wide row: a reader who cannot see the headers has nothing
    to align numbers against, so each figure is named, valued, and carries the same explanation the
    column header gives. Names are tap-reachable because the definitions live in `title`."""
    html = _seeded_client().get("/").text
    details = re.search(r'<details class="stats-more" data-section="([^"]+)">', html)
    assert details, "the expand control does not remember its state per row"
    assert details.group(1).startswith("stats-more-"), "ui.js keys open/closed state on data-section"
    terms = re.findall(r'<dt title="([^"]*)">([^<]*)</dt><dd>([^<]*)</dd>', _expansion(html))
    assert [term[1] for term in terms] == EXPAND, "the expansion is not the six figures, in order"
    for definition, label, value in terms:
        assert len(definition) > 60, f"{label}: the definition is not the header's prose"
        assert value, f"{label}: no value beside the name"


def test_the_expansion_repeats_its_own_column_and_never_restates_it():
    """Both the hidden cell and the expanded figure call the same template macro, so an expansion
    cannot show a number its own column does not — and a withheld figure (#206) stays withheld."""
    html = _seeded_client().get("/").text
    hidden = [text for tag, cls, text in _data_rows(html)[0] if "tablet-hide" in cls]
    values = re.findall(r"<dd[^>]*>(.*?)</dd>", _expansion(html), re.S)
    assert [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", v)).strip() for v in values] == hidden


def test_the_expansion_carries_no_live_hook_and_the_page_no_duplicate_id():
    """#115/#120: the live poll refreshes Status, Active/Queued and Serving by element id. The
    expansion repeats six figures the poll does not touch, so giving it an id would duplicate a hook
    and make a poll update one cell while stranding its twin."""
    with _seeded_client() as c:
        sid = _seed(uuid.uuid4().hex[:8])
        html = c.get("/").text
        assert "id=" not in _expansion(html), "the expansion invented an element id"
        ids = re.findall(r'id="([^"]+)"', html)
        assert len(ids) == len(set(ids)), f"the page served a duplicate id: {ids}"
        for hook in ("live-status-", "live-active-", "live-queued-"):
            assert ids.count(f"{hook}{sid}") == 1, hook


def test_the_poll_still_refreshes_the_visible_cells_while_a_row_is_open():
    """Nothing about the expansion moves, hides or re-renders the cells the dashboard poll writes, so
    an open row and a live poll are independent: the collapsed figures keep updating."""
    script = TestClient(app).get("/static/dashboard.js").text
    for hook in ("live-active-", "live-queued-", "live-status-"):
        assert f'getElementById("{hook}" + s.id)' in script, hook


def test_the_more_figures_control_names_what_it_holds():
    """#895 (ruled option A) moves this sentence from the page-wide legend onto the control it
    describes: six columns are hidden at tablet width, and the control that reveals them is where a
    reader learns that, what is behind it, and what a phone does instead. The legend's one line no
    longer mentions the control at all — a hint about a control belongs on the control."""
    with _seeded_client() as c:
        for path in STATS_PAGES:
            html = c.get(path).text
            legend = html.split("</table>", 1)[1]
            summary = re.search(r'<summary title="([^"]*)">', html[html.index('class="tablet-more"'):])
            assert summary, f"{path}: the expansion lost its tooltip"
            text = unescape(summary.group(1))
            assert "More figures for this server" in html, path
            assert "641–1100 px" in text, path
            assert "scrolls" in text, f"{path}: the phone band's behaviour is not stated"
            assert "reading order differs" in text, path
            assert "More figures" not in legend, f"{path}: the legend still describes the control"


def test_the_definitions_are_written_once_for_header_and_expansion():
    """The prose a tablet reader reads is the prose a desktop reader hovers: the same macro in both
    places, so a rewording cannot land on one of the two and leave the other stale."""
    source = (Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/templates"
              / "_server_stats.html").read_text(encoding="utf-8")
    for macro in ("help_tokens", "help_latency_avg", "help_ewma_timing", "help_ewma_speed",
                  "help_pin_warm", "help_relay_failures", "label_tokens", "label_latency_avg",
                  "label_ewma_timing", "label_relay_failures",
                  "label_ewma_speed", "label_pin_warm", "tokens_value", "latency_avg_value",
                  "ewma_timing_value", "ewma_speed_value", "pin_warm_value", "relay_failures_value"):
        assert source.count(f"{{% macro {macro}(") == 1, macro
        assert source.count(f"{{ {macro}(") == 2, f"{macro} is quoted {source.count(f'{{ {macro}(')} times"


def test_a_definition_is_reachable_by_keyboard_as_well_as_tap():
    """#219 commit 2 promised hover, keyboard and tap for anything that explains itself. The expansion
    puts a definition on a `<dt>`, which is not focusable — so the script that can answer a key press
    adds the focusability, and the served markup keeps the native title for a browser with no JS."""
    script = TestClient(app).get("/static/ui.js").text
    assert 'querySelectorAll("th[title], dt[title]")' in script
    with _seeded_client() as c:
        body = _expansion(c.get("/").text)
        assert "tabindex" not in body, "focusability is added by ui.js, not served in markup"
        assert body.count("<dt title=") == 6
