"""#813: a flag beside the language name, so an unexpected language is seen before it is read.

The request: *"put a flag icon next to language selection so it's easy to identify if the page is
currently in a language you don't understand"*. The maintainer ruled (2026-12-14, comments 24461 and
24462): **real flags, his mapping** — English to the Australian flag (he reads the UI in en-AU),
Pirate English to the Australian flag too (the pirate flag "won't be immediately obvious", and a joke
glyph in the one control that says "unexpected language" undercuts it), and zh-Hans to the PRC flag;
any future locale gets "the correct or most recognisable flag" for the people who read it. Option A
(one globe for every language) and option C (a styled text badge) were rejected: the first does not
distinguish which language, the second is something you read, and reading is what the feature exists
to avoid.

The marker sits beside the current-language name in the topbar summary, and it follows the *resolved*
locale — the language actually on screen — including the Automatic state, where the summary already
names the resolved language and the flag must not imply a choice was made or missed.

Repo rules bind the drawing: no icon font, no CDN, no emoji (#281, #687, #796) — each flag is a
hand-drawn inline SVG in the flag's own colours, with the intrinsic size #810 just pinned for the
other icons, so no stylesheet state can blow the marker up.
"""
from __future__ import annotations

import os
import re

from fastapi.testclient import TestClient

from buncha_ai.i18n import LOCALE_FLAGS, PSEUDO_LOCALE, SOURCE_LOCALE, ZH_HANS_LOCALE
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

AU_BLUE = "#00247d"
CN_RED = "#de2910"
FLAG_SVG = re.compile(r'<svg class="locale-flag"[^>]*>.*?</svg>', re.S)


def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _rendered(client: TestClient, lang: str | None = None) -> str:
    if lang is not None:
        client.get(f"/?lang={lang}")  # the URL's language becomes this browser's session choice
    return client.get("/").text


def test_the_mapping_is_the_ruling_mapping():
    assert LOCALE_FLAGS == {SOURCE_LOCALE: "au", PSEUDO_LOCALE: "au", ZH_HANS_LOCALE: "cn"}, \
        "the ruling maps en and pir to the Australian flag and zh-Hans to the PRC flag"


def test_the_default_page_carries_the_australian_flag_beside_the_language_name():
    with TestClient(app) as client:
        _login(client)
        html = _rendered(client)
    flags = FLAG_SVG.findall(html)
    assert flags, "the topbar summary carries no flag marker"
    assert AU_BLUE in flags[0], "the English page's marker is not the Australian flag"


def test_the_pirate_page_carries_the_australian_flag_too():
    with TestClient(app) as client:
        _login(client)
        html = _rendered(client, PSEUDO_LOCALE)
    flags = FLAG_SVG.findall(html)
    assert flags and AU_BLUE in flags[0], \
        "pirate English wears the Australian flag by the ruling, not a joke glyph"


def test_the_chinese_page_carries_the_prc_flag():
    with TestClient(app) as client:
        _login(client)
        html = _rendered(client, ZH_HANS_LOCALE)
    flags = FLAG_SVG.findall(html)
    assert flags and CN_RED in flags[0], "zh-Hans wears the PRC flag, per the ruling"


def test_the_flag_marker_carry_an_intrinsic_size():
    """#810's contract, carried over: no stylesheet state may blow the marker up to hundreds of px."""
    with TestClient(app) as client:
        _login(client)
        html = _rendered(client, ZH_HANS_LOCALE)
    for tag in FLAG_SVG.findall(html):
        assert 'width="16"' in tag and 'height="16"' in tag, \
            f"an icon SVG without an intrinsic size can render hundreds of pixels: {tag}"


def test_the_stylesheet_sizes_the_flag_to_sit_beside_its_name():
    with TestClient(app) as client:
        css = client.get("/static/style.css").text
    rule = re.search(r"\.locale-flag\s*\{[^}]*\}", css)
    assert rule and "width:" in rule.group(0) and "height:" in rule.group(0), \
        "the flag has no size rule of its own"
