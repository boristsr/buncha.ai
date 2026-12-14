"""#810: an icon SVG with no stylesheet behind it must not render hundreds of pixels.

The maintainer's screenshot showed the Servers page's regenerate dice and the shared-with-all globe
at hundreds of pixels instead of the CSS's 0.9em/0.8em. The browser probe in the ticket measured the
same shapes at 12 px on a current devnext build — correct — and the shipped-sprite hypothesis was
tested and wrong, so the symptom is not the markup of today. It is the state the screenshot caught:
markup present, stylesheet absent, stale or failed to apply. An SVG with no size rule and no
intrinsic size falls back to the replaced-element default (300x150, or the flex stretch of its
container), which is exactly the hundreds of pixels in the shot.

The fix is that the state cannot produce the symptom: every icon SVG carries intrinsic `width` and
`height` attributes. A presentation attribute loses to any stylesheet rule, so on a current build
nothing changes — the em sizes still win — and with no stylesheet at all the icon draws at 16x16 px
beside its words instead of filling the card. The ticket's own probe tested this exact shape
(intrinsic attributes plus the em rules) and measured it correct.

The icons live in three templates: the die as the `roll_icon()` macro in `_icons.html` (used on the
servers and settings pages), the copy affordance inline in `keys.html`, the sharing badges inline in
`servers.html`. Pinned here is that contract, read off the templates themselves — Jinja serves these
files from disk, so the template *is* the served markup — in the static shape this repo's layout
tests write.
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from buncha_ai.main import app

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/templates"
ICON_FILES = ("_icons.html", "keys.html", "servers.html")
ICON_CLASSES = {"roll-icon", "copy-icon", "tag-icon"}
SVG_TAG = re.compile(r"<svg\b[^>]*>")
CLASS_ATTR = re.compile(r'class="([^"]*)"')


def _icon_svgs(html: str) -> list[str]:
    out = []
    for tag in SVG_TAG.findall(html):
        match = CLASS_ATTR.search(tag)
        classes = match.group(1).split() if match else []
        if set(classes) & ICON_CLASSES:
            out.append(tag)
    return out


def test_every_icon_template_carries_an_intrinsic_size():
    """Each of the three templates holds at least one icon SVG, and none of them is un-sized.

    The per-template half is the subject guard: a template that stops carrying its icon means this
    file's contract moved, not that the page got safer.
    """
    for name in ICON_FILES:
        icons = _icon_svgs((TEMPLATE_DIR / name).read_text(encoding="utf-8"))
        assert icons, f"{name} carries no icon SVG, and this file's subject moved"
        for tag in icons:
            assert 'width="16"' in tag and 'height="16"' in tag, \
                f"{name}: an icon SVG without an intrinsic size can render hundreds of pixels: {tag}"


def test_the_stylesheet_still_owns_the_size_the_icons_render_at():
    """The attributes are the fallback, not the size: the em rules must stay the live answer.

    Without this half the contract could be honoured by deleting the stylesheet rules and letting
    every icon sit at 16 px forever — correct in the fallback state, wrong in the normal one, where
    the icon is meant to scale with its button's text.
    """
    with TestClient(app) as client:
        css = client.get("/static/style.css").text
    for name in ("roll-icon", "copy-icon", "tag-icon"):
        rule = re.search(rf"\.{name}\s*\{{[^}}]*\}}", css)
        assert rule and "width:" in rule.group(0) and "height:" in rule.group(0), \
            f".{name} no longer sizes itself; the intrinsic attributes would become the size"
