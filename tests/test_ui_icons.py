"""#796: no emoji in the interface.

The hit the UI-smell audit found was `U+1F3B2` (DIE) used as the regenerate control's icon on five
buttons, typed *inside* them — so the glyph was in the button's accessible name and a screen reader
read "dice regenerate name". Emoji is also the one iconography this app cannot ship well: it ships no
icon font and loads no CDN (#281, #687), so a glyph is whichever picture the operator's platform
happens to draw, at whatever weight that font uses, beside hand-drawn single-weight SVG icons.

The rule is guarded where a glyph can actually arrive, which is three places rather than one:

* **the template sources**, comments included — a Jinja comment is exactly where the next copy edit
  hides one, and a comment is also where a reader learns to write the next button;
* **every locale's live catalog entries** — hint copy is translated, so a merge or a translator can
  carry a glyph into a language the English no longer has;
* **a rendered page**, and specifically the accessible name of the control that had the problem.

Deliberately *not* forbidden: `✕`, `↑`, `↓` (`U+2715`, `U+2191`, `U+2193`) and `→`. Those are
single-weight typographic glyphs, not emoji — `virtual.html` uses them as compact control labels with
a full `aria-label` beside them, and `→` appears in prose — and #796 rules that case separately from
emoji decoration.
"""
from __future__ import annotations

import os
import re
import unicodedata

from babel.messages.pofile import read_po
from fastapi.testclient import TestClient

from buncha_ai import i18n
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

REPO = i18n.LOCALE_DIR.parent          # `buncha_ai/`
TEMPLATE_DIR = REPO / "templates"

# Ranges whose code points *are* pictures rather than type. See the module docstring for why the
# dingbat and arrow blocks stay out.
EMOJI_RANGES: tuple[tuple[int, int], ...] = (
    (0x1F000, 0x1FAFF),   # emoji pictographs: dice, cards, faces, gestures, extended-A
    (0x2600, 0x26FF),     # misc symbols: ☀ ⚠ ⌛ — drawn as emoji on every current platform
    (0xFE0F, 0xFE0F),     # variation selector-16: "render this as the emoji presentation"
    (0x200D, 0x200D),     # zero-width joiner, whose only use is gluing emoji into one sequence
)


def _emoji_in(text: str) -> list[str]:
    """The characters in `text` that are emoji, as `U+XXXX (NAME)` for a failure message."""
    hits = []
    for ch in text:
        code = ord(ch)
        if any(low <= code <= high for low, high in EMOJI_RANGES):
            hits.append(f"U+{code:04X} {unicodedata.name(ch, 'unnamed')}")
    return hits


def test_no_template_source_holds_an_emoji():
    """Templates and their comments are where a glyph gets typed in the first place."""
    offenders: list[str] = []
    for path in sorted(TEMPLATE_DIR.glob("*.html")):
        hits = _emoji_in(path.read_text(encoding="utf-8"))
        if hits:
            offenders.append(f"{path.name}: {', '.join(sorted(set(hits)))}")
    assert not offenders, (
        "an emoji is in a template, so it reaches a rendered page: " + "; ".join(offenders)
    )


def test_every_page_that_references_the_sprite_defines_it():
    """An `<use href="#icon-roll">` with no `<symbol>` in the document paints nothing, silently.

    The sprite is per-page rather than global (`_icons.html` says why), so a third page that calls
    `roll_icon()` without `icon_defs()` gets a blank icon and no error — the failure this guards. It
    is checked on the sources rather than on a render because a page nobody renders in the test would
    otherwise be invisible.
    """
    offenders: list[str] = []
    for path in sorted(TEMPLATE_DIR.glob("*.html")):
        if path.name == "_icons.html":
            continue  # the file that defines both macros, so it names `roll_icon()` without calling it
        source = path.read_text(encoding="utf-8")
        if "roll_icon()" not in source:
            continue
        if "icon_defs" not in source or "{{ icon_defs() }}" not in source:
            offenders.append(path.name)
    assert not offenders, (
        "these pages reference the icon without carrying the sprite: " + ", ".join(offenders)
    )


def test_no_live_catalog_entry_holds_an_emoji():
    """A translated sentence must not carry a glyph the English has stopped using.

    Only live entries are read. Babel keeps a re-worded message's old entry in the file as an
    obsolete one so a translator's work is not deleted, and the render never resolves those — the
    `#~` lines are history, not UI.
    """
    offenders: list[str] = []
    for locale in i18n.SUPPORTED_LOCALES:
        with i18n.catalog_path(locale).open("rb") as handle:
            catalog = read_po(handle, locale=i18n.babel_tag(locale))
        for message in catalog:
            parts = [message.id, message.string]
            text = "".join(p if isinstance(p, str) else " ".join(p or ()) for p in parts)
            hits = _emoji_in(text)
            if hits:
                offenders.append(f"{locale}: {', '.join(sorted(set(hits)))} in {text[:60]!r}")
    assert not offenders, "an emoji is in a catalog: " + "; ".join(offenders)


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def _strip_tags(markup: str) -> str:
    return re.sub(r"<[^>]+>", "", markup).strip()


def test_a_regenerate_button_announces_only_its_words():
    """The control the ticket was about: its accessible name is the label, with no picture in it.

    The icon is still there for the eye, so the assertion also requires it — an icon deleted instead
    of hidden would fix the accessibility name by taking the affordance away, and the buttons would
    read as three plain words doing nothing until clicked.
    """
    with TestClient(app) as client:
        _login(client)
        page = client.get("/servers").text

    assert not _emoji_in(page), f"the Servers page rendered emoji: {_emoji_in(page)}"
    assert 'id="icon-roll"' in page, "the sprite the icon references is not on the page"
    buttons = re.findall(r"<button[^>]*data-roll-name[^>]*>(.*?)</button>", page, re.S)
    assert buttons, "the Servers page renders no regenerate button at all"
    for markup in buttons:
        name = _strip_tags(markup)
        assert name in {"Regenerate name", "Regenerate label"}, f"accessible name is {name!r}"
        assert 'aria-hidden="true"' in markup, "the icon is in the accessibility tree"
        assert 'href="#icon-roll"' in markup, "the icon was removed rather than hidden"
