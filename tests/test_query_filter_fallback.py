"""#771: a mistyped filter in the URL answers the page, not the framework.

Every page here took its window, its flags and its server id as a typed FastAPI parameter, so a value
the reader mistyped was refused before the handler ran and the app-level validation handler in
`main.py` answered it with `422` and a JSON body. In a browser that is a page of JSON: the list, the
filter chips and the navigation are gone, and the sentence is framework vocabulary. #771 measured
thirteen such URLs, including `?window=` — what a URL with an emptied parameter looks like — and the
`?error_class=unsupported` filter #762 put on the dashboard, which is how a query string reaches an
address bar and a bookmark.

The assertions are #229's rule, which the string filters already followed: the page answers, with its
own default, and says in words which value it rejected. So every test below asks for the same page
twice — once with a valid value, once with a broken one — and checks that the broken one is still the
page, is reading the default, and names what it dropped.

The REST door is asserted in the other direction on purpose (#660): a machine caller reads JSON, so a
typed parameter on `/admin/api/v1` must still be refused by the framework.
"""
from __future__ import annotations

import asyncio
import html
import os
import re
from datetime import timedelta

from fastapi.testclient import TestClient

from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    utcnow,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

SERVED = "probe-served-model"
REFUSED = "probe-refused-model"
OLD = "probe-old-model"


def _seed() -> dict[str, object]:
    """Three ledger rows on one server, plus a key: served now, refused now, served five days ago.

    The two "now" rows are distinguishable by the page's own error filter, and the five-day-old row
    distinguishes the default 24-hour window from a wider one: a fallback that quietly read the whole
    fleet would list it, and #229's rule is that a filter says what it fell back to rather than
    looking like it answered the question.
    """
    out: dict[str, object] = {}

    async def _go() -> None:
        async with get_session_factory()() as session:
            srv = Server(name="probe-filter-fleet", owner_id=1,
                         engine_url="http://127.0.0.1:59993",
                         connect_mode=ConnectMode.direct, max_concurrent=4,
                         share_scope=ShareScope.owner)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            out["server_id"] = srv.id

            key = ClientKey(user_id=1, name=f"probe-filter-key-{srv.id}",
                            key_hash=hash_token(generate_client_key()),
                            key_prefix="sk-lr-probe")
            session.add(key)
            await session.commit()
            await session.refresh(key)
            out["key_id"] = key.id

            def log(model: str, hours_ago: float, status: int,
                    error_class: str | None) -> RequestLog:
                return RequestLog(ts=utcnow() - timedelta(hours=hours_ago),
                                  model_requested=model, model_resolved=model,
                                  server_id=srv.id, status=status, error_class=error_class,
                                  prompt_tokens=10, completion_tokens=5, latency_ms=40)

            session.add_all([
                log(SERVED, 0.2, 200, None),
                log(REFUSED, 0.1, 503, "queue_full"),
                log(OLD, 5 * 24, 200, None),
            ])
            # One catalog row, so the two pages whose filter is `?server=` have a server to list at all:
            # both build their groups from `ServerModel` rows, and a server with none would disappear
            # from them whatever the filter said.
            session.add(ServerModel(server_id=srv.id, model_id=f"{srv.name}/{SERVED}"))
            await session.commit()

    asyncio.run(_go())
    return out


def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False).status_code == 303


def _warn(page: str) -> str:
    """The page's one warning line, as a reader sees it: Jinja escapes the quotes around a rejected
    value (`&quot;`), so a test that wants to name that value reads the flash rather than the markup."""
    parts = (re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
             for m in re.finditer(r'class="flash flash-warn"[^>]*>(.*?)</div>', page, re.S))
    return " | ".join(parts)


def _listed(page: str) -> str:
    """The request-log table alone.

    #764 put a Model dropdown on this page, and a dropdown offers every model in the window whether
    or not the filter returned a row for it — so a model id being *in the page* no longer means a row
    for it was listed. These tests are about which rows came back, so they read the rows.
    """
    start = page.index('class="data request-log"')
    return page[start:page.index("</table>", start)]


def _assert_page_not_framework(client: TestClient, url: str) -> str:
    """200, HTML, and none of the framework's refusal vocabulary anywhere in it."""
    r = client.get(url)
    assert r.status_code == 200, f"{url}: {r.status_code} {r.text[:200]}"
    assert "text/html" in r.headers.get("content-type", ""), f"{url}: {r.headers.get('content-type')}"
    for phrase in ("int_parsing", "bool_parsing", "unable to parse string as an integer",
                   "Input should be a valid"):
        assert phrase not in r.text, f"{url} still answers the framework's vocabulary: {phrase}"
    return r.text


def test_a_mistyped_window_falls_back_to_the_default_and_says_so():
    _seed()
    with TestClient(app) as client:
        _login(client)
        page = _assert_page_not_framework(client, "/requests?window=abc")
        warn = _warn(page)
        assert 'window="abc" is not a number of hours' in warn, warn
        assert "showing the last 24 hours" in warn, warn
        # The fallback is the page's usual window, not the whole ledger: the five-day-old row is not
        # listed, so the note and the list agree.
        listed = _listed(page)
        assert SERVED in listed and REFUSED in listed
        assert OLD not in page


def test_an_emptied_parameter_is_said_rather_than_refused():
    """`?window=` is what a URL with the value deleted looks like, and it used to be a page of JSON."""
    _seed()
    with TestClient(app) as client:
        _login(client)
        page = _assert_page_not_framework(client, "/requests?window=")
        assert "window is empty — showing the last 24 hours." in _warn(page)


def test_a_number_outside_the_range_is_clamped_not_refused():
    """A window the page can read but cannot honour is not a typo: today's clamp still answers it."""
    _seed()
    with TestClient(app) as client:
        _login(client)
        widest = _assert_page_not_framework(client, "/requests?window=1000000")
        assert _warn(widest) == "", "a clamped window has nothing to say about itself"
        assert OLD in widest, "30 days is the clamp, so the five-day-old row is in range"

        narrowest = _assert_page_not_framework(client, "/requests?window=-5")
        assert _warn(narrowest) == ""
        assert OLD not in narrowest, "a negative window clamps to the smallest one the page reads"


def test_a_number_that_is_not_an_integer_is_a_typo_and_says_so():
    _seed()
    with TestClient(app) as client:
        _login(client)
        for raw in ("2.5", "1e9", "yesterday"):
            page = _assert_page_not_framework(client, f"/requests?window={raw}")
            assert f'window="{raw}" is not a number of hours' in _warn(page), _warn(page)


def test_every_window_page_falls_back_on_the_same_rule():
    """Analytics, Leaderboard, Digest and the plain-text digest all took `window: int`."""
    _seed()
    expectations = {
        "/analytics": "showing the last 24 hours",
        "/requests": "showing the last 24 hours",
        "/digest": "showing the last 24 hours",
        "/leaderboard": "showing the last 168 hours",  # this page's own default is a week
    }
    with TestClient(app) as client:
        _login(client)
        for route, phrase in expectations.items():
            page = _assert_page_not_framework(client, f"{route}?window=abc")
            warn = _warn(page)
            assert 'window="abc" is not a number of hours' in warn, f"{route}: {warn}"
            assert phrase in warn, f"{route}: {warn}"


def test_the_plain_text_digest_carries_the_same_caveat_inside_the_block():
    """The block is the artefact that leaves the page, so the note has to travel inside it (#408)."""
    _seed()
    with TestClient(app) as client:
        _login(client)
        r = client.get("/digest.txt?window=abc")
        assert r.status_code == 200, r.text[:200]
        assert "text/plain" in r.headers.get("content-type", "")
        assert 'note: window="abc" is not a number of hours — showing the last 24 hours.' in r.text


def test_a_fixed_period_replaces_the_window_so_nothing_fell_back():
    """With `?from=` in force the page reads that range, so a broken `window` is not a substitution."""
    _seed()
    with TestClient(app) as client:
        _login(client)
        start = (utcnow() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        page = _assert_page_not_framework(client, f"/requests?window=abc&from={start}")
        assert _warn(page) == "", f"a period is not a fallback: {_warn(page)}"
        assert SERVED in _listed(page)


def test_an_unparseable_flag_falls_back_to_off_and_names_the_list_it_is_showing():
    _seed()
    with TestClient(app) as client:
        _login(client)
        page = _assert_page_not_framework(client, "/requests?errors_only=maybe")
        warn = _warn(page)
        assert 'errors_only="maybe" is not yes or no' in warn, warn
        assert "listing every attempt, not only the failed ones" in warn, warn
        listed = _listed(page)
        assert SERVED in listed and REFUSED in listed  # off means the full list, and says so


def test_the_words_a_link_and_a_bookmark_both_use_still_work():
    """The helper's word list is pydantic's lax set, so the in-page `errors_only=1` is not a regression."""
    _seed()
    with TestClient(app) as client:
        _login(client)
        for spelling in ("1", "true", "yes", "on"):
            page = _assert_page_not_framework(client, f"/requests?errors_only={spelling}")
            assert _warn(page) == "", f"{spelling} should be accepted: {_warn(page)}"
            listed = _listed(page)
            assert REFUSED in listed and SERVED not in listed, f"{spelling} did not filter"
        for spelling in ("0", "false", "no", "off"):
            page = _assert_page_not_framework(client, f"/requests?errors_only={spelling}")
            assert _warn(page) == "", f"{spelling} should be accepted: {_warn(page)}"
            assert SERVED in _listed(page)


def test_two_rejected_filters_are_both_named_in_the_one_warning_line():
    """`_join_notes` is what keeps a second mistake from being swallowed by the first."""
    _seed()
    with TestClient(app) as client:
        _login(client)
        page = _assert_page_not_framework(client, "/requests?window=abc&errors_only=maybe")
        warn = _warn(page)
        assert 'window="abc"' in warn and 'errors_only="maybe"' in warn, warn


def test_the_models_page_falls_back_from_a_privacy_value_it_cannot_read():
    _seed()
    with TestClient(app) as client:
        _login(client)
        page = _assert_page_not_framework(client, "/models?privacy=maybe")
        warn = _warn(page)
        assert 'privacy="maybe" is not yes or no' in warn, warn
        assert "ordinary key, not a privacy-mode one" in warn, warn
        assert "Requestable now" in page  # the catalog is still the catalog


def test_an_id_filter_that_is_not_an_id_lists_every_server_and_says_which_filter_dropped():
    seeded = _seed()
    with TestClient(app) as client:
        _login(client)
        for route in ("/model-costs", "/model-params"):
            page = _assert_page_not_framework(client, f"{route}?server=not-an-int")
            warn = _warn(page)
            assert 'server="not-an-int" is not a server id' in warn, f"{route}: {warn}"
            assert "listing every server" in warn, f"{route}: {warn}"
            assert "probe-filter-fleet" in page, f"{route} lost the row it should still list"

        # A value that is an id still narrows, which is the other half of the same rule.
        narrowed = _assert_page_not_framework(
            client, f"/model-params?server={seeded['server_id']}")
        assert _warn(narrowed) == ""


def test_a_key_config_flag_the_page_cannot_read_is_off_and_said():
    seeded = _seed()
    with TestClient(app) as client:
        _login(client)
        key_id = seeded["key_id"]
        assert key_id is not None
        page = _assert_page_not_framework(client, f"/keys/{key_id}/config?include_params=maybe")
        warn = _warn(page)
        assert 'include_params="maybe" is not yes or no' in warn, warn
        assert "leaving the pinned generation params out" in warn, warn

        both = _assert_page_not_framework(
            client, f"/keys/{key_id}/config?include_params=maybe&include_models=nope")
        warn = _warn(both)
        assert 'include_params="maybe"' in warn and 'include_models="nope"' in warn, warn

        accepted = _assert_page_not_framework(client, f"/keys/{key_id}/config?include_params=1")
        assert _warn(accepted) == ""


def test_the_rest_door_still_answers_the_framework():
    """#660's rule in the other direction: a machine caller reads JSON, and must keep reading it.

    The analytics door has its own sentence for a window it cannot honour (`unsupported window
    'abc'`), and the share-picker's `exclude` is refused by the framework — both inside the JSON
    envelope, which is what an agent reads. #771 changes pages, not doors.
    """
    with TestClient(app) as client:
        _login(client)
        r = client.get("/admin/api/v1/analytics/requests?window=abc&limit=500")
        assert r.status_code == 422, r.text[:200]
        assert "application/json" in r.headers.get("content-type", "")
        assert "unsupported window" in r.text

        search = client.get("/users/search?q=probe&exclude=abc")
        assert search.status_code == 422, search.text[:200]
        assert "application/json" in search.headers.get("content-type", "")
