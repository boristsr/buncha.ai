"""#479: the admin UI's typeface is chosen, and everything the stylesheet names is actually there.

Two failures a font change hides, and both are silent:

* **a `@font-face` whose `url(…)` does not resolve.** The page renders, in the fallback, on every visit,
  forever. The only trace is a 404 in an access log nobody reads, and the difference between "the font
  file is missing" and "the font was never written" is invisible from the page. So the check is
  mechanical: every font path in `style.css` is a file under `static/`, and every one of them answers on
  `/static` with real WOFF2 bytes.
* **a vendored font travelling without its licence.** SIL OFL 1.1 requires the licence text to be
  redistributed with the fonts. A repo that ships `AlloVariable.woff2` and not `OFL.txt` is a breach
  nobody would notice until someone downstream asked about it.

The third test is the part this change could have broken. Three of this UI's stacks are monospace on
purpose — the textarea an operator types into, `.copyable` and `.model-browser code` (the `docker run`
command and the model ids, which are pasted), and `.tooltip-id` (an id matched against `.env` or an API
payload). "Use the nicer font" is exactly the commit that sweeps those away, and a proportional font in a
copy-paste block changes what the block means.

The last test is #482's, and it is about what the browser is *told* rather than what it receives: a megabyte
of faces revalidated on every navigation is a round trip on the critical path of first paint, while the CSS
and JS have to keep asking because they change under their own names.

The three at the end are #484's, and they guard the other half of a chosen typeface: what it *cannot* draw.
Allo covers 716 codepoints and none of them are CJK, so a `zh-Hans` page needs its own chain, its own rule
about emphasis, and a guard that fails when the next non-Latin locale ships without either.

No browser runs under `TestClient`, so what is asserted is the contract the browser is handed: which faces
exist, at which weights, with which fallback, whether they can be fetched, and how long each one may be kept.
"""
from __future__ import annotations

import re

from fastapi.testclient import TestClient

from buncha_ai.main import STATIC_DIR, app
from buncha_ai.static_assets import IMMUTABLE_CACHE

STYLE_CSS = STATIC_DIR / "style.css"
FONTS = STATIC_DIR / "fonts"

_WOFF2_MAGIC = b"wOF2"


def _font_faces(css: str) -> list[str]:
    """Each `@font-face { … }` block, as written. This sheet keeps them flat, so no brace nesting."""
    return re.findall(r"@font-face\s*\{[^}]*\}", css)


def _font_urls(block: str) -> list[str]:
    return re.findall(r"url\([\"']?([^\"')]+)", block)


def _rule(css: str, selector: str) -> str:
    """The declarations of one flat rule, looked up by its exact selector."""
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match, f"style.css has no `{selector} {{ … }}` rule"
    return match.group(1)


def _font_family(declarations: str) -> list[str]:
    """The stack as separate faces, unquoted, so order can be asserted rather than substringed."""
    match = re.search(r"font-family:\s*([^;]+)", declarations)
    assert match, "the rule sets no font-family"
    return [one.strip().strip("\"'") for one in match.group(1).split(",") if one.strip()]


def test_every_font_the_stylesheet_names_is_a_file():
    """A `@font-face` pointing at a path nothing serves is a page in the fallback, forever, quietly."""
    css = STYLE_CSS.read_text(encoding="utf-8")
    faces = _font_faces(css)
    assert faces, "the sheet declares no font face at all — the UI is back on whatever the OS supplies"
    paths = [url for block in faces for url in _font_urls(block)]
    assert paths, "a font face with no src is not a font face"
    for url in paths:
        assert url.startswith("/static/"), f"{url} is not a path this app serves"
        on_disk = STATIC_DIR / url.removeprefix("/static/")
        assert on_disk.is_file(), f"{url} is named by style.css and is not in {STATIC_DIR}"


def test_the_vendored_fonts_serve_as_real_woff2():
    """Fetched the way a browser fetches them, and checked as fonts rather than as files.

    The magic-number check is the one that catches the boring corruption: a text-diffed or Git-LFS-stubbed
    binary arrives as a plausible-looking file that no font parser accepts.
    """
    with TestClient(app) as client:
        for name in sorted(path.name for path in FONTS.glob("*.woff2")):
            response = client.get(f"/static/fonts/{name}")
            assert response.status_code == 200, f"/static/fonts/{name} does not serve"
            assert response.content.startswith(_WOFF2_MAGIC), f"{name} is not a WOFF2 file"
            assert "font/woff2" in response.headers.get("content-type", ""), \
                f"{name} is served as {response.headers.get('content-type')}: a browser refuses that"


def test_the_ofl_licence_travels_with_the_fonts():
    """OFL 1.1: the licence text is redistributed *with* the fonts. It is not a footnote in a commit message."""
    assert (FONTS / "OFL.txt").is_file(), "the fonts are vendored and the licence is not"
    licence = (FONTS / "OFL.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE" in licence and "Version 1.1" in licence
    assert (FONTS / "README.md").is_file(), "and what is vendored, at which version, is written down somewhere"
    provenance = (FONTS / "README.md").read_text(encoding="utf-8")
    assert "allo-font@1.1.0" in provenance and "unmodified" in provenance.lower(), \
        "the provenance has to say where these bytes came from and that they were not altered"


def test_the_ui_font_sits_in_front_of_the_old_stack():
    """The fallback chain is not decoration: it is what renders when the font file cannot be fetched, and what renders text in a script Allo does not draw."""
    css = STYLE_CSS.read_text(encoding="utf-8")
    body = re.search(r"body\s*\{[^}]*\}", css)
    assert body, "the sheet has no body rule to carry the UI font"
    stack = re.search(r"font-family:\s*([^;]+);", body.group(0))
    assert stack and '"Allo"' in stack.group(1), f"the body stack is {stack and stack.group(1)!r}"
    for fallback in ("system-ui", "-apple-system", "Segoe UI", "Roboto", "sans-serif"):
        assert fallback in stack.group(1), f"{fallback} dropped from the fallback chain"


def test_every_weight_this_ui_uses_has_a_drawn_italic():
    """Weight coverage, and `font-display: swap` on every face.

    The obliques are static faces at one weight each, so a weight with no italic face is a synthesised slant:
    four weights in this sheet, four drawn italics. `swap` is the other half — `block` would show a blank
    page on a router panel reached over a link slow enough to matter.
    """
    css = STYLE_CSS.read_text(encoding="utf-8")
    faces = _font_faces(css)
    assert all("font-display: swap" in block for block in faces), \
        "a face without `font-display: swap` holds the text invisible while it downloads"
    variable = [block for block in faces if "AlloVariable" in block]
    assert variable and "font-weight: 100 900" in variable[0], "the variable face must cover the whole range"
    italic_weights = {re.search(r"font-weight:\s*(\d+)", block).group(1)
                      for block in faces if "italic" in block and re.search(r"font-weight:\s*(\d+)\s*[;}]", block)}
    assert italic_weights == {"400", "500", "600", "700"}, \
        f"italic faces exist for {sorted(italic_weights)}; style.css asks for 400, 500, 600 and 700"


def test_the_copy_paste_stacks_stay_monospace():
    """What an operator copies out of this UI stays fixed-width: the docker command, a model id, a key.

    Exact declarations, because these are the three rules a sweeping "use the nice font" edit would change
    without intending to.
    """
    css = STYLE_CSS.read_text(encoding="utf-8")
    for rule in ("textarea { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }",
                 "font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;"):
        assert rule in css, f"{rule!r} is gone from style.css"
    assert css.count("ui-monospace") >= 3, "one of the mono stacks collapsed into the UI font"


def test_the_number_columns_still_ask_for_tabular_figures():
    """The cost columns stay aligned, which is a request to the font rather than a property of the layout.

    Measured in Chromium against the vendored file at 32 px: proportional `111111` is 66 px wide and
    `000000` is 114 px, so a column of figures made of different digits *moves* without `tnum`. With
    `font-variant-numeric: tabular-nums` both are 114 px — the feature is in the file and the request reaches
    it. Losing these two declarations is a silent one: the table still looks like a table until someone reads
    a total down a column.
    """
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert css.count("font-variant-numeric: tabular-nums") >= 2, \
        "the money/stats columns no longer ask for tabular figures"
    for rule in (".stats-more dd { margin: 0; font-size: 0.92rem; font-variant-numeric: tabular-nums; }",
                 ".money { font-variant-numeric: tabular-nums; white-space: nowrap; }"):
        assert rule in css, f"{rule!r} is gone from style.css"


def test_the_font_is_told_to_be_kept_and_everything_else_to_be_asked_about():
    """#482: the caching instruction on every asset under `/static`, on both halves of the ruling.

    Asserted as a pair because the danger is the rule spreading rather than being absent. `immutable` on
    `style.css` would strand a panel on the old stylesheet after an upgrade — and on a running instance, where
    the sheet is served from disk, strand it on a CSS edit nobody can see them make. `immutable` on `OFL.txt`,
    which sits in the same directory as the faces, would strand a licence note a maintainer corrects in place.
    So the header is keyed by suffix, and both sides are named here:

    * every vendored WOFF2 carries the year-long instruction — on the 200 **and** on the 304 a warm cache
      actually sees, because a revalidation response missing the instruction is the half never delivered;
    * the stylesheet, a script, and the licence text beside the fonts carry no `Cache-Control` at all, so they
      revalidate as they did before this ticket existed.

    The rule `immutable` depends on is in `static_assets.py`: a font swap lands a **new filename**, because the
    name `style.css` points at is the name browsers were told to hold for a year.
    """
    with TestClient(app) as client:
        faces = sorted(path.name for path in FONTS.glob("*.woff2"))
        assert faces, "there is no vendored font to cache"
        for name in faces:
            response = client.get(f"/static/fonts/{name}")
            assert response.status_code == 200, f"/static/fonts/{name} does not serve"
            assert response.headers.get("cache-control") == IMMUTABLE_CACHE, \
                f"/static/fonts/{name} sent {response.headers.get('cache-control')!r}"

        for path in ("/static/style.css", "/static/ui.js", "/static/fonts/OFL.txt"):
            response = client.get(path)
            assert response.status_code == 200, f"{path} does not serve"
            assert "cache-control" not in response.headers, \
                f"{path} is told to keep bytes that change under their own name"

        first = client.get(f"/static/fonts/{faces[0]}")
        etag = first.headers.get("etag")
        assert etag, f"{faces[0]} is served without an ETag to revalidate against"
        again = client.get(f"/static/fonts/{faces[0]}", headers={"if-none-match": etag})
        assert again.status_code == 304, f"revalidating {faces[0]} answered {again.status_code}"
        assert again.headers.get("cache-control") == IMMUTABLE_CACHE, \
            "the 304 a warm cache sees does not carry the instruction"


# --------------------------------------------------------------------------- #484: a script Allo does not draw


def test_a_chinese_page_names_the_faces_that_draw_han():
    """#484: Allo draws no Han, so a Chinese page has to be told which gothic supplies it.

    Measured from the vendored `AlloVariable.woff2` with `fontTools`: 0 of 20,992 CJK ideographs, 0 of 64
    CJK punctuation, 0 of 240 half/full-width forms. Without a named chain the Han — and its punctuation, and
    its colon — arrive from `fontconfig`, while the digits and model ids stay in Allo: a two-font page by
    accident rather than by design.

    The selector is asserted as much as the contents. `:lang(zh) { font-family: … }` reads correct and does
    nothing: it puts the family on `<html>`, where `body`'s own declaration overrides it, because a
    declaration beats inheritance. `:lang(zh) body` is the shape that reaches the text.
    """
    css = STYLE_CSS.read_text(encoding="utf-8")
    stack = _font_family(_rule(css, ":lang(zh) body"))
    assert stack[0] == "Allo", f"a Chinese page no longer keeps Allo on the Latin: {stack}"
    for face in ("PingFang SC", "Microsoft YaHei", "Noto Sans SC"):
        assert face in stack, f"{face} dropped from the Han fallback: {stack}"
    assert stack[-1] == "sans-serif", f"the Han chain has no terminal fallback: {stack}"
    # `system-ui` is the OS's UI face: no Han on an English-language install, and a face of the OS's own
    # choosing on a Chinese one. Naming faces is what makes two operators' pages match, so they go first.
    assert stack.index("PingFang SC") < stack.index("system-ui"), \
        "the named gothics sit behind system-ui, so an English-locale OS is back to guessing"
    # The chain is a selector, so it needs the document to say what it is. `base.html` emits
    # `<html lang="{{ locale }}">`; if that ever stops matching the shipped tag, every rule above is dead
    # markup and the page is silently back on the English stack.
    with TestClient(app) as client:
        page = client.get("/?lang=zh-Hans")
    assert '<html lang="zh-Hans">' in page.text, \
        "a Chinese render does not declare its language, so `:lang(zh)` cannot reach it"


def test_a_chinese_page_does_not_slant_han():
    """Emphasis in Chinese is not a slant, and this sheet already says so about Latin (#479).

    The obliques are drawn rather than synthesised because "slant the glyphs" is what makes a warm font look
    cheapest. Han has no drawn oblique here at all, so `font-style: italic` on a Chinese `<em>` — which is how
    this UI voices an explanation in the Models and Server blurbs — would shear ideographs.
    """
    css = STYLE_CSS.read_text(encoding="utf-8")
    em = _rule(css, ":lang(zh) em")
    assert "font-style: normal" in em, "a Chinese <em> is back on a slant no font here draws"
    assert "font-weight" in em or "text-decoration" in em, \
        "the slant was taken away and nothing was given back: the explanation reads as plain text"


def test_every_shipped_locale_that_is_not_latin_has_its_own_chain():
    """The guard that makes the *next* language a decision rather than an oversight.

    `en` and `pir` draw entirely from Allo's Latin coverage and need nothing. Any other entry in
    `SUPPORTED_LOCALES` — today only `zh-Hans` — is a script Allo does not draw, so it fails here until its
    chain exists. That is what keeps a `zh-Hant` or a Japanese catalog from shipping as a page in
    `fontconfig`'s hands while looking perfectly finished to whoever added it.
    """
    from buncha_ai import i18n

    latin_only = {"en", "pir"}  # `pir` is English in a pirate hat, and drawn the same way
    css = STYLE_CSS.read_text(encoding="utf-8")
    for tag in i18n.SUPPORTED_LOCALES:
        primary = tag.split("-")[0]
        if primary in latin_only:
            continue
        assert f":lang({primary}) body" in css, (
            f"{tag} ships, but style.css names no chain for `{primary}` — and Allo draws none of its glyphs")
