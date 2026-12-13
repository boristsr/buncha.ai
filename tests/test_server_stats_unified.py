"""#204: one per-server stat set, rendered identically by Dashboard, Servers and Analytics.

Before this ticket the three pages disagreed about what a server's stats *are*: the dashboard
showed only live EWMA plus an hourly error rate, the Servers page showed no runtime stats at all,
and Analytics split one server across two tables with different vocabularies — `Tok/s` meant an
EWMA on one page and a windowed decode rate on another, errors were a percentage in one place and
a count in another, and a server's tokens appeared nowhere.

These tests seed three servers with unambiguous numbers and assert the shared component
(`templates/_server_stats.html` + `analytics.server_rollup`) emits the same headers and the same
numbers on all three pages, keeps refusals out of a server's count (#133), counts a status-0
transport failure as an error, keeps a traffic-less server visible as zeroes rather than a missing
row, and keeps the `live-*` element ids the live dashboard poll (#120) refreshes.

Server A's timings: 1,000 prompt tokens in 500 ms TTFT → 2,000 prefill tok/s; 100 completion
tokens in the 5.0 s after it → 20 decode; 100 in 5.5 s total → 18.2 output; queue wait 250 ms.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, RequestLog, Server, User, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# The served-request primitives above, and the cells they must produce. #489: the speed cell shows
# prefill / decode. The end-to-end rate the seed also produces (100 tokens in 5.5 s → 18.2) is still
# computed and still on the Analytics per-model table and each request's page; it is no longer drawn
# in the shared cell, where it read as a near-duplicate of decode.
SPEED_CELL = "2,000 / 20"
LATENCY_CELL = "250 / 500 / 5,500"
TOKENS_CELL = "3,000 / 300"

# Column order of the shared table, so a test can quote a cell by position. #489 merged the two
# failure columns into one cell printed `faults / gaps`, and #752 added the route-level count as its
# own column beside that cell — which is why this list is thirteen long.
COLS = (
    "Server", "Status", "Active / Queued", "Serving", "Requests", "Errors / Unsupported",
    "Failed chain reads",
    "In / Out tok", "Queue / TTFT / Latency avg", "Tok/s avg", "TTFT / Latency (ms)",
    "Tok/s (live)", "Pin · Warm",
)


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
    """Three servers with distinct stories, plus one out-of-queue refusal row.

    A — three identical served requests (2 hit / 1 created pin, 2 ready / 1 loading model) and
        one upstream 502: 4 attempts, 1 error, 3,000 in / 300 out tokens, one clean set of means.
    B — enabled, single-model mode, *no* traffic in the window: a row of zeroes, not a missing row.
    C — disabled, one status-0 row carrying `error_class` (the engine never answered): it must
        count as an error even though `status >= 400` would miss it.
    D — enabled, one served request plus one 404 route-gap attempt (#234): its fault count and error
        rate stay at zero while the second number in its `Errors / Unsupported` cell says the engine
        has no such route.
    Refusal — `server_id IS NULL` (#133): the router's admission decision, nobody's load.
    Relay refusal — also null-server, but `relay_server_id` names A: the machine a chain read was
    about (#752), which is the fact A's row can now carry without it becoming an attempt.
    """
    admin_id = _ensure_admin()
    names = {k: f"stat-{k}-{tag}" for k in ("a", "b", "c", "d")}

    async def _go() -> dict[str, int]:
        factory = get_session_factory()
        async with factory() as session:
            ids: dict[str, int] = {}
            specs = (("a", True, False), ("b", True, True), ("c", False, False), ("d", True, False))
            for key, enabled, single_model in specs:
                srv = Server(owner_id=admin_id, name=names[key], connect_mode=ConnectMode.direct,
                             engine_url="http://127.0.0.1:9/", enabled=enabled,
                             single_model_mode=single_model)
                session.add(srv)
                await session.commit()
                await session.refresh(srv)
                ids[key] = srv.id

            now = utcnow()
            for i, (pin, mstat) in enumerate((("hit", "ready"), ("hit", "ready"),
                                              ("created", "loading"))):
                session.add(RequestLog(
                    ts=now - timedelta(minutes=i), model_requested=names["a"],
                    model_resolved=names["a"], user_id=admin_id, server_id=ids["a"], status=200,
                    latency_ms=5500.0, ttft_ms=500.0, queue_wait_ms=250.0, prompt_tokens=1000,
                    completion_tokens=100, streamed=True, pin_state=pin, model_status=mstat,
                ))
            session.add(RequestLog(
                ts=now, model_requested=names["a"], model_resolved=names["a"], user_id=admin_id,
                server_id=ids["a"], status=502, error_class="upstream_5xx", latency_ms=900.0,
            ))
            # Status 0 with an error class: a transport failure where the engine never answered.
            session.add(RequestLog(
                ts=now, model_requested=names["c"], user_id=admin_id, server_id=ids["c"],
                status=0, error_class="transport_error",
            ))
            # #234: D served one request and was asked once for a route it does not mount. The gap
            # attempt is a failed attempt in the ledger, but it is D's *capability* number, not a
            # fault — its error rate must stay at the served-request rate, not fall to 50%.
            session.add(RequestLog(
                ts=now, model_requested=names["d"], model_resolved=names["d"], user_id=admin_id,
                server_id=ids["d"], status=200, latency_ms=400, prompt_tokens=10,
                completion_tokens=5, streamed=False,
            ))
            session.add(RequestLog(
                ts=now, model_requested=names["d"], user_id=admin_id, server_id=ids["d"],
                status=404, error_class="unsupported_endpoint", latency_ms=30,
            ))
            # Out-of-queue refusal: never attributed to a server (#133).
            session.add(RequestLog(
                ts=now, model_requested=names["a"], user_id=admin_id, server_id=None,
                status=503, error_class="queue_full",
            ))
            # #752: the Responses-API state door's shape — a chain read about A that never reached A,
            # so the row is null-server (#133) and names A only on `relay_server_id`. A's fault count
            # and rate must not move; its new column must say one.
            session.add(RequestLog(
                ts=now, model_requested="/v1/responses/{response_id}", model_resolved=names["a"],
                user_id=admin_id, server_id=None, relay_server_id=ids["a"],
                status=502, error_class="upstream_error",
            ))
            await session.commit()
            return ids

    ids = asyncio.run(_go())
    return {k: ids[k] for k in ids}


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _stats_head(html: str) -> str:
    """The `<thead>` of the shared per-server table (one per page)."""
    head = re.search(r'<table class="data server-stats">\s*<thead>(.*?)</thead>', html, re.S)
    assert head, "the shared per-server table is missing from this page"
    return head.group(1)


def _labels(head: str) -> list[str]:
    """Header text as a reader sees it: tags gone, and a tag that exists to break a line — the #489
    heading's `<br>` — worth the space it takes on screen, so a label compares as one line."""
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)).strip()
            for h in re.findall(r"<th[^>]*>(.*?)</th>", head)]


def _row(html: str, sid: int) -> list[str]:
    """The shared table's `<td>` cells for a server id, as normalised text."""
    start = html.index('<table class="data server-stats">')
    end = html.index("</table>", start)
    segment = html[start:end]
    i = segment.index(f'<span class="muted">#{sid}</span>')
    row = segment[segment.rfind("<tr>", 0, i):segment.index("</tr>", i)]
    cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip() for c in cells]


def _raw_cells(html: str, sid: int) -> list[str]:
    """The same cells without the tag-stripping — for wording only visible inside an attribute.

    #216 puts the explanation of a missing rate in the cell's `title`, which `_row` would erase.
    """
    start = html.index('<table class="data server-stats">')
    segment = html[start:html.index("</table>", start)]
    i = segment.index(f'<span class="muted">#{sid}</span>')
    row = segment[segment.rfind("<tr>", 0, i):segment.index("</tr>", i)]
    return re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)


# What an unmeasured speed cell states, in the tooltip the dashes used to leave unsaid (#216).
COLD_TOOLTIP_0 = "Needs 3 served requests in the last 24 h before an average is worth showing"


def _pages(info: dict, servers_query: str = "") -> dict[str, str]:
    """Dashboard, Servers and Analytics (24 h window — the window the other two quote)."""
    with TestClient(app) as c:
        _login(c)
        return {
            "dashboard": c.get("/").text,
            "servers": c.get(f"/servers{servers_query}").text,
            "analytics": c.get("/analytics?window=24").text,
        }


# --------------------------------------------------------------------------- one vocabulary
def test_all_three_pages_use_the_same_column_labels():
    info = _seed(uuid.uuid4().hex[:8])
    pages = _pages(info)
    heads = {name: _labels(_stats_head(html)) for name, html in pages.items()}
    # Identical labels — not three vocabularies. #487 took the window out of them, so this compares
    # whole labels where it used to compare everything before a ` (24 h)`.
    assert heads["dashboard"] == heads["servers"] == heads["analytics"]
    labels = heads["dashboard"]
    assert labels[:4] == list(COLS[:4])
    for label in ("Requests", "Errors / Unsupported", "In / Out tok",
                  "Queue / TTFT / Latency avg (ms)", "Tok/s avg",
                  "TTFT / Latency (ms)", "Tok/s (live)", "Pin · Warm"):
        assert label in labels, label
    # ...and the window in the one place #487 put it: above the table, once per page.
    for page, html in pages.items():
        assert "Every windowed column below covers the last <strong>24 h</strong>." in html, page
        assert html.count("Every windowed column below covers") == 1, page
    # The two measurements that used to be confusable are labelled apart, and the page says so.
    legend = pages["dashboard"][pages["dashboard"].index("</table>"):]
    for phrase in ("mean of per-request rates", "exponentially weighted estimate over the last few requests",
                   "fewer than 3 served requests", "Out-of-queue refusals"):
        # The bound keeps these in the opening vocabulary block rather than anywhere on the page.
        # #486 grew the Tok/s sentence to name prefill's uncached basis, which pushes the fourth
        # phrase past 1500; the bound moves with the copy, the intent does not.
        assert phrase in legend[:1800], phrase
    # #234, as #489 draws it: one cell of two counts, and the legend still separates them and still
    # says the rate measures faults — the distinction survives the columns being merged.
    assert '<strong>Errors / Unsupported</strong> is one cell holding two counts' in pages["dashboard"]
    assert 'percentage under them is faults over' in pages["dashboard"]


def test_analytics_no_longer_splits_a_server_across_two_tables():
    info = _seed(uuid.uuid4().hex[:8])
    html = _pages(info)["analytics"]
    assert "<h2>By server</h2>" not in html
    assert "Routing by server" not in html
    assert "Per-server stats <span class=\"muted\">· last 24 hours</span>" in html
    # One table per page, so a server's request count cannot be quoted twice differently.
    assert html.count('<table class="data server-stats">') == 1


# --------------------------------------------------------------------------- one set of numbers
def test_the_same_server_reads_the_same_way_on_every_page():
    info = _seed(uuid.uuid4().hex[:8])
    pages = _pages(info)
    rows = {name: _row(html, info["a"]) for name, html in pages.items()}
    assert rows["dashboard"] == rows["servers"] == rows["analytics"]
    cells = rows["dashboard"]
    assert len(cells) == len(COLS)
    assert str(info["a"]) in cells[COLS.index("Server")]
    assert cells[COLS.index("Active / Queued")] == "0 / 0 of 1"
    assert cells[COLS.index("Serving")] == "—"
    assert cells[COLS.index("Requests")] == "4"
    # #489: one cell, `faults / gaps`, with the fault rate under it.
    assert cells[COLS.index("Errors / Unsupported")] == "1 / 0 25.0%"
    assert cells[COLS.index("In / Out tok")] == TOKENS_CELL
    assert cells[COLS.index("Queue / TTFT / Latency avg")] == LATENCY_CELL
    assert cells[COLS.index("Tok/s avg")] == SPEED_CELL
    # No runtime state exists for a test server, so the live columns are dashes — and the
    # windowed average is a real number beside them, not a replacement for them.
    assert cells[COLS.index("TTFT / Latency (ms)")] == "— / —"
    assert cells[COLS.index("Tok/s (live)")] == "—"
    # Pin hit rate is over dispatches that *had* a pin (hit/renewed), so the `created` row — a
    # first turn with nothing to hit — does not count against it; warm-ready is over all served.
    assert cells[COLS.index("Pin · Warm")] == "100% / 67%"


def test_a_server_with_no_traffic_shows_zeroes_and_stays_visible():
    info = _seed(uuid.uuid4().hex[:8])
    pages = _pages(info)
    rows = {name: _row(html, info["b"]) for name, html in pages.items()}
    assert rows["dashboard"] == rows["servers"] == rows["analytics"]
    cells = rows["dashboard"]
    assert cells[COLS.index("Requests")] == "0"
    assert cells[COLS.index("Errors / Unsupported")] == "0 / 0 —"  # no attempts → no rate to claim
    assert cells[COLS.index("In / Out tok")] == "0 / 0"
    # #216: an unmeasured speed says so instead of printing three dashes that could be read as
    # "this engine is slow" — and the tooltip states the gate it is short of.
    assert cells[COLS.index("Tok/s avg")] == "cold"
    for name, html in pages.items():
        assert COLD_TOOLTIP_0 in _raw_cells(html, info["b"])[COLS.index("Tok/s avg")], name
    # The single-model gate is the thing that explains a queue, so it has to be on the row.
    assert "single-model" in cells[COLS.index("Serving")]


def test_a_failed_probe_or_transport_failure_counts_even_at_status_zero():
    info = _seed(uuid.uuid4().hex[:8])
    pages = _pages(info)
    rows = {name: _row(html, info["c"]) for name, html in pages.items()}
    assert rows["dashboard"] == rows["servers"] == rows["analytics"]
    cells = rows["dashboard"]
    assert cells[COLS.index("Requests")] == "1"
    assert cells[COLS.index("Errors / Unsupported")] == "1 / 0 100.0%"
    # A failed attempt is not served work, so nothing is averaged over it. Latencies keep their
    # dashes (there is no served dispatch to average); the speed column names the gate (#216).
    assert cells[COLS.index("Queue / TTFT / Latency avg")] == "— / — / —"
    assert cells[COLS.index("Tok/s avg")] == "cold"
    assert COLD_TOOLTIP_0 in _raw_cells(pages["analytics"], info["c"])[COLS.index("Tok/s avg")]
    assert cells[COLS.index("In / Out tok")] == "0 / 0"


def test_out_of_queue_refusals_are_not_a_servers_count():
    info = _seed(uuid.uuid4().hex[:8])
    pages = _pages(info)
    for name, html in pages.items():
        cells = _row(html, info["a"])
        assert cells[COLS.index("Requests")] == "4", name   # the 503 row is not A's
        assert cells[COLS.index("Errors / Unsupported")] == "1 / 0 25.0%", name
    # The disabled server's row proves the same for a server whose only row is a failure.
    assert _row(pages["analytics"], info["c"])[COLS.index("Requests")] == "1"
    # REST keeps reporting the same counts, so an agent and a page agree.
    with TestClient(app) as c:
        _login(c)
        entry = next(s for s in c.get("/admin/api/v1/analytics/routing/servers?window=24h").json()
                     if s["server_id"] == info["a"])
    assert (entry["requests"], entry["errors"], entry["error_rate"]) == (4, 1, 0.25)
    assert (entry["prompt_tokens"], entry["completion_tokens"]) == (3000, 300)


def test_a_route_gap_is_the_servers_second_number_not_its_fault_count():
    """#234: an engine's "no such route" answer is that server's capability number, not a fault.

    Server D served one request and was answered 404 once for a route it does not mount. #234's rule
    is that the gap must never move the fault count or the rate an operator judges a machine by, and
    #489 keeps that rule inside a single cell by printing `0 / 1`: the two are shown, never summed.
    REST reports the same numbers in both per-server views, so an agent and the page agree.
    """
    info = _seed(uuid.uuid4().hex[:8])
    pages = _pages(info)
    for name, html in pages.items():
        cells = _row(html, info["d"])
        assert cells[COLS.index("Requests")] == "2", name      # both attempts are in the total
        # the gap moves neither the fault count nor the rate — only the number after the slash
        assert cells[COLS.index("Errors / Unsupported")] == "0 / 1 0.0%", name
        # A server nobody asked for a missing route reads `0` in that second place, not a dash: the
        # window was measured, and it found no gap.
        assert _row(html, info["a"])[COLS.index("Errors / Unsupported")] == "1 / 0 25.0%", name
    with TestClient(app) as c:
        _login(c)
        routing = next(s for s in c.get("/admin/api/v1/analytics/routing/servers?window=24h").json()
                       if s["server_id"] == info["d"])
        usage = next(s for s in c.get("/admin/api/v1/analytics/servers?window=24h").json()
                     if s["server_id"] == info["d"])
    assert (routing["requests"], routing["errors"], routing["error_rate"]) == (2, 0, 0.0)
    assert routing["unsupported"] == 1
    assert (usage["count"], usage["errors"], usage["unsupported"]) == (2, 0, 1)


def test_a_chain_read_that_never_routed_is_the_machines_column_and_not_its_rate():
    """#752 option 3: the per-server view grows a column for route-level failures; #133's rate does not move.

    Server A carries one relay refusal — `server_id IS NULL`, `relay_server_id = A`, the shape the
    Responses-API state door writes when the router cannot reach the engine that owns a chain. The
    ruling's premise is that these two facts can disagree, so the test's point is the pair: the new
    column says one, and the attempt-shaped figures say as though nothing happened. Option 2's
    attempt-shaped row would have made A read `5 / 2 40 %` and was rejected for exactly that.

    Also checked: the column's own prose, because a number printed beside a fault count is the
    confusion this design has to defuse, and a 0 on a quiet server is a measured window rather than
    the em dash that means nothing was measured.
    """
    info = _seed(uuid.uuid4().hex[:8])

    # The reader behind the column counts the population it names and nothing else. Read before the
    # pages are rendered: this is the same event loop the seed used, and a page render starts its own.
    async def _read() -> tuple[dict, list[dict]]:
        factory = get_session_factory()
        async with factory() as session:
            since = utcnow() - timedelta(hours=24)
            counts = await analytics.relay_failures_by_server(session, since=since)
            rows = await analytics.server_rollup(session, since=since, user_id=None, is_admin=True)
        return counts, rows

    counts, rows = asyncio.run(_read())
    # One for this test's A. The map is the whole test database, so this names its own entry rather
    # than claiming the window held nothing else.
    assert counts[info["a"]] == 1, counts
    by_id = {r["id"]: r for r in rows}
    assert by_id[info["a"]]["relay_failures"] == 1
    # …and the attempt-shaped half is exactly what it was without that row.
    assert (by_id[info["a"]]["requests"], by_id[info["a"]]["errors"],
            by_id[info["a"]]["error_rate"]) == (4, 1, 0.25)
    assert by_id[info["b"]]["relay_failures"] == 0

    pages = _pages(info)
    for name, html in pages.items():
        cells = _row(html, info["a"])
        assert cells[COLS.index("Failed chain reads")] == "1", name
        assert cells[COLS.index("Requests")] == "4", name
        assert cells[COLS.index("Errors / Unsupported")] == "1 / 0 25.0%", name
        # A server whose chains were never read here reports the measured zero, not a dash.
        assert _row(html, info["b"])[COLS.index("Failed chain reads")] == "0", name
        # The header says which column this is not in, in as many words.
        head = _stats_head(html)
        assert "not in the Errors column beside it" in head, name
        assert "that pair counts what this machine answered" in head, name
    # The legend carries the same separation, for a reader who never hovers a header.
    legend = pages["dashboard"][pages["dashboard"].index("</table>"):]
    assert "<strong>Failed chain reads</strong> is a third thing" in legend
    assert "never in the percentage" in legend


# --------------------------------------------------------------------------- filters + hooks
def test_servers_page_stats_table_follows_its_filters():
    """The stats table must describe the servers the page's cards actually show."""
    info = _seed(uuid.uuid4().hex[:8])
    html = _pages(info, "?enabled=disabled")["servers"]
    segment = html[html.index('<table class="data server-stats">'):html.index("</table>")]
    assert f'<span class="muted">#{info["c"]}</span>' in segment
    assert f'<span class="muted">#{info["a"]}</span>' not in segment


def test_the_live_cell_hooks_survive_the_shared_component():
    """#120: dashboard.js refreshes these ids in place; renaming them silently kills live mode."""
    info = _seed(uuid.uuid4().hex[:8])
    html = _pages(info)["dashboard"]
    for hook in (f'id="live-status-{info["a"]}"', f'id="live-active-{info["a"]}"',
                 f'id="live-queued-{info["a"]}"'):
        assert hook in html, hook


# --------------------------------------------------------------------------- the field contract
def test_rollup_carries_every_documented_stat():
    info = _seed(uuid.uuid4().hex[:8])

    async def _go() -> list[dict]:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            return await analytics.server_rollup(
                session, since=utcnow() - timedelta(hours=24),
                user_id=admin.id, is_admin=True, min_samples=3,
            )

    rows = asyncio.run(_go())
    by_id = {r["id"]: r for r in rows}
    for key in ("a", "b", "c", "d"):
        assert set(analytics.PER_SERVER_STATS) <= set(by_id[info[key]]), key
    a = by_id[info["a"]]
    assert a["requests"] == 4 and a["errors"] == 1 and a["error_rate"] == 0.25
    assert a["unsupported"] == 0  # nothing was asked for a route it lacks (#234)
    assert a["prompt_tokens"] == 3000 and a["completion_tokens"] == 300
    assert (a["avg_queue_wait_ms"], a["avg_ttft_ms"], a["avg_latency_ms"]) == (250.0, 500.0, 5500.0)
    assert (a["prefill_tps"], a["decode_tps"], a["output_tps"]) == (2000.0, 20.0, 18.2)
    assert a["speed_samples"] == 3
    # #216: the counts each rate was measured over, so a page can say whether a missing figure is
    # short of served requests or short of served requests that generated text.
    assert a["speed_decode_samples"] == 3 and a["speed_output_samples"] == 3
    # The dashboard's window must keep the EWMA fields it used to render on its own (#120).
    assert "ewma_ttfb_ms" in a and "ewma_tps" in a and "error_rate_1h" in a
    b = by_id[info["b"]]
    assert b["requests"] == 0 and b["prefill_tps"] is None and b["error_rate"] is None
