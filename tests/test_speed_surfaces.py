"""#202: average tokens/sec per server, per model and per (server, model) on the pages.

`speed_report` (#86) computed prefill / decode / output averages and reported them only through
`GET /admin/api/v1/analytics/speed` (and the model catalog), while the dashboard's single `Tok/s`
column was the live EWMA — a different measurement that looks identical in a header. These tests
seed two servers whose request timings make the arithmetic unambiguous, then check that each page
renders the windowed average, keeps the EWMA distinct, states the window, and honours the
`min_samples` gate so a one-sample model shows an em dash rather than a speed.

Timings: 1,000 prompt tokens in 500 ms of TTFT → 2,000 prefill tok/s; 100 completion tokens in the
5.0 s after it → 20 decode tok/s; 100 tokens in 5.5 s total → 18.2 output tok/s.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, RequestLog, Server, ServerModel, User, utcnow
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

PROMPT, TTFT, COMPL, LAT = 1000, 500.0, 100, 5500.0
PREFILL_CELL = "2,000 / 20 / 18.2"  # #112 separators, values rounded to one decimal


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
def test_dashboard_shows_average_tps_beside_the_ewma_and_labels_both():
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/").text
    # Two columns, named so they cannot be mistaken for each other (#202). #204 moved both into
    # the shared per-server component, so the labels are matched on their closing tag.
    assert "Tok/s (EWMA)</th>" in html
    assert "Tok/s avg (24 h)</th>" in html
    # The averaged row, and the below-gate row rendering an em dash instead of a speed.
    assert PREFILL_CELL in _row(html, f"{info['name_a']} <span class=\"muted\">#{info['a']}</span>",
                                "<h2>Servers</h2>")
    cold = _row(html, f"{info['name_b']} <span class=\"muted\">#{info['b']}</span>", "<h2>Servers</h2>")
    assert "—" in cold and PREFILL_CELL not in cold
    # The window and the gate are stated, not implied by a bare header.
    legend = html[html.index("</table>", html.index("<h2>Servers</h2>")):][:1500]
    assert "live estimate over the last few requests" in legend
    assert "last 24 h" in legend
    assert "fewer than 3 served requests" in legend


# --------------------------------------------------------------------------- servers page
def test_server_card_model_table_shows_per_server_model_speeds():
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert '<th class="num">Tok/s avg (24 h)</th>' in html
    assert PREFILL_CELL in _row(html, f"<td>{info['model_a']}</td>")
    cold = _row(html, f"<td>{info['model_b']}</td>")
    assert "—" in cold and PREFILL_CELL not in cold
    assert "fewer than 3 served requests for that model here" in html


# --------------------------------------------------------------------------- models page
def test_model_browser_has_speed_columns_for_concrete_and_bare_ids():
    tag = uuid.uuid4().hex[:8]
    info = _seed(tag)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/models").text
    assert '<th class="num">Tok/s avg (24 h)</th>' in html
    # Per (server, model) on the namespaced id, and per bare id pooled across its servers.
    assert PREFILL_CELL in _row(html, f'<code class="copyable">{info["name_a"]}/{info["model_a"]}</code>')
    assert PREFILL_CELL in _row(html, f'<code class="copyable">{info["model_a"]}</code>')
    cold = _row(html, f'<code class="copyable">{info["model_b"]}</code>')
    assert "—" in cold and PREFILL_CELL not in cold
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
    for header in ('<th class="num">Prefill tok/s (avg)</th>',
                   '<th class="num">Decode tok/s (avg)</th>',
                   '<th class="num">Output tok/s (avg)</th>'):
        assert html.count(header) == 1  # the by-model table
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
