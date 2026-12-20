"""The requests-over-time chart fits its card, and the caption says what a bar covers (#915).

The report: the analytics page drew a bar strip past the chart card's rounded edge to the
viewport's, and at hourly bucketing a 30-day window is 720 hairline bars. Two facets, one
ticket because the report ties them:

* **The bucket adapts to the span** — hourly while a bar can name its period, daily beyond two
  days (#351's ruled threshold). The bug #915 found: the threshold was only ever read for a fixed
  `?from=&to=` period, while a rolling window carries its length in `?window=` and `until` is None
  there — so the window the report screenshot showed (7 days, 30 days) charted every hour and drew
  168 to 720 bars. The span now decides the unit however it arrives.
* **The card contains the strip whatever the bucketing** — the bars are flex items with a 4 px
  floor each, so enough of them outgrow the card. `.chart` scrolls instead of bleeding: of clip,
  scale and scroll, clip hides bars, scale shrinks them under a pixel, and scroll keeps every bar
  reachable at its readable width. Pinned as a contract here (the bar count the adaptive bucketing
  allows, plus the scroll rule); the browser measurement that the strip paints inside the card at
  the reported shapes is in the ticket.

The caption follows the bucket: the unit sentence, the peak's unit and the drill target all track
what a bar covers — #391 left the day bucket reading "Each bar covers one 24 hours" because the
number was interpolated after "one"; #915 gives each unit its own complete sentences.
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    RequestLog,
    Server,
    User,
    utcnow,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"

TAG = "chart915"


@pytest.fixture(autouse=True)
def _ensure_schema():
    with TestClient(app):
        yield


@pytest.fixture(autouse=True)
def _seeded_world():
    """The ledger the charts read, seeded per test and taken back after it."""
    srv = _seed()
    yield srv
    _cleanup(srv)


# --------------------------------------------------------------------------- seeding helpers
def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303


def _seed() -> int:
    """One server and a 30-day ledger: an hourly row for each of the last 48 hours, then one row
    per day out to 29 days back. The hourly rows are the dense end (what a short window reads);
    the daily tail is the shape the report's long windows draw."""
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=(await s.exec(select(User).where(User.username == ADMIN_USER))).first().id,
                         name=f"{TAG}-srv", connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            now = utcnow()
            for h in range(48):
                s.add(RequestLog(ts=now - timedelta(hours=h), model_requested=f"{TAG}-m",
                                 status=200, server_id=srv.id, prompt_tokens=10, completion_tokens=5))
            for d in range(2, 30):
                s.add(RequestLog(ts=now - timedelta(days=d, hours=12), model_requested=f"{TAG}-m",
                                 status=200, server_id=srv.id, prompt_tokens=10, completion_tokens=5))
            await s.commit()
            return srv.id

    return asyncio.run(_go())


def _cleanup(server_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for row in (await s.exec(select(RequestLog).where(RequestLog.model_requested == f"{TAG}-m"))).all():
                await s.delete(row)
            srv = await s.get(Server, server_id)
            if srv:
                await s.delete(srv)
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- reading the page
def _page(query: str) -> str:
    with TestClient(app) as c:
        _login(c)
        r = c.get(f"/analytics?{query}")
        assert r.status_code == 200
        return r.text


def _legend(html: str) -> str:
    m = re.search(r'class="[^"]*chart-legend"[^>]*>(.*?)</p>', html, re.S)
    assert m, "the chart legend is gone from the page"
    return m.group(1)


def _bars(html: str) -> list[str]:
    return re.findall(r'<a class="bar-col" href="([^"]+)"', html)


def _span_hours(href: str) -> float:
    """The period one bar's link asks for, in hours — the drill target following the bucket."""
    q = parse_qs(urlsplit(href).query.replace("&amp;", "&"))
    fmt = "%Y-%m-%dT%H:%M"
    return (datetime.strptime(q["to"][0], fmt) - datetime.strptime(q["from"][0], fmt)).total_seconds() / 3600


# --------------------------------------------------------------------------- the bucket adapts
def test_a_short_window_charts_hours_and_the_caption_says_so():
    """Two days is still hourly — #351's threshold — and every sentence names the hour."""
    html = _page("window=48")
    legend = _legend(html)
    assert "Each bar covers one hour" in legend
    assert "req per hour." in legend
    assert "that hour alone." in legend
    assert "one day" not in legend, "the day copy leaked into an hourly window"
    bars = _bars(html)
    assert 24 <= len(bars) <= 48, f"a 48 h window charted {len(bars)} bars, expected the hourly range"
    assert all(_span_hours(h) == 1 for h in bars), "an hourly bar's drill target is not one hour"


def test_a_long_window_charts_days_and_the_caption_says_so():
    """#915's fix: the window carries its length, so past two days the bars are days.

    The report's shapes — 7 days and 30 days — used to chart 168 and 720 hourly bars past the
    card's edge; a 72 h window now charts three day buckets with the day copy and a day's drill.
    """
    html = _page("window=168")
    legend = _legend(html)
    assert "Each bar covers one day" in legend
    assert "req per day." in legend
    assert "that day alone." in legend
    assert "one hour" not in legend, "the hour copy leaked into a daily window"
    bars = _bars(html)
    assert 3 <= len(bars) <= 31, f"a 7 d window charted {len(bars)} bars, expected the daily range"
    assert all(_span_hours(h) == 24 for h in bars), "a daily bar's drill target is not one day"


def test_the_reported_shape_thirty_day_window_charts_one_bar_per_day():
    """The screenshot's window: 30 days of ledger, 30 bars — not 720 hairlines."""
    html = _page("window=720")
    bars = _bars(html)
    assert 28 <= len(bars) <= 31, f"the 30 d window charted {len(bars)} bars, expected one per day"
    assert "Each bar covers one day" in _legend(html)


def test_a_fixed_period_past_two_days_still_charts_days():
    """#351's half keeps working: the threshold was always read for `?from=&to=`, and the window
    half joining it must not move the period half."""
    now = utcnow()
    fmt = "%Y-%m-%dT%H:%M"
    q = f"from={(now - timedelta(days=5)).strftime(fmt)}&to={now.strftime(fmt)}"
    html = _page(q)
    legend = _legend(html)
    assert "Each bar covers one day" in legend
    bars = _bars(html)
    assert 4 <= len(bars) <= 6, f"a 5 d period charted {len(bars)} bars, expected the daily range"
    assert all(_span_hours(h) == 24 for h in bars)


# --------------------------------------------------------------------------- the card contains
def test_the_chart_rule_contains_the_strip_at_every_offered_window():
    """The overflow regression, as a contract (#915's first facet).

    The page offers four windows — 1h, 24h, 7d, 30d — and clamps `window` to 1 h .. 30 days, and a
    fixed period to the same 30 days. With the bucket adapting, the tallest strip any of them can
    draw is 48 hourly bars (two days, the hourly ceiling) or one bar per day (at most 31 across
    the clamped range); each bar is 4 px plus a 3 px gap, so the strip fits the card's column on a
    desktop. And whatever a future bucketing change does to that arithmetic, `.chart` scrolls
    inside the card instead of painting past it — the containment does not depend on the count.
    """
    for window, ceiling in ((1, 2), (24, 25), (168, 31), (720, 31)):
        html = _page(f"window={window}")
        n = len(_bars(html))
        assert n <= ceiling, f"window={window} charted {n} bars, past the {ceiling} the span allows"

    with TestClient(app) as c:
        _login(c)
        css = c.get("/static/style.css").text
    m = re.search(r"\.chart\s*\{([^}]*)\}", css)
    assert m, "the .chart rule is gone from the stylesheet"
    assert "overflow-x: auto" in m.group(1), (
        "the chart card no longer contains its strip: enough bars outgrow it and paint to the "
        "viewport's edge (#915). The card is the chart's container — it scrolls instead of bleeding."
    )