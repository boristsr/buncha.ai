"""#1145: the tab icon is the buncha.ai mark, and the link the browser is handed actually resolves.

`base.html` is the shell every page extends, so one `<head>` decides the icon for the whole panel. Three
failures that change nothing visible on the page and are therefore silent:

* **a `rel="icon"` whose `href` is not a file.** The browser falls back to its own default globe, on every
  visit, forever — the page still looks correct, so the only trace is a 404 in an access log nobody reads.
  Same failure class as a `@font-face` pointing at a missing face (`tests/test_ui_typeface.py`), and the
  check is the same: every icon path in the template is a file under `static/` and answers on `/static`
  with real image bytes.
* **the bytes drifting from the mark the marketing site uses.** The logo is vendored from
  `github.com/boristsr/buncha.ai-website`, not re-drawn here. A vector edited on one side only makes the
  panel and the website disagree, so what is pinned is the identity of what shipped: an SVG of this viewBox
  with no external reference, and a raster of the size `apple-touch-icon` expects.
* **a mark the CSP would block.** `SecurityHeaders` (#281) sets `img-src 'self'`, and a favicon is fetched
  under `img-src`. An inlined copy that pulls its art from another host is a tab icon that silently never
  loads, so the file must be self-contained.

The last test is the cache half. `static_assets.AssetFiles` (#482) gives a year only to font bytes; an icon
is not a font, and it changes under its own name like `style.css` does, so it must keep revalidating. The
bug that would hide here is a widened suffix rule: `immutable` on the icon strands every browser on the old
mark with nothing on the page to show it.
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from buncha_ai.main import STATIC_DIR, app

TEMPLATES = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/templates"
BASE_HTML = TEMPLATES / "base.html"

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_SVG_START = b"<svg"


def _icon_links(html: str) -> list[tuple[str, str]]:
    """Each icon `<link>` as `(rel, href)`, in document order.

    Only the same-origin `/static` ones matter here; a `rel` that is not an icon (stylesheet, manifest) is
    not this contract, and an absolute URL would be a third-party icon the CSP would refuse.
    """
    links = []
    for tag in re.findall(r"<link\b[^>]*>", html):
        rel = re.search(r'rel="([^"]+)"', tag)
        href = re.search(r'href="([^"]+)"', tag)
        if rel and href and rel.group(1) in {"icon", "apple-touch-icon"}:
            links.append((rel.group(1), href.group(1)))
    return links


def test_the_shell_declares_an_icon_for_every_page():
    """A `<head>` with no icon link means the panel has no brand mark at all, on every page."""
    links = _icon_links(BASE_HTML.read_text(encoding="utf-8"))
    assert links, "base.html declares no favicon"
    rels = {rel for rel, _ in links}
    assert "icon" in rels, "no `rel=\"icon\"` link — desktop tabs get the browser's default globe"
    assert "apple-touch-icon" in rels, "no iOS home-screen icon"


def test_every_icon_the_shell_names_is_a_file_and_answers():
    css = BASE_HTML.read_text(encoding="utf-8")
    for _rel, href in _icon_links(css):
        assert href.startswith("/static/"), f"{href} is not a path this app serves"
        on_disk = STATIC_DIR / href.removeprefix("/static/")
        assert on_disk.is_file(), f"{href} is named by base.html and is not in {STATIC_DIR}"

    with TestClient(app) as client:
        for _rel, href in _icon_links(css):
            response = client.get(href)
            assert response.status_code == 200, f"{href} does not serve"
            assert response.content, f"{href} serves no bytes"
            if href.endswith(".svg"):
                assert response.content[:4] == _SVG_START, f"{href} is not an SVG document"
                assert "image/svg+xml" in response.headers.get("content-type", ""), f"{href} is not typed as SVG"
            else:
                assert response.content[:8] == _PNG_MAGIC, f"{href} is not a PNG"
                assert "image/png" in response.headers.get("content-type", ""), f"{href} is not typed as PNG"


def test_the_svg_is_self_contained_so_the_content_security_policy_can_serve_it():
    """`img-src 'self'` (#281) refuses a favicon whose art lives on another host, quietly."""
    svg = (STATIC_DIR / "buncha-logo-gpu.svg").read_text(encoding="utf-8")
    assert 'xmlns="http://www.w3.org/2000/svg"' in svg
    assert not re.search(r"(xlink:href|href)=\"https?://", svg), "the icon fetches art from another origin"
    assert "<script" not in svg.lower(), "an icon with a script is served into every page's tab"


def test_the_icon_is_the_buncha_mark_not_a_placeholder():
    """A re-drawn or resized substitute still passes the resolve test, so the mark itself is pinned."""
    svg = (STATIC_DIR / "buncha-logo-gpu.svg").read_text(encoding="utf-8")
    assert 'viewBox="0 0 512 512"' in svg, "the icon is not the 512-box artwork from the website"
    assert "Buncha.ai logo" in svg, "the icon lost its aria-label, so a tab icon announces nothing"
    # The PNG is the raster iOS reads; below 180 px the home-screen tile is upscaled mush.
    png = (STATIC_DIR / "buncha-logo-gpu.png").read_bytes()
    assert png[:8] == _PNG_MAGIC
    width = int.from_bytes(png[16:20], "big")
    assert width >= 180, f"apple-touch-icon wants at least 180 px, this PNG is {width}"


def test_the_icon_revalidates_rather_than_being_held_for_a_year():
    """#482's ruling is fonts only. `immutable` on an icon strands browsers on a superseded mark."""
    with TestClient(app) as client:
        for path in ("/static/buncha-logo-gpu.svg", "/static/buncha-logo-gpu.png"):
            response = client.get(path)
            assert response.status_code == 200
            assert "immutable" not in response.headers.get("cache-control", ""), (
                f"{path} told the browser to hold the icon without asking"
            )
        first = client.get("/static/buncha-logo-gpu.svg")
        etag = first.headers.get("etag")
        assert etag, "the icon sent no ETag, so a warm cache cannot revalidate it"
        again = client.get("/static/buncha-logo-gpu.svg", headers={"if-none-match": etag})
        assert again.status_code == 304, "the icon cannot answer a conditional request"
