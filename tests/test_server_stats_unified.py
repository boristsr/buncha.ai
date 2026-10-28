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

from llm_router import models
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, RequestLog, Server, User, utcnow
from llm_router.monitor import analytics
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

# The served-request primitives above, and the cells they must produce.
SPEED_CELL = "2,000 / 20 / 18.2"
LATENCY_CELL = "250 / 500 / 5,500"
TOKENS_CELL = "3,000 / 300"

# Column order of the shared table, so a test can quote a cell by position.
COLS = (
    "Server", "Status", "Active / Queued", "Serving", "Requests", "Errors", "In / Out tok",
    "Queue / TTFT / Latency avg", "Tok/s avg", "TTFT / Latency (EWMA)", "Tok/s (EWMA)",
    "Pin · Warm",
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
    Refusal — `server_id IS NULL` (#133): the router's admission decision, nobody's load.
    """
    admin_id = _ensure_admin()
    names = {k: f"stat-{k}-{tag}" for k in ("a", "b", "c")}

    async def _go() -> dict[str, int]:
        factory = get_session_factory()
        async with factory() as session:
            ids: dict[str, int] = {}
            specs = (("a", True, False), ("b", True, True), ("c", False, False))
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
            # Out-of-queue refusal: never attributed to a server (#133).
            session.add(RequestLog(
                ts=now, model_requested=names["a"], user_id=admin_id, server_id=None,
                status=503, error_class="queue_full",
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
    return [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th[^>]*>(.*?)</th>", head)]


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
    # Identical labels, including the window each column names — not three vocabularies.
    assert heads["dashboard"] == heads["servers"] == heads["analytics"]
    labels = heads["dashboard"]
    assert [lab.split(" (")[0] for lab in labels[:4]] == list(COLS[:4])
    for label in ("Requests (24 h)", "Errors (24 h)", "In / Out tok (24 h)",
                  "Queue / TTFT / Latency avg (ms)", "Tok/s avg (24 h)",
                  "TTFT / Latency (EWMA ms)", "Tok/s (EWMA)", "Pin · Warm"):
        assert label in labels, label
    # The two measurements that used to be confusable are labelled apart, and the page says so.
    legend = pages["dashboard"][pages["dashboard"].index("</table>"):]
    for phrase in ("mean of per-request rates", "live estimate over the last few requests",
                   "fewer than 3 served requests", "Out-of-queue refusals"):
        assert phrase in legend[:1500], phrase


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
    assert cells[COLS.index("Errors")] == "1 25.0%"
    assert cells[COLS.index("In / Out tok")] == TOKENS_CELL
    assert cells[COLS.index("Queue / TTFT / Latency avg")] == LATENCY_CELL
    assert cells[COLS.index("Tok/s avg")] == SPEED_CELL
    # No runtime state exists for a test server, so the live columns are dashes — and the
    # windowed average is a real number beside them, not a replacement for them.
    assert cells[COLS.index("TTFT / Latency (EWMA)")] == "— / —"
    assert cells[COLS.index("Tok/s (EWMA)")] == "—"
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
    assert cells[COLS.index("Errors")] == "0 —"          # no attempts → no rate to claim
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
    assert cells[COLS.index("Errors")] == "1 100.0%"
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
        assert cells[COLS.index("Errors")] == "1 25.0%", name
    # The disabled server's row proves the same for a server whose only row is a failure.
    assert _row(pages["analytics"], info["c"])[COLS.index("Requests")] == "1"
    # REST keeps reporting the same counts, so an agent and a page agree.
    with TestClient(app) as c:
        _login(c)
        entry = next(s for s in c.get("/admin/api/v1/analytics/routing/servers?window=24h").json()
                     if s["server_id"] == info["a"])
    assert (entry["requests"], entry["errors"], entry["error_rate"]) == (4, 1, 0.25)
    assert (entry["prompt_tokens"], entry["completion_tokens"]) == (3000, 300)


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
    for key in ("a", "b", "c"):
        assert set(analytics.PER_SERVER_STATS) <= set(by_id[info[key]]), key
    a = by_id[info["a"]]
    assert a["requests"] == 4 and a["errors"] == 1 and a["error_rate"] == 0.25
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
