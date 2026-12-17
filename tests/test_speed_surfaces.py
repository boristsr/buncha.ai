"""#202: average tokens/sec per server, per model and per (server, model) on the pages.

`speed_report` (#86) computed prefill / decode / output averages and reported them only through
`GET /admin/api/v1/analytics/speed` (and the model catalog), while the dashboard's single `Tok/s`
column was the live EWMA — a different measurement that looks identical in a header. These tests
seed two servers whose request timings make the arithmetic unambiguous, then check that each page
renders the windowed average, keeps the live estimate distinct, states the window once above the
table (#487), and honours the `min_samples` gate — where a below-gate group now reads `cold` and
explains itself instead of
printing a bare em dash (#216), and a warm server whose replies generated too little reads
`no text`. #216 also puts the per-model averages on the Dashboard itself.

Timings: 1,000 prompt tokens in 500 ms of TTFT → 2,000 prefill tok/s; 100 completion tokens in the
5.0 s after it → 20 decode tok/s; 100 tokens in 5.5 s total → 18.2 output tok/s. The shared cell has
drawn prefill / decode only since #489, so the third figure is asserted through the REST surface and
the Analytics per-model table, where it still appears.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import timedelta
from html import unescape

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, RequestLog, Server, ServerModel, User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

PROMPT, TTFT, COMPL, LAT = 1000, 500.0, 100, 5500.0
# #112 separators, values rounded to one decimal. #489: the shared speed cell draws prefill / decode;
# the seed's end-to-end rate (100 tokens in 5.5 s → 18.2 tok/s) is still computed, and is asserted
# through the REST surface and the Analytics per-model table rather than on these pages.
PREFILL_CELL = "2,000 / 20"


def _ensure_admin() -> int:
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
            return admin.id

    return asyncio.run(_go())


def _seed(tag: str) -> dict:
    """Two direct servers, one model each, plus the request rows that give them a speed.

    Server A gets three identical served requests (at or above the `min_samples` gate of 3);
    server B gets one, which is below the gate for every rate.
    """
    admin_id = _ensure_admin()
    name_a, name_b = f"spd-a-{tag}", f"spd-b-{tag}"
    model_a, model_b = f"ma-{tag}", f"mb-{tag}"

    async def _go() -> tuple[int, int]:
        factory = get_session_factory()
        async with factory() as session:
            sids: list[int] = []
            for name, model_id in ((name_a, model_a), (name_b, model_b)):
                srv = Server(owner_id=admin_id, name=name, connect_mode=ConnectMode.direct,
                             engine_url="http://127.0.0.1:9/")
                session.add(srv)
                await session.commit()
                await session.refresh(srv)
                sids.append(srv.id)
                session.add(ServerModel(server_id=srv.id, model_id=model_id))
            now = utcnow()
            for i in range(3):
                session.add(RequestLog(
                    ts=now - timedelta(minutes=i), model_requested=model_a,
                    model_resolved=model_a, user_id=admin_id, server_id=sids[0], status=200,
                    latency_ms=LAT, ttft_ms=TTFT, prompt_tokens=PROMPT, completion_tokens=COMPL,
                    streamed=True,
                ))
            session.add(RequestLog(
                ts=now, model_requested=model_b, model_resolved=model_b, user_id=admin_id,
                server_id=sids[1], status=200, latency_ms=3000.0, ttft_ms=TTFT,
                prompt_tokens=PROMPT, completion_tokens=50, streamed=True,
            ))
            await session.commit()
            return sids[0], sids[1]

    sid_a, sid_b = asyncio.run(_go())
    return {"a": sid_a, "b": sid_b, "name_a": name_a, "name_b": name_b,
            "model_a": model_a, "model_b": model_b}


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _row(html: str, needle: str, after: str = "") -> str:
    """The `<tr>` containing `needle`, searched from the end of the `after` anchor."""
    start = html.index(after) if after else 0
    i = html.index(needle, start)
    return html[i:html.index("</tr>", i)]


# --------------------------------------------------------------------------- dashboard
def test_dashboard_shows_average_tps_beside_the_live_estimate_and_labels_both():
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/").text
    # Two columns, named so they cannot be mistaken for each other (#202). #204 moved both into
    # the shared per-server component, so the labels are matched on their closing tag. #487 renamed
    # both: the live one says so instead of naming the estimator, and neither carries a window, which
    # the statement above the table gives once for the whole set.
    assert ">Tok/s (live)</th>" in html
    assert ">Tok/s avg</th>" in html
    assert "Every windowed column below covers the last <strong>24 h</strong>." in html
    # The averaged row, and the below-gate row rendering an em dash instead of a speed.
    assert PREFILL_CELL in _row(html, f"{info['name_a']} <span class=\"muted\">#{info['a']}</span>",
                                "<h2>Servers</h2>")
    cold = _row(html, f"{info['name_b']} <span class=\"muted\">#{info['b']}</span>", "<h2>Servers</h2>")
    assert "cold" in cold and PREFILL_CELL not in cold
    # #216: the state names itself, in the cell rather than only in a header.
    assert "Needs 3 served requests in the last 24 h" in cold
    # The gate is stated, not implied by a bare header; the window is stated above the table.
    # #895 moved the definitions out of the paragraph below the table, so this reads the two places
    # they live now: the live column's own tooltip, and the horizon above the table (#487).
    head = re.search(r'<table class="data server-stats">\s*<thead>(.*?)</thead>', html, re.S).group(1)
    assert "live exponentially weighted estimate (EWMA) from the last few requests" in head
    assert "last 24 h" in head
    assert "Below 3 served requests the cell reads cold" in head


# --------------------------------------------------------------------------- dashboard per model (#216)
def test_dashboard_has_a_per_model_speed_table_quoting_the_same_numbers():
    """The ticket: "what is this model doing" used to need the Models page.

    Ranked by traffic, with the served count beside the rate so the reader can see for themselves
    why a row has no speed. The figures are the same `speed_report` groups the other pages quote.
    """
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/").text
    assert "<h2>Model speeds</h2>" in html
    warm = _row(html, f'<code class="copyable">{info["name_a"]}/{info["model_a"]}</code>',
                "<h2>Model speeds</h2>")
    assert PREFILL_CELL in warm and ">3</td>" in warm          # 3 served requests behind it
    cold = _row(html, f'<code class="copyable">{info["name_b"]}/{info["model_b"]}</code>',
                "<h2>Model speeds</h2>")
    assert "cold" in cold and PREFILL_CELL not in cold and ">1</td>" in cold
    assert "Needs 3 served requests in the last 24 h" in cold  # the state explains itself
    # Busiest first, so the ranking answers "what is carrying this fleet" without a second page.
    section = html[html.index("<h2>Model speeds</h2>"):]
    assert section.index(f'{info["name_a"]}/{info["model_a"]}') < section.index(f'{info["name_b"]}/{info["model_b"]}')
    # #216's rule and #815's rule, held at once. #216: the paragraph says what the two states are, so a
    # reader does not have to hover to understand a cell. #815 (2026-12-14 ruling, "a hint is one line;
    # anything longer moves to a tooltip or the docs"): it says it in one line. Nothing was deleted on
    # the way down — the window is printed on both column headers, each gate figure is stated by the
    # cells that are short of it (asserted above and in the no-text case below), and the claim that
    # these are the Servers and Models pages' own figures is now the shared tooltip, which
    # `test_the_two_speed_tables_explain_their_column_in_one_sentence` holds together.
    prose = html[html.index("<h2>Model speeds</h2>"):html.index('<table class="data model-speeds">')]
    line = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", prose)).strip()
    for phrase in ("mean per-request rate", "prefill / decode", "cold", "no text", "neither is a zero"):
        assert phrase in line, phrase
    assert len(line) <= 180, (
        f"the Model speeds intro renders {len(line)} characters, and #815 rules it one line. Cut it "
        "rather than raising this number: the shape the maintainer rejected measured 475 characters, "
        "and the sentence that fits now is what the ruling asked for."
    )


def _tok_s_avg_tooltip(page: str, table_class: str) -> str:
    """The `Tok/s avg` column's tooltip inside one named table.

    Scoped by the table, not by the column: the dashboard carries two tables with a `Tok/s avg`
    header (the per-server one sits earlier on the page) and the Models page carries several.
    """
    table = page[page.index(f'<table class="data {table_class}">'):]
    header = re.search(r'<th class="num" title="([^"]*)">Tok/s avg', table)
    assert header, f"the {table_class} table has no Tok/s avg tooltip"
    return unescape(header.group(1))


def test_the_two_speed_tables_explain_their_column_in_one_sentence():
    """The prose #815 cut landed on the Models page's sentence rather than on a new one.

    Four surfaces print a `Tok/s avg` column and, before this, each wrote its own explanation — which
    is how `Tok/s` came to mean the live EWMA on one page and a windowed decode rate on another, the
    thing #204 was filed for. A cut that coined a *fifth* wording would have made that drift normal
    again, so the dashboard's header now carries the Models page's string byte for byte. Reword one
    and this fails, which is the point: the two pages are one column.
    """
    tag = uuid.uuid4().hex[:8]
    _seed(tag)
    with TestClient(app) as c:
        _login(c)
        dashboard, models = c.get("/").text, c.get("/models").text
    assert _tok_s_avg_tooltip(dashboard, "model-speeds") == _tok_s_avg_tooltip(models, "model-browser"), (
        "the dashboard and the Models page explain the same column two ways"
    )


def test_dashboard_lists_a_model_that_has_served_nothing_as_cold():
    """A model with no logged request must appear, not vanish.

    Building the table from the advertised catalog rather than from the speed report alone is what
    makes "nothing measured yet" visible; a missing row is exactly the silence the ticket is about.
    """
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    idle = f"idle-{tag}"

    async def _add() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ServerModel(server_id=info["a"], model_id=idle))
            await session.commit()

    asyncio.run(_add())
    with TestClient(app) as c:
        _login(c)
        html = c.get("/").text
    row = _row(html, f'<code class="copyable">{info["name_a"]}/{idle}</code>', "<h2>Model speeds</h2>")
    assert "cold" in row and ">0</td>" in row and PREFILL_CELL not in row


# --------------------------------------------------------------------------- servers page
def test_server_card_model_table_shows_per_server_model_speeds():
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert ">Tok/s avg</th>" in html
    assert PREFILL_CELL in _row(html, f"<td>{info['model_a']}</td>")
    cold = _row(html, f"<td>{info['model_b']}</td>")
    assert "cold" in cold and PREFILL_CELL not in cold
    assert "fewer than 3 served requests for that model here" in html


# --------------------------------------------------------------------------- models page
def test_model_browser_has_speed_columns_for_concrete_and_bare_ids():
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/models").text
    assert ">Tok/s avg</th>" in html
    # Per (server, model) on the namespaced id, and per bare id pooled across its servers.
    assert PREFILL_CELL in _row(html, f'<code class="copyable">{info["name_a"]}/{info["model_a"]}</code>')
    assert PREFILL_CELL in _row(html, f'<code class="copyable">{info["model_a"]}</code>')
    cold = _row(html, f'<code class="copyable">{info["model_b"]}</code>')
    assert "cold" in cold and PREFILL_CELL not in cold
    assert "Tok/s avg</em> is this model's mean per-request rate" in html


# --------------------------------------------------------------------------- analytics page
def test_analytics_reports_prefill_and_output_averages_per_server_and_model():
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/analytics?window=24").text
    # #204 merged the per-server tables into one component; the per-model routing table keeps
    # its own three rate columns, and the per-server table carries the same averages.
    assert "Routing by model <span class=\"muted\">· last 24 hours</span>" in html
    assert "Per-server stats <span class=\"muted\">· last 24 hours</span>" in html
    for header in ("Prefill tok/s (avg)</th>", "Decode tok/s (avg)</th>", "Output tok/s (avg)</th>"):
        assert html.count(header) == 1  # the by-model table
    # #216: the generation columns say what a dash means instead of leaving it ambiguous.
    assert "generated fewer than 8 tokens is excluded" in html
    assert PREFILL_CELL in _row(html, f"#{info['a']}</span>", "Per-server stats")
    model_row = _row(html, f"<td>{info['model_a']}</td>", "Routing by model")
    assert "2,000" in model_row and "18.2" in model_row


# --------------------------------------------------------------------------- REST parity
def test_pages_agree_with_the_speed_endpoint():
    """The complaint was that these figures were REST-only; both surfaces must now agree."""
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        speed = c.get("/admin/api/v1/analytics/speed?window=24h").json()
        html = c.get("/").text
    entry = next(s for s in speed["servers"] if s["server_id"] == info["a"])
    assert (entry["prefill_tps"], entry["decode_tps"], entry["output_tps"]) == (2000.0, 20.0, 18.2)
    assert PREFILL_CELL in _row(html, f"{info['name_a']} <span class=\"muted\">#{info['a']}</span>",
                                "<h2>Servers</h2>")
    cold = next(s for s in speed["servers"] if s["server_id"] == info["b"])
    assert cold["samples"] == 1 and cold["decode_tps"] is None


# --------------------------------------------------------------------------- content gate on the pages (#216)
def test_a_warm_server_whose_replies_generated_too_little_reads_no_text():
    """The second cold state: enough served requests to measure, none of them worth measuring.

    Three served requests clear the request gate, so an unexplained dash here would read as a slow
    engine. Each answered 5 tokens — under the 8-token text floor — so prefill is still a real
    number (the prompt was real) while the decode rate states that nothing generated.
    """
    tag = uuid.uuid4().hex[:8]
    name, model = f"short-{tag}", f"short-m-{tag}"
    admin_id = _ensure_admin()

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(owner_id=admin_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            session.add(ServerModel(server_id=srv.id, model_id=model))
            now = utcnow()
            for i in range(3):
                session.add(RequestLog(
                    ts=now - timedelta(minutes=i), model_requested=model, model_resolved=model,
                    user_id=admin_id, server_id=srv.id, status=200, latency_ms=6000.0,
                    ttft_ms=TTFT, prompt_tokens=PROMPT, completion_tokens=5, streamed=True,
                ))
            await session.commit()
            return srv.id

    sid = asyncio.run(_go())
    with TestClient(app) as c:
        _login(c)
        html = c.get("/").text

    server_row = _row(html, f"{name} <span class=\"muted\">#{sid}</span>", "<h2>Servers</h2>")
    assert "2,000" in server_row                       # prefill: measured on the prompt
    assert "no text" in server_row and "18.2" not in server_row
    assert "generated at least 8 tokens" in server_row  # the gate, named in the cell
    model_row = _row(html, f'<code class="copyable">{name}/{model}</code>', "<h2>Model speeds</h2>")
    assert "no text" in model_row and ">3</td>" in model_row  # 3 served, none measurable
    # #815 took the figure out of the section's intro; it stays where it is read, in the cell that is
    # short of the gate. Without this the one-line ruling could be satisfied by deleting the number.
    assert "generated at least 8 tokens" in model_row
