"""#353: the UI locale pipeline, pinned at the four places a mistake would show up.

The ticket is the maintainer's ask for a second UI language they can read themselves — Pirate — built
on *"the same localisation workflow that something like chinese and other languages will eventually
use"*. That rules out the cheap version: a render-time English transform would prove nothing about
extraction, catalogs, translator tooling or coverage. So `buncha_ai.i18n` is ordinary gettext, and
`locale/pir/messages.po` is an ordinary catalog that happens to be authored by a script.

What this file guards, and why each one is a real failure rather than a nit:

* **English is byte-for-byte what it was before the pipeline existed.** `{% trans %}` wrapping is a
  refactor of the source locale's own copy, so a page must not gain or lose a word. The visible copy
  is asserted here; `tests/test_page_payload.py` and the rest of the suite hold the markup.
* **The locale chain resolves in one order and never refuses.** `?lang=` → the account's stored
  preference → this browser's session cookie → what the browser advertises → `ui_locale` → `en`
  (#353's follow-up, comment 10979, widened the two middle rungs). A browser extension that appends
  `?lang=fr` must get a working English page, not a 400, and a browser that advertises only languages
  this build has no catalog for must not get a page that claims a language it cannot speak.
* **A missing entry falls back to the message id, and never to a blank label.** That is what lets a
  partly translated language ship as a working page plus a coverage number.
* **Coverage and drift are measured, not asserted blindly.** `pir` is pinned at 100 %, the catalogs
  must agree with what extraction finds in both directions, and **no** Pirate entry may equal its
  English source at all — a catalog that renders English while reporting 100 % is the failure this
  whole design exists to make impossible. #388 is the proof the guard was worth having: it used to
  allow identical copy on the ids `KEEP_ENGLISH` named, and 51 of 91 entries were using that allowance
  when the maintainer noticed his dashboard was still in English. Those ids now keep their word inside
  a decoration, and the list is pinned to the copy it produces rather than to the exemption it grants.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from babel.core import Locale
from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po
from fastapi.testclient import TestClient
from pydantic import ValidationError
from scripts.locale import author, briefs
from scripts.locale import extract as extract_mod
from scripts.locale import sync as sync_mod
from scripts.locale.sync import check_plural_forms, silently_english, translation_loss
from sqlmodel import select

from buncha_ai import i18n
from buncha_ai.config import Settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.settings_runtime import reset_runtime_settings, set_runtime_setting

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Copy that comes straight out of the templates' own `{% trans %}` bodies. If the English page stops
# containing these, wrapping changed the source language rather than only marking it up.
ENGLISH_MARKERS = {
    "/": ["Dashboard", "Admin (all activity)", "Requests in flight", "No servers yet.", "Recent activity"],
    "/keys": ["Client Keys", "Create a key", "Your keys", "Sign out"],
    "/profile": ["Profile", "Change password", "Save language"],
}
# The `/keys` page's own intro paragraph, held aside as a constant because it is 451 characters and
# would swallow the table below it. It is kept as the message id and nothing else: `<code>`, `<em>` and
# `<a href>` in one line, which makes it the best end-to-end proof on the page that a protected span
# came through the author in place — a translated sentence that broke a tag would not match.
KEYS_INTRO = (
    'Keys authenticate the OpenAI-compatible requests your clients send to '
    "<code>/v1</code>. A key's full value is shown once, at creation, and never again — "
    'store it now; afterward only its prefix is kept. A program that <em>configures</em> '
    'the router — registers servers, mints these keys, edits its own profile — needs an '
    'agent token instead, on the <a href="/tokens">Tokens</a> page: those authenticate '
    '<code>/admin/api/v1</code>, not <code>/v1</code>.'
)
# The message ids each page must serve in the reader's language. These are **ids, not translations**:
# which copy a page has to translate comes from its templates and is stable, while what a locale's copy
# looks like comes from its catalog and changes every time its author re-runs. A guard that names the
# wording instead — as this one did, down to `Ye Olde Branding` — fails on a translation nobody called
# wrong. `_branding_card` records exactly that: "the guard was steering by copy, which is the one thing
# a locale is guaranteed to move".
WRAPPED_ON = {
    # #917: the dashboard's count tiles are now plural ids, and this guard reads the *singular*
    # translation — the seeded world renders every live count at 0, so the page carries the plural
    # form and a singular marker could never appear here. A plain tile label proves the same thing.
    "/": ["Dashboard", "Recent activity", "Avg latency (ms)", "No servers yet.",
          "Metrics below cover the last 24 hours."],
    "/keys": ["Client Keys", "Create a key", "Your keys", "Private — own servers only",
              KEYS_INTRO],
    # #391 wrapped every template, so this page's own copy is locale-served too — the nav alone is no
    # longer the best this page can show.
    "/profile": ["Change password", "Language", "Re-enter the new password to check for typos."],
}
# Copy whose *English* must be absent, not merely present next to its translation: a page showing both
# did not switch. `Sign out` is the strongest case — one nav verb, on every page, and no translation of
# anything else on the page contains it. `Dashboard` deliberately is not listed here: the same page
# holds two other ids that begin with that word, so its absence could not be attributed to the switch.
GONE_ON = {"/": ["Sign out"], "/keys": ["Sign out", "Your keys"], "/profile": ["Sign out"]}


def _singular_translations() -> dict[str, str]:
    """The catalog exactly as a render reads it: `english singular → translated singular`.

    Through `i18n.load_catalog` and not `read_po`, because these are the page tests — what has to
    match is what the renderer will look up, including its rule that a fuzzy guess is not a
    translation. The deeper structural guards read the file themselves, because they compare a plural
    entry's two halves.
    """
    catalog = i18n.load_catalog(i18n.PSEUDO_LOCALE)
    return {**catalog.singular, **{key: forms[0] for key, forms in catalog.plural.items()}}


def _pir(message_id: str) -> str:
    """The committed Pirate text for a message id, so a test can assert a locale without quoting it.

    Every guard in this file that once named a translation — `Board the ship`, `Tongue` — went red the
    moment the catalog's author re-ran, which is the failure mode #391 wrote down: steering by copy.
    Saying "the id the template asks for, in the language the page is rendered in" keeps the assertion
    and drops the flavour.
    """
    translated = _singular_translations().get(message_id)
    assert translated and translated != message_id, (
        f"the committed pirate catalog has no translation for {message_id!r}; either the corpus moved "
        "or this guard is quoting copy that no longer exists"
    )
    return translated


def test_pirate_replaces_the_english_copy_on_every_wrapped_page():
    """The locale reaches the wrapped pages, and the page's own catalog says what that looks like.

    Every marker here is read from `locale/pir/messages.po` rather than written into this file, so the
    assertion is the one that matters — *this page answers in the other language* — and re-authoring
    the catalog cannot break it.
    """
    translated = _singular_translations()
    with TestClient(app) as client:
        _login(client)
        for path, msgids in WRAPPED_ON.items():
            page = client.get(f"{path}?lang=pir")
            assert page.status_code == 200, path
            for msgid in msgids:
                assert msgid in translated, (
                    f"{path} asks for {msgid!r}, which the catalog no longer answers — the template "
                    f"re-worded it and this guard was not told"
                )
                assert translated[msgid] in page.text, (
                    f"{path} showed {msgid!r} in English rather than {translated[msgid]!r}"
                )
            for msgid in GONE_ON.get(path, ()):
                assert translated[msgid] != msgid
                assert msgid not in page.text, f"{path} shows both {msgid!r} and its translation"

# A ticket reference a reader can see. The lookbehind keeps HTML entities out of the count: `&#8220;`
# is a left quote, not `#8220`.
_TRACKER_REF = re.compile(r"(?<!&)#\d{2,}")


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _set_locale(locale: str | None) -> None:
    """Write the bootstrap admin's own preference, the way the Profile page's form does."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None
            row.locale = locale
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _stored_locale() -> str | None:
    async def _go() -> str | None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None
            return row.locale

    return asyncio.run(_go())


def _write_catalog(path: Path, entries: dict[str, str], *, locale: str = "pir") -> None:
    """A throwaway catalog for the fallback tests — never the committed one."""
    catalog = Catalog(locale=locale)
    for msgid, msgstr in entries.items():
        catalog.add(msgid, msgstr, locations=[("probe.html", 1)])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        write_po(handle, catalog)


# --- the source language is untouched ------------------------------------------------------------

def test_english_pages_still_render_the_english_copy():
    with TestClient(app) as client:
        _login(client)
        for path, markers in ENGLISH_MARKERS.items():
            page = client.get(path)
            assert page.status_code == 200, path
            assert '<html lang="en">' in page.text, path
            for marker in markers:
                assert marker in page.text, f"{path} lost {marker!r}"


def test_the_document_says_which_language_it_speaks():
    with TestClient(app) as client:
        _login(client)
        assert '<html lang="en">' in client.get("/").text
        assert '<html lang="pir">' in client.get("/?lang=pir").text
        assert '<html lang="pir">' in client.get("/?lang=PIR-GB").text


def test_a_chinese_tag_reaches_the_locale_and_a_traditional_one_does_not():
    """#540's matcher rule asserted on a rendered document, not on `normalize_locale`.

    The rule is only worth having if the tag a browser sends is the tag that finds the catalog. A Chinese
    reader's `Accept-Language` is usually `zh-CN,zh;q=0.9`, a `?lang=` is what somebody pastes, and
    `<html lang>` is what picks the font and the hyphenation — so the three spellings that have to land on
    `zh-Hans` are the script-subtag ones, the bare `zh`, and `zh-CN`. The three that must *not* are the
    Traditional tags: there is no `zh-Hant` catalog in this build, and handing a 繁體 reader a Simplified
    page would be the product choosing their script for them, so they get English, which is what an
    unknown tag has always done.

    Nothing here asserts Han copy: the catalog this test runs against may be 0 % or 100 %, and a page whose
    assertions quote last week's translations breaks when the author runs again (#391's lesson). What is
    asserted is the two things that cannot change — which language the document declares, and that the
    picker offers the locale by the name `i18n.LOCALE_LABELS` holds rather than by a catalog entry.
    """
    with TestClient(app) as client:
        _login(client)
        for tag in ("zh-Hans", "zh_Hans", "zh-Hans-CN", "ZH-HANS", "zh", "zh-CN", "zh-SG"):
            page = client.get(f"/?lang={tag}")
            assert page.status_code == 200, tag
            assert '<html lang="zh-Hans">' in page.text, tag
        # A `?lang=` that lands also stamps the browser's cookie, so the second group has to start without
        # the first group's choice: `?lang=zh-Hant` is a tag the router cannot use, and what it answers with
        # is whatever the rest of the chain says — which, one request earlier, was `zh-Hans`.
        client.cookies.clear()
        for tag in ("zh-Hant", "zh-TW", "zh-HK", "zh-Hant-TW"):
            page = client.get(f"/?lang={tag}")
            assert page.status_code == 200, tag
            assert '<html lang="en">' in page.text, tag
        # The picker names the locale from the constant, which is why it is legible in a page that is
        # otherwise English: a language's own name is never a translation of another language's.
        label = i18n.LOCALE_LABELS[i18n.ZH_HANS_LOCALE]
        assert label in client.get("/profile").text
        assert label in client.get("/settings").text


# --- resolution order, and never a refusal -------------------------------------------------------

def test_lang_query_wins_over_the_account_and_the_default():
    _set_locale("en")
    asyncio.run(set_runtime_setting("ui_locale", "pir"))
    try:
        with TestClient(app) as client:
            _login(client)
            page = client.get("/keys?lang=pir")
            assert "Yer keys" in page.text
            page = client.get("/keys?lang=en")
            assert "Your keys" in page.text and "Yer keys" not in page.text
    finally:
        asyncio.run(reset_runtime_settings())
        _set_locale(None)


def test_the_accounts_choice_beats_the_deployment_default():
    _set_locale("pir")
    asyncio.run(set_runtime_setting("ui_locale", "en"))
    try:
        with TestClient(app) as client:
            _login(client)
            assert "Yer keys" in client.get("/keys").text
    finally:
        asyncio.run(reset_runtime_settings())
        _set_locale(None)


def test_the_deployment_default_reaches_an_account_that_has_never_chosen():
    """Blank means "follow the operator", which is why the column is nullable and never backfilled."""
    _set_locale(None)
    asyncio.run(set_runtime_setting("ui_locale", "pir"))
    try:
        with TestClient(app) as client:
            _login(client)
            assert "Yer keys" in client.get("/keys").text
    finally:
        asyncio.run(reset_runtime_settings())


def test_anonymous_visitors_get_the_deployment_default():
    """The Profile preference needs an account to live on, so `ui_locale` is what a stranger sees."""
    asyncio.run(set_runtime_setting("ui_locale", "pir"))
    try:
        with TestClient(app) as client:
            sign_in = _pir("Sign in")
            assert sign_in in client.get("/login").text
            assert sign_in not in client.get("/login?lang=en").text
    finally:
        asyncio.run(reset_runtime_settings())


def test_an_unknown_language_falls_back_rather_than_failing():
    with TestClient(app) as client:
        _login(client)
        for probe in ["?lang=fr", "?lang=", "?lang=pirx", "?lang=de-DE", "?lang=%20", "?lang=en-GB"]:
            page = client.get(f"/keys{probe}")
            assert page.status_code == 200, probe
            assert '<html lang="en">' in page.text, probe
            assert "Your keys" in page.text, probe


def test_the_locale_is_per_request_not_per_process():
    """The context var is per-request state; a leaked locale would translate the next visitor.

    Two clients rather than one: `?lang=` now also becomes the browser's session choice (#353's
    follow-up), so a single jar would carry the pirate cookie into the second request and the test
    would be measuring its own cookie instead of the context var.
    """
    with TestClient(app) as pirate, TestClient(app) as plain:
        _login(pirate)
        _login(plain)
        assert "Yer keys" in pirate.get("/keys?lang=pir").text
        assert "Your keys" in plain.get("/keys").text
        assert i18n.current_locale.get() == i18n.SOURCE_LOCALE


# --- the browser-session choice and autodetect (#353's follow-up, comment 10979) ----------------

def _post_locale(client: TestClient, locale: str, *, return_to: str = "",
                 headers: dict[str, str] | None = None):
    """Post the top bar's language form the way a browser does — page first, for the CSRF cookie."""
    if "lr_csrf" not in client.cookies:
        client.get("/login")
    return client.post("/locale",
                       data={"locale": locale, "return_to": return_to,
                             "csrf_token": client.cookies.get("lr_csrf")},
                       follow_redirects=False, headers=headers or {})


def _chrome_select(html: str) -> str:
    """The language control's own `<select>`, so an assertion cannot be satisfied by another select
    on the page — the keys form has a priority one, and the Profile page has the account's."""
    match = re.search(r'<select id="lr-locale".*?</select>', html, re.S)
    assert match, "the language control's select is not on the page"
    return match.group(0)


def _selected_option(html: str) -> str:
    """The single option the control marks as selected.

    Exactly one is itself the assertion: a `<select>` with two `selected` options renders whichever
    the browser picks last, so a page that marks both `Automatic` and `English` shows English and
    tells the viewer they chose it.
    """
    block = _chrome_select(html)
    chosen = re.findall(r"<option[^>]*selected[^>]*>(.*?)</option>", block, re.S)
    assert len(chosen) == 1, f"{len(chosen)} selected options in {block!r}"
    return chosen[0].strip()


class _StubRequest:
    """Just the three read-only views `i18n` reads off a request, for the chain's unit tests."""

    def __init__(self, *, query: dict[str, str] | None = None,
                 cookies: dict[str, str] | None = None,
                 headers: dict[str, str] | None = None):
        self.query_params = query or {}
        self.cookies = cookies or {}
        self.headers = headers or {}


def test_detection_names_only_a_language_this_build_ships():
    """The question is not what the browser wants but what the browser wants *that we have*.

    A browser asking only for German on a build with no German catalog must contribute nothing: the
    alternative is a page that is secretly English with a `lang` attribute claiming otherwise.
    """
    assert i18n.detect_locale("pir-GB,pir;q=0.8") == "pir"
    assert i18n.detect_locale("de-DE,de;q=0.9") is None          # no German catalog here
    assert i18n.detect_locale("de-DE,pir;q=0.5") == "pir"        # the only shippable one wins
    assert i18n.detect_locale("pir;q=0.4,en-US;q=0.9") == "en"   # the higher weight wins
    assert i18n.detect_locale("en-US,pir;q=0.9") == "en"          # a bare tag is weight 1.0
    assert i18n.detect_locale("de-DE,en;q=0.3,pir;q=0.9") == "pir"
    assert i18n.detect_locale("*") is None                       # a wildcard is no preference
    assert i18n.detect_locale("pir;q=0") is None
    assert i18n.detect_locale("pir;q=nonsense") is None          # a broken weight says nothing
    assert i18n.detect_locale("") is None
    assert i18n.detect_locale(None) is None


def test_the_chain_says_which_rung_decided():
    """`locale_source` is the chain's second half: the language *and* who chose it.

    The chrome control needs the second half to mark "Automatic" as what is in force. A template that
    worked it out by reading the cookie and `user.locale` itself would be a second copy of the order
    that can drift, so this is the one place the order is stated.
    """
    assert i18n.locale_source() == ("en", "fallback")
    assert i18n.locale_source(default="pir") == ("pir", "default")
    assert i18n.locale_source(None, SimpleNamespace(locale="pir")) == ("pir", "account")
    assert i18n.locale_source(_StubRequest(query={"lang": "pir"})) == ("pir", "query")
    assert i18n.locale_source(_StubRequest(cookies={i18n.LOCALE_COOKIE: "pir"})) == ("pir", "cookie")
    assert i18n.locale_source(_StubRequest(headers={"accept-language": "pir"})) == ("pir", "browser")
    # A rung that names no catalog moves on instead of answering with a tag nobody ships, and it
    # hands the answer to the rung that does — so the source reported is the one that actually spoke.
    assert i18n.locale_source(_StubRequest(
        query={"lang": "de"}, cookies={i18n.LOCALE_COOKIE: "pir"})) == ("pir", "cookie")
    assert i18n.locale_source(_StubRequest(
        cookies={i18n.LOCALE_COOKIE: "de"}, headers={"accept-language": "pir"})) == ("pir", "browser")
    # Only the three rungs that are a person's own decision count as one; a browser header and an
    # operator's default are facts about the machine, not choices to credit the viewer with.
    assert i18n.EXPLICIT_LOCALE_SOURCES == ("query", "account", "cookie")
    # The rung names are a closed vocabulary, and the order the walk visits them in is the order the
    # module documents. A rung added to `_locale_candidates` without joining `LOCALE_SOURCES` — or
    # inserted in a different place than the documented chain — fails here rather than leaving the
    # control guessing what an unlisted source means. `fallback` is not a candidate: it is what the
    # walk returns when every rung said nothing.
    candidates = i18n._locale_candidates(_StubRequest(), SimpleNamespace(locale=None), "en")
    assert [name for name, _ in candidates] == [
        rung for rung in i18n.LOCALE_SOURCES if rung != "fallback"]
    assert set(i18n.LOCALE_SOURCES) - set(i18n.EXPLICIT_LOCALE_SOURCES) == {
        "browser", "default", "fallback"}


def test_the_browser_header_decides_for_a_visitor_who_never_chose():
    """Autodetect is what the follow-up asked for; `pir` stands in for the visitor's real language."""
    with TestClient(app) as client:
        page = client.get("/login", headers={"Accept-Language": "de-DE,pir;q=0.8"})
        assert '<html lang="pir">' in page.text
        assert _pir("Sign in") in page.text


def test_a_browser_header_naming_nothing_we_ship_changes_nothing():
    with TestClient(app) as client:
        page = client.get("/login", headers={"Accept-Language": "de-DE,de;q=0.9"})
        assert '<html lang="en">' in page.text
        assert "Sign in" in page.text


def test_a_choice_beats_the_browser_header_that_follows_it():
    """The cookie is a pick; the header arrives on every later request and must not undo it."""
    with TestClient(app) as client:
        assert _post_locale(client, "pir").status_code == 303
        assert client.cookies.get("lr_locale") == "pir"
        page = client.get("/keys", headers={"Accept-Language": "en-US,en;q=0.9"})
        assert '<html lang="pir">' in page.text


def test_the_query_string_also_becomes_this_browsers_choice():
    """A language named on a link a viewer clicked is a choice; one page load is not a choice."""
    with TestClient(app) as client:
        _login(client)
        assert "Yer keys" in client.get("/keys?lang=pir").text
        assert client.cookies.get("lr_locale") == "pir"
        assert "Yer keys" in client.get("/keys").text


def test_a_page_that_inherited_its_language_stamps_no_choice():
    """`ui_locale` must not become a per-browser permanent choice on the way past.

    Stamping the resolved value would make the deployment default un-clearable: the Profile page's
    "no choice of mine" would leave a cookie holding the default it just released. Only a URL that
    *named* a language writes one.
    """
    asyncio.run(set_runtime_setting("ui_locale", "pir"))
    try:
        with TestClient(app) as client:
            _login(client)
            assert "Yer keys" in client.get("/keys").text
            assert client.cookies.get("lr_locale") is None
            client.get("/keys?lang=fr")      # named nothing we ship: still no cookie
            assert client.cookies.get("lr_locale") is None
    finally:
        asyncio.run(reset_runtime_settings())


def test_the_accounts_choice_outranks_a_cookie_left_by_an_anonymous_visit():
    """The recorded ordering: a stale anonymous cookie must not silence a later account preference."""
    _set_locale("en")
    try:
        with TestClient(app) as client:
            assert _post_locale(client, "pir").status_code == 303   # anonymous: cookie only
            assert _stored_locale() == "en"                          # the account never moved
            _login(client)
            page = client.get("/keys")
            assert '<html lang="en">' in page.text
            assert "Your keys" in page.text
    finally:
        _set_locale(None)


def test_the_chrome_switch_moves_the_account_as_well_as_the_cookie():
    """One control, both halves: cookie-only would read as a broken switch to a signed-in viewer."""
    _set_locale(None)
    try:
        with TestClient(app) as client:
            _login(client)
            r = _post_locale(client, "pir", return_to="/keys")
            assert r.status_code == 303
            assert r.headers["location"] == "/keys"
            assert client.cookies.get("lr_locale") == "pir"
            assert _stored_locale() == "pir"
            assert "Yer keys" in client.get("/keys").text
    finally:
        _set_locale(None)


def test_the_chrome_switch_works_with_no_account_at_all():
    """The visitor this control exists for has not signed in — there is nothing to write to."""
    with TestClient(app) as client:
        assert _post_locale(client, "pir", return_to="/login").headers["location"] == "/login"
        assert client.cookies.get("lr_locale") == "pir"
        assert _pir("Sign in") in client.get("/login").text
        assert _stored_locale() is None


def test_the_chrome_switch_clears_both_halves_and_frees_the_browser_header():
    _set_locale("pir")
    with TestClient(app) as client:
        _login(client)
        assert _post_locale(client, "pir").status_code == 303
        assert _post_locale(client, "").status_code == 303
        assert _stored_locale() is None
        assert client.cookies.get("lr_locale") in (None, "")
        # Nothing chosen now: what the browser advertises is what decides, and with that gone the
        # deployment default.
        assert '<html lang="pir">' in client.get("/keys",
                                                 headers={"Accept-Language": "pir"}).text
        assert '<html lang="en">' in client.get("/keys").text


def test_the_profile_form_keeps_this_browser_in_step_with_the_account():
    """Saving on the Profile page must not leave the browser on the old language for the next stranger."""
    _set_locale(None)
    try:
        with TestClient(app) as client:
            _login(client)
            r = client.post("/profile/locale",
                            data={"locale": "pir", "csrf_token": client.cookies.get("lr_csrf")},
                            follow_redirects=False)
            assert r.status_code == 303
            assert _stored_locale() == "pir"
            assert client.cookies.get("lr_locale") == "pir"
            r = client.post("/profile/locale",
                            data={"locale": "", "csrf_token": client.cookies.get("lr_csrf")},
                            follow_redirects=False)
            assert r.status_code == 303
            assert _stored_locale() is None
            assert client.cookies.get("lr_locale") in (None, "")
    finally:
        _set_locale(None)


def test_the_chrome_switch_refuses_a_forged_post_and_a_language_it_has_no_catalog_for():
    """CSRF because the route writes a preference; refusal because a bad tag renders English anyway."""
    _set_locale(None)
    try:
        with TestClient(app) as client:
            _login(client)
            r = client.post("/locale", data={"locale": "pir", "csrf_token": "forged"},
                            follow_redirects=False)
            assert r.status_code == 403
            assert _stored_locale() is None
            assert client.cookies.get("lr_locale") is None

            r = _post_locale(client, "de", return_to="/keys")
            assert r.status_code == 303
            assert r.headers["location"] == "/keys"
            assert _stored_locale() is None
            assert client.cookies.get("lr_locale") is None
            assert "ui_locale must be one of" in client.get("/keys").text
    finally:
        _set_locale(None)


def test_the_chrome_switch_stays_on_the_page_and_never_leaves_the_origin():
    with TestClient(app) as client:
        _login(client)
        r = _post_locale(client, "pir", return_to="//evil.example/x",
                         headers={"referer": "http://testserver/keys"})
        assert r.headers["location"] == "/keys", "a protocol-relative target is not a path"
        r = _post_locale(client, "pir", return_to="https://evil.example/x")
        assert r.headers["location"] == "/"


def test_the_language_control_is_chrome_not_a_signed_in_page():
    """Before the sign-in form: a visitor who cannot read the default cannot reach the Profile page."""
    with TestClient(app) as client:
        for path in ["/", "/login", "/signup"]:
            page = client.get(path)
            assert page.status_code == 200, path
            assert 'action="/locale"' in page.text, path
            assert 'name="locale"' in page.text, path
            assert "Automatic" in page.text, path


def test_the_language_control_marks_what_is_actually_in_force():
    """`Automatic` while nobody has picked one; the picked language once somebody has."""
    _set_locale(None)
    try:
        with TestClient(app) as client:
            _login(client)
            assert _selected_option(client.get("/keys").text) == "Automatic"
            client.get("/keys?lang=pir")
            assert _selected_option(client.get("/keys").text) == "Pirate English"
            assert _pir("Language") in client.get("/keys").text   # the chrome label, in Pirate
            _set_locale("en")
            assert _selected_option(client.get("/keys").text) == "English"
    finally:
        _set_locale(None)


# --- the catalog is the fallback, never a blank --------------------------------------------------

def test_a_missing_entry_renders_english_instead_of_nothing(tmp_path, monkeypatch):
    """An entry nobody has written yet, and an entry declared but empty, both answer in English.

    The coverage report is what says how far short the language is; the page never shows a blank
    label, which is the difference between a partly translated locale and a broken one.
    """
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    i18n.reset_catalog_cache()
    try:
        catalog = Catalog(locale="de")
        catalog.add("Dashboard", "Dashboard")
        catalog.add("Recent activity")  # extracted, merged, still empty
        path = tmp_path / "de" / i18n.CATALOG_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            write_po(handle, catalog)
        token = i18n.current_locale.set("de")
        try:
            assert i18n.gettext("Dashboard") == "Dashboard"        # the German, same words here
            assert i18n.gettext("Recent activity") == "Recent activity"  # the id, not a blank
            assert i18n.gettext("A string no catalog has heard of") == "A string no catalog has heard of"
        finally:
            i18n.current_locale.reset(token)
        report = i18n.coverage("de")
        assert (report.total, report.translated) == (2, 1)
        assert report.untranslated == ("Recent activity",)
        assert report.percent == 50.0
    finally:
        i18n.reset_catalog_cache()


def test_a_locale_with_no_catalog_is_empty_not_an_error(tmp_path, monkeypatch):
    """Adding a language is one entry in `SUPPORTED_LOCALES` and a directory, and it starts at 0 %.

    `percent` reports 100 for an empty catalog because there is nothing to be missing; the total is
    the number that says the language has not begun.
    """
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    i18n.reset_catalog_cache()
    try:
        assert i18n.load_catalog("de").singular == {}
        report = i18n.coverage("de")
        assert report.total == 0 and report.translated == 0
        assert report.percent == 100.0
    finally:
        i18n.reset_catalog_cache()


def test_a_fuzzy_entry_is_not_rendered(tmp_path, monkeypatch):
    """`fuzzy` means a person has to confirm the guess; rendering it is worse than English."""
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    i18n.reset_catalog_cache()
    try:
        catalog = Catalog(locale="de")
        catalog.add("Dashboard", "Dashboard", flags=["fuzzy"])
        catalog.add("Servers", "Server")
        path = tmp_path / "de" / i18n.CATALOG_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            write_po(handle, catalog)
        token = i18n.current_locale.set("de")
        try:
            assert i18n.gettext("Dashboard") == "Dashboard"  # the id, not the unconfirmed guess
            assert i18n.coverage("de").untranslated == ("Dashboard",)
        finally:
            i18n.current_locale.reset(token)
    finally:
        i18n.reset_catalog_cache()


def test_the_source_locale_is_the_identity_however_its_catalog_reads(tmp_path, monkeypatch):
    """English is the source of truth, so `locale/en` cannot change what an English page says.

    AGENTS.md makes other languages secondary and translated off the English original; this is that
    rule made mechanical. A hand-edit of `locale/en/messages.po` is a record of the corpus, never a
    render input, so nobody can quietly re-word the product by editing a generated file.
    """
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    i18n.reset_catalog_cache()
    try:
        _write_catalog(tmp_path / "en" / i18n.CATALOG_FILENAME, {"Dashboard": "NOT ENGLISH"},
                       locale="en")
        token = i18n.current_locale.set("en")
        try:
            assert i18n.gettext("Dashboard") == "Dashboard"
        finally:
            i18n.current_locale.reset(token)
    finally:
        i18n.reset_catalog_cache()


def test_ngettext_picks_the_form_the_count_asked_for(tmp_path, monkeypatch):
    """Two forms is the rule this build supports; `sync` refuses any catalog that declares more."""
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    i18n.reset_catalog_cache()
    try:
        catalog = Catalog(locale="pir")
        catalog.add(("1 server", "%(n)s servers"), ("1 ship", "%(n)s ships"))
        path = tmp_path / "pir" / i18n.CATALOG_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            write_po(handle, catalog)
        token = i18n.current_locale.set("pir")
        try:
            assert i18n.ngettext("1 server", "%(n)s servers", 1) == "1 ship"
            assert i18n.ngettext("1 server", "%(n)s servers", 3) == "%(n)s ships"
        finally:
            i18n.current_locale.reset(token)
        # English: no catalog lookup at all, because the ids *are* the English forms.
        token = i18n.current_locale.set("en")
        try:
            assert i18n.ngettext("1 server", "%(n)s servers", 3) == "%(n)s servers"
        finally:
            i18n.current_locale.reset(token)
    finally:
        i18n.reset_catalog_cache()


def test_a_plural_entry_nobody_translated_is_counted_blank_not_complete(tmp_path, monkeypatch):
    """A plural form is only translated if the form the render will *pick* has text in it.

    Babel hands a plural entry nobody has written yet the string `("", "")`, and a tuple of two empty
    strings is **truthy** — so `bool(message.string)` called it settled in five places at once: the
    author skipped it as someone's finished work, coverage counted it, and the page got a hole in
    the middle of a sentence (a count with nothing after it) from a catalog printing 100 %. This is the
    shape the corpus's first `{% pluralize %}` site (#391, `requests.html`) exposed, and the guard is
    written against a hand-authored `.po` because that is the same file a real translator would leave
    behind.
    """
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    path = tmp_path / "pir" / i18n.CATALOG_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'msgid ""\nmsgstr ""\n'
        '"MIME-Version: 1.0\\n"\n'
        '"Content-Type: text/plain; charset=utf-8\\n"\n'
        '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n'
        '\nmsgid "last %(n)s hour"\n'
        'msgid_plural "last %(n)s hours"\n'
        'msgstr[0] ""\n'
        'msgstr[1] ""\n'
        '\nmsgid "Server"\nmsgstr "Ship, arrr"\n',
        encoding="utf-8",
    )
    # The entry extraction just added is *not* translated, even though Babel's own object says
    # otherwise — which is the whole bug, pinned at the level the report is generated from.
    report = i18n.coverage("pir")
    assert report.total == 2
    assert report.translated == 1
    assert report.untranslated == ("last %(n)s hour",)
    with path.open("rb") as handle:
        blank = read_po(handle, locale="pir").get(("last %(n)s hour", "last %(n)s hours"))
    assert not i18n.is_translated(blank), "Babel's own object calls the blank pair translated; that is the bug"
    # And the render falls back to English rather than serving the blank form: an incomplete locale
    # is an English page plus a report, never a page with a hole punched in it.
    i18n.reset_catalog_cache()
    token = i18n.current_locale.set("pir")
    try:
        assert i18n.ngettext("last %(n)s hour", "last %(n)s hours", 1) == "last %(n)s hour"
        assert i18n.ngettext("last %(n)s hour", "last %(n)s hours", 24) == "last %(n)s hours"
        # The sibling that *was* translated still translates.
        assert i18n.gettext("Server") == "Ship, arrr"
    finally:
        i18n.current_locale.reset(token)
        i18n.reset_catalog_cache()


def test_the_pipeline_refuses_a_locale_whose_plural_rule_it_cannot_honour(tmp_path):
    """Three forms is Russian's or Arabic's rule, and `ngettext` here has only two to choose from.

    Written as a real `.po` header because that is how a human-authored locale arrives: the refusal
    belongs where the catalog is merged, not as wrong copy on a page three releases later.
    """
    path = tmp_path / "ru" / i18n.CATALOG_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'msgid ""\nmsgstr ""\n'
        '"MIME-Version: 1.0\\n"\n'
        '"Content-Type: text/plain; charset=utf-8\\n"\n'
        '"Plural-Forms: nplurals=3; plural=(n%10==1 && n%100!=11 ? 0 : 1);\\n"\n'
        '\nmsgid "One server"\nmsgstr "Odin server"\n',
        encoding="utf-8",
    )
    with path.open("rb") as handle:
        catalog = read_po(handle, locale="ru")
    assert catalog.num_plurals == 3
    with pytest.raises(SystemExit) as raised:
        check_plural_forms(catalog, path)
    detail = str(raised.value)
    assert "nplurals=3" in detail and "n != 1" in detail, detail

    # English's rule is the one the render implements, so a two-form catalog is accepted.
    english = tmp_path / "en" / i18n.CATALOG_FILENAME
    english.parent.mkdir(parents=True, exist_ok=True)
    _write_catalog(english, {"One server": "One server"}, locale="en")
    with english.open("rb") as handle:
        assert check_plural_forms(read_po(handle, locale="en"), english) is None


def test_a_language_with_one_plural_form_is_accepted_and_served_for_every_count(
    monkeypatch, tmp_path
) -> None:
    """#539, from #533's decision 1: Chinese has one plural form, and the render must stop demanding two.

    Eleven message ids in the corpus are plural sites, so this is the difference between a `zh-Hans` page
    that reads correctly and one that cannot be built at all. The assertion is on **counts**, not on words:
    a one-form locale answers 0, 1, 2 and 200 with the same string, and there is no second form for
    `ngettext` to reach past. The catalog is written through Babel rather than typed out, because Babel's
    own CLDR entry for `zh_Hans` is what declares the rule — a header someone pasted in by hand would be
    testing the test, not the pipeline.
    """
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    locale = "zh-Hans"
    catalog = Catalog(locale=i18n.babel_tag(locale))
    assert catalog.num_plurals == 1, "Babel's CLDR entry for zh_Hans is no longer one form"
    catalog.add(("last %(n)s hour", "last %(n)s hours"), ("最近 %(n)s 小时",))
    catalog.add("Server", "服务器")
    path = i18n.catalog_path(locale)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        write_po(handle, catalog)

    with path.open("rb") as handle:
        assert check_plural_forms(read_po(handle, locale=i18n.babel_tag(locale)), path) is None

    i18n.reset_catalog_cache()
    strings = i18n.load_catalog(locale)
    assert len(strings.plural["last %(n)s hour"]) == 1, strings.plural
    assert strings.untranslated == (), "a one-form catalog is complete on its own one form"
    assert i18n.coverage(locale).percent == 100.0

    token = i18n.current_locale.set(locale)
    try:
        for count in (0, 1, 2, 200):
            assert i18n.ngettext("last %(n)s hour", "last %(n)s hours", count) == "最近 %(n)s 小时"
        assert i18n.gettext("Server") == strings.singular["Server"]
    finally:
        i18n.current_locale.reset(token)
        i18n.reset_catalog_cache()


def test_a_tag_with_a_script_subtag_reaches_babel_in_the_spelling_babel_parses() -> None:
    """#540: the tag a browser sends is not the tag Babel accepts, and only one of them is ours.

    `zh-Hans` is BCP 47 — what `Accept-Language` carries, what `?lang=` holds, what `<html lang>` has to
    state — and `Locale.parse` rejects it, because a script subtag after a hyphen is a malformed
    identifier rather than an unknown one. `Catalog._set_locale` catches `UnknownLocaleError` but not
    `ValueError`, which is why `pir` has always worked and a Chinese tag would not. `babel_tag` is the one
    place that crossing happens, so the assertion is about the crossing and the exception it prevents: no
    translated word appears here.
    """
    assert i18n.babel_tag("zh-Hans") == "zh_Hans"
    assert i18n.babel_tag("zh-hans") == "zh_Hans", "normalize_locale lowercases before this is called"
    assert i18n.babel_tag("zh-Hans-CN") == "zh_Hans_CN"
    assert i18n.babel_tag("zh_Hans") == "zh_Hans"
    assert i18n.babel_tag("pir") == "pir"
    assert i18n.babel_tag("en") == "en"

    with pytest.raises(ValueError):
        Locale.parse("zh-Hans")
    assert Locale.parse(i18n.babel_tag("zh-Hans")).script == "Hans"

    # The catalog directory keeps the tag a reader sees; only Babel's argument is re-spelled.
    assert i18n.catalog_path("zh-Hans").parts[-2] == "zh-Hans"


# --- the committed catalogs ----------------------------------------------------------------------

# The catalogs this build requires to be finished. `en` is complete by construction — `gettext` for the
# source language is the identity, so every id is answered by the id. `pir` is complete because the suite
# itself renders in it: a half-translated pseudo-locale would make every pirate-render assertion below pass
# *vacuously*, since a blank entry falls back to the English it was meant to replace. A real language is
# neither of those, and demanding 100 % of one demands that it not ship at all — which is how a translation
# stays unavailable. `zh-Hans` (#558) is that third kind.
COMPLETE_LOCALES = (i18n.SOURCE_LOCALE, i18n.PSEUDO_LOCALE)


def test_a_shipped_catalog_is_finished_or_says_where_it_stands():
    """The two shipped complete catalogs are, and a language under construction is measured instead of refused.

    What a partly translated locale is *not* allowed to do is look finished. Three things hold it honest, and
    each is asserted here or in the test beside it: the catalog holds every id the corpus has, so its gap is
    untranslated entries rather than missing ones (`test_the_catalogs_and_the_corpus_agree_in_both_directions`);
    no entry answers with the English it was asked to translate (`silently_english`, below); and the report
    names its own gap, so `scripts/locale.sync` and `i18n.coverage` can tell a maintainer how far the language
    got rather than that it is not done. `report.total > 0` for every shipped locale is the one completeness
    rule that never loosens: a locale in `SUPPORTED_LOCALES` without a catalog is a language that renders
    nothing.
    """
    for locale in i18n.SUPPORTED_LOCALES:
        report = i18n.coverage(locale)
        assert report.total > 0, f"{locale} ships no catalog at all"
        if locale in COMPLETE_LOCALES:
            assert report.percent == 100.0, f"{locale} is {report.percent:.1f} %: {report.untranslated[:3]}"
            assert report.untranslated == ()
        elif report.percent < 100.0:
            # A gap that cannot be named is a gap nobody can close.
            assert report.untranslated, f"{locale} reports {report.percent:.1f} % and names nothing untranslated"
            missing = report.total - (report.translated + len(report.untranslated))
            assert missing == 0, f"{locale}: {missing} entries are neither counted nor reported untranslated"


def test_the_catalogs_and_the_corpus_agree_in_both_directions():
    """Nothing hand-added a catalog that extraction would not find, and nothing extracted is missing.

    The two directions are different lies: an id in a catalog that no template asks for is a
    translation of nothing, and an id a template asks for that no catalog holds is a string no locale
    author was ever told about.
    """
    extracted = {
        msgid[0] if isinstance(msgid, tuple) else msgid
        for msgid in (m.id for m in extract_mod.extract()) if msgid
    }
    assert extracted, "extraction found nothing — the corpus mapping is broken"
    for locale in i18n.SUPPORTED_LOCALES:
        with i18n.catalog_path(locale).open("rb") as handle:
            catalog = read_po(handle, locale=i18n.babel_tag(locale))
        held = {
            msgid[0] if isinstance(msgid, tuple) else msgid
            for msgid in (m.id for m in catalog) if msgid
        }
        assert held == extracted, (
            f"{locale}: {(sorted(held - extracted)[:3], sorted(extracted - held)[:3])} "
            f"catalog vs corpus. Run `uv run python -m scripts.locale.sync`."
        )


def test_no_reader_facing_string_quotes_the_issue_tracker():
    r"""A message id is what a reader sees, and `#216` is not an explanation to them.

    #488 swept the references out of the corpus — tooltips, page blurbs, legends, confirmation
    questions. This is the half of that work which keeps it swept: a new tooltip ending in a ticket
    number fails here instead of shipping, because nothing else in the pipeline notices. One number
    reads as a version, a bug count, or a broken character, and it always spends the room a tooltip
    could have used for the answer.

    Ticket references in **Jinja comments** are unaffected and stay: they are maintainer notes, and
    extraction never sees them, which is what makes this test able to speak absolutely.

    The lookbehind is load-bearing. `&#8220;` is an HTML entity and a bare `#\d+` matches inside it, so
    without the guard this would report a "reference" in every tooltip that quotes a word — including
    the templates #488 itself rewrote.
    """
    offenders = []
    for message in extract_mod.extract():
        msgid = message.id
        if not msgid:
            continue
        text = msgid[0] if isinstance(msgid, tuple) else msgid
        if _TRACKER_REF.search(text):
            where = sorted(message.locations)[0][0] if message.locations else "?"
            offenders.append(f"{where.split('/')[-1]}  {text[:110]}")
    assert offenders == [], (
        "reader-facing copy quotes the issue tracker (#488): \n  " + "\n  ".join(offenders)
    )


def _committed_catalog(locale: str) -> list[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    """The committed catalog for ``locale``, as `(message id, english forms, translated forms)` triples.

    Read with `read_po` rather than through `i18n.load_catalog` because the guards below compare a
    plural entry's two halves, and `load_catalog` keys its plural map by the *English singular* — the
    right shape for a render, which never asks which English sentence a translation answers, and the
    wrong one for a checker that has to know. The id is carried alongside because the judge exempts the
    measurement headers **by id** (#498): a guard that cannot name the entry it is checking cannot tell
    a permitted `TTFT (ms), blimey` from a refused `Error rate, matey`.
    """
    with i18n.catalog_path(locale).open("rb") as handle:
        catalog = read_po(handle, locale=i18n.babel_tag(locale))
    triples: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
    for message in catalog:
        if not message.id:
            continue
        sources = message.id if isinstance(message.id, tuple) else (message.id,)
        strings = message.string if isinstance(message.string, tuple) else (message.string,)
        triples.append((str(sources[0]),
                        tuple(str(one) for one in sources),
                        tuple(str(one) for one in strings)))
    return triples


def _committed_pirate() -> list[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    return _committed_catalog(i18n.PSEUDO_LOCALE)


@pytest.mark.slow
def test_every_authored_catalog_passes_every_check_the_author_applies():
    """Every shipped catalog, asked the same questions as an answer still in flight.

    `scripts/locale/author.py` refuses an entry for each of these reasons; this asks them of the catalog
    it wrote, so a change to the author's rules and a hand-edit into the file fail the same way. This file
    used to carry four guards over these rules plus one for copy that renders English, each holding its
    own copy of a rule. The copy for keep-terms looked only one way, which is how `Tokens` reading as
    `Tok/s, arrr`, and four tooltips that counted tokens while claiming `Tok/s`, sat in a catalog
    reporting 100 %. One implementation cannot have half of itself.

    What the list is worth, rule by rule:

    * **A placeholder, tag or entity that moved is a broken page, not a joke** — and order counts,
      because `<code>fastest</code>` printed under the column that means cheapest is a page that lies.
    * **`24 h` is not "a day"**, in either direction.
    * **A term on the brief's keep list is not prose**, so it may not move in either direction: `Tok/s`
      is what a column says the column holds.
    * **A label stays a label** — #388's surviving half. The table a header heads breaks when the header
      grows into a sentence.
    * **Nothing may render English.** The failure is easy to make and hard to see — a model answering the
      English because a line had nothing to flavour, a copy-through when a catalog is merged, a person
      settling an entry by pasting the id — and each leaves a catalog reporting 100 % over an
      untranslated page, which is the exact thing a second locale exists to make impossible. #388
      removed the one exemption this used to allow: 51 of the 91 exempt entries, every tile on the
      maintainer's dashboard, were untranslated *by permission*. Nothing is exempt now, and after #498
      freed the model to rename what a header names and choose its own flavour, this is the rule that
      did not loosen.
    * **A flourish is not a translation** (#498). The shape this catalog was actually authored in: 147
      entries came back as the English with a flavour word bolted on — `Error rate, matey`, `Model, arrr` —
      which is not the English byte-for-byte and so passes the rule above while translating nothing. What
      the line *is* decides: an ordinary label has to be re-worded, while an id naming a measurement and its
      unit keeps the English, because a header is what the column says it holds. Those ids are the brief's
      `unit_headers`, and `test_the_pirate_unit_headers_are_measurements_and_nothing_else` is what keeps
      that permission from quietly becoming a licence.
    * **A plural entry's two forms must really differ.** Two flourishes is not a plural, so the words
      the English adds only in its plural form may not appear in the translation of the singular.

    Two shapes a real second locale has and Pirate does not, both read from the file rather than from a
    locale name. An entry the locale has **not answered yet** is a blank `msgstr`: #558 measures a real
    language's completeness instead of refusing it, so a blank is reported by `i18n.coverage` and is not a
    failure here — what may not be blank-handed is an *answer that fails the judge*. And **one plural
    form**: `nplurals=1; plural=0;` (#539), because Chinese says 最近 1 小时 and 最近 9 小时 with the same
    words, so the catalog holds one form where the English has two. A plural mismatch needs two translation
    forms to compare, so it is asked only where the file declares them; every form is still judged against
    the English form it answers.
    """
    authored = [code for code in i18n.SUPPORTED_LOCALES if briefs.brief_for(code) is not None]
    assert authored, "no shipped locale has a brief, so no catalog is authored against a contract"
    failures: list[str] = []
    for code in authored:
        brief = briefs.brief_for(code)
        assert brief.keep_terms or brief.terminology_locale, (
            f"{code}: nothing on the keep list and no rulings in docs/terminology.md — a locale with "
            "nothing to hold is a locale with no contract")
        for key, sources, strings in _committed_catalog(code):
            if len(sources) > 1 and len(strings) == len(sources):
                mismatch = author.plural_mismatch(sources, strings)
                if mismatch:
                    failures.append(f"{code}: {sources[0][:60]!r}: {mismatch}")
            for index, string in enumerate(strings):
                if not string.strip():
                    continue  # unanswered, which is measured — see the coverage guard on #558
                source = sources[index] if index < len(sources) else sources[-1]
                for reason in author.check_pair(source, string, brief, msgid=key).reasons:
                    failures.append(f"{code}: {source[:60]!r}: {reason}")
    assert failures == [], f"{len(failures)} entries fail the checks the author applies: {failures[:8]}"


# A measurement's name, as opposed to a thing's name: the permission to answer an entry with the English
# plus a flourish is granted per *kind of id*, and this is the definition of the kind. A word list lives
# here rather than in the brief on purpose — the brief is the thing being audited.
_MEASURE_UNITS = ("ms", "tok/s", "Tok/s", "TTFT", "EWMA", "p50", "p95", "p99")


def test_the_pirate_unit_headers_are_measurements_and_nothing_else():
    """#498's exemption list, audited from outside the brief so it cannot grow by editing alone.

    The ruling grants one narrow permission: an id that is a measurement and its unit may be answered as
    the English plus a flavour tail, because a column header is what the column says it holds and `Avg prefill
    / TTFT (ms)` renamed is a table claiming a figure it does not carry. Everything else has to be genuinely
    re-worded. A permission written into a brief is only as good as a check that reads it, and the check has
    to be harsher than the list — so this asserts, in order:

    * **every id on the list is really a catalog id.** A stale entry is a permission nobody is using, and a
      list of permissions nobody is using is the thing the next author run quietly translates into English.
    * **every id on the list names a quantity with its unit.** Short, no markup, no interpolation, not a
      sentence, and carrying a unit word from the list above. That is what stops `Error rate` from joining:
      it names a thing, and a thing can be renamed.
    * **the permission is exercised.** At least one catalog entry actually answers with the English plus a
      tail, all of them listed here — because a permission that covers nothing is a bug in the list, and the
      list is what a reviewer has to be able to read.
    """
    brief = briefs.brief_for(i18n.PSEUDO_LOCALE)
    assert brief is not None, "the locale has no brief, so there is no list to audit"
    declared = sorted(brief.unit_headers)
    ids = {key for key, _, _ in _committed_pirate()}

    stale = sorted(one for one in declared if one not in ids)
    assert stale == [], f"{len(stale)} declared unit headers are not catalog ids any more: {stale}"

    not_measurements = sorted(
        one for one in declared
        if len(one) > 48 or "<" in one or "%" in one or one.rstrip().endswith((".", "?", "!"))
        or not any(unit in one for unit in _MEASURE_UNITS)
    )
    assert not_measurements == [], (
        f"{len(not_measurements)} declared unit headers do not name a quantity and its unit, so they are "
        f"labels that have to be translated: {not_measurements}"
    )

    exercised = sorted(
        {key for key, sources, strings in _committed_pirate()
         for source, string in zip(sources, strings, strict=True)
         if key in brief.unit_headers and author.flourish_tail(source, string)}
    )
    assert exercised, (
        f"no entry uses the permission, so {declared} is a list of ids nobody is answering: either the "
        "list is stale or the author stopped honouring it"
    )
    # An id on the list that the catalog currently *re-words* is allowed to stay. The permission is for a
    # kind of line, not for one run's answer: `Removed (ms)` reading as `Scuttled (ms)` today does not mean
    # the next author run may not render it as `Removed (ms), arrr`, and the ruling says that answer is the
    # right one for a measurement header. Refusing a correct answer because a previous run phrased it
    # differently would make the guard fight the ruling it exists to hold.


def test_the_shipped_pirate_catalog_keeps_english_only_where_it_was_declared():
    """The permission read from the other end: what the catalog actually answers in English.

    `test_every_authored_catalog_passes_every_check_the_author_applies` refuses an undeclared echo,
    which is the failure it has to catch. This is the readable version of the same fact — the full list of
    entries the shipped file hands back as English, grouped by which permission let them through — because
    the question a reviewer asks is not "does the check pass" but "how much of this page is still English,
    and who said so".
    """
    brief = briefs.brief_for(i18n.PSEUDO_LOCALE)
    assert brief is not None
    flourished, verbatim, unlicensed = [], [], []
    for key, sources, strings in _committed_pirate():
        for source, string in zip(sources, strings, strict=True):
            echoed = author.flourish_tail(source, string) or author.english_head(source, string)
            if echoed and key not in brief.unit_headers:
                unlicensed.append((source, string, echoed))
            elif echoed:
                flourished.append(source)
            elif source == string:
                verbatim.append(source)
                if key not in brief.name_ids:
                    unlicensed.append((source, string, "the whole line"))
    assert unlicensed == [], (
        f"{len(unlicensed)} entries hand back the English without a declared permission. Kept under "
        f"`unit_headers`: {sorted(set(flourished))}. Kept under `name_ids`: {sorted(set(verbatim))}. "
        f"Kept by nobody: {unlicensed[:6]}"
    )


def test_the_pirate_name_ids_are_names_and_are_answered_as_the_english():
    """The second permission on #498's ruling, audited the same way: it must stay a list of *names*.

    `Brief.name_ids` says these entries are not prose — an API shape, a printed format — so the English is
    the right answer and the author must not spend its retries inventing a name for a protocol. That is a
    permission to ship English, so the audit is harsher than the list:

    * **every id is really in the catalog**, so the list cannot quietly accumulate stale permissions;
    * **every word of the id is a proper name**, i.e. capitalised, or a digit-bearing token like `v1`, or a
      single letter like the `s` in `%(seconds)ss`. That is what keeps `context`, `granted` and `Another`
      out: a lowercase common word proves the line is something to *say*, and something to say has to be
      translated;
    * **the catalog answers each one with exactly the English**, because that is the whole content of the
      permission — an entry on the list answered with flavour has taken the exemption and then added a
      word nobody licensed.
    """
    brief = briefs.brief_for(i18n.PSEUDO_LOCALE)
    assert brief is not None
    declared = sorted(brief.name_ids)
    entries = {key: (sources, strings) for key, sources, strings in _committed_pirate()}

    stale = sorted(one for one in declared if one not in entries)
    assert stale == [], f"{len(stale)} declared name ids are not catalog ids any more: {stale}"

    def is_name(text: str) -> bool:
        # The same lifting the model is shown: what is inside `[[Pn]]` is a value the program fills in,
        # not wording anybody has to translate.
        prose = author.protect(text).prose
        words = re.findall(r"[A-Za-z0-9][A-Za-z0-9/’’-]*", prose)
        return all(one[0].isupper() or any(ch.isdigit() for ch in one) or len(one) == 1
                   for one in words)

    prose = sorted(one for one in declared if not is_name(one))
    assert prose == [], (
        f"{len(prose)} declared name ids carry an ordinary lowercase word, so they are prose to translate "
        f"rather than a name to print: {prose}"
    )

    not_verbatim = sorted(key for key in declared if list(entries[key][1]) != list(entries[key][0]))
    assert not_verbatim == [], (
        f"{len(not_verbatim)} name ids are not answered with the English, which is the only thing the "
        f"permission licenses: {[(one, entries[one][1]) for one in not_verbatim]}"
    )


def test_sync_does_not_refuse_the_names_the_brief_told_the_author_to_keep():
    """#559: the merge's silently-English guard reads the same list the author's judge reads.

    `sync` refuses a catalog whose translated entries are the English, because that is the shape a machine-
    authored locale exists to make impossible (#388). Three ids in the corpus are answered as the English
    **on purpose** — `OpenAI /v1`, `Anthropic Messages`, `%(seconds)ss` name an API shape or a printed format
    the reader types back — and the brief says so through `Brief.name_ids`. Read without that list, `sync`
    refused the catalog the author had just written correctly, and raised before writing the merge: the
    `zh-Hans` catalog (#558) could not be created by the pipeline at all. The exemption is the brief's own
    list rather than a hard-coded triple, so a brief naming nothing is exempt from nothing — which is what
    the second half of this test holds.
    """
    for locale in i18n.SUPPORTED_LOCALES:
        brief = briefs.brief_for(locale)
        if brief is None:
            # `en` has no brief and no author: its catalog *is* the English corpus, and the source
            # language answering in English is not a translation that said nothing. `sync` reads the
            # guard the same way — it applies it to the locales it has a filler for.
            continue
        with i18n.catalog_path(locale).open("rb") as handle:
            catalog = read_po(handle, locale=i18n.babel_tag(locale))
        found = silently_english(catalog, name_ids=brief.name_ids)
        assert found == (), f"{locale}: {len(found)} entries render English under a name the brief did not give: {found[:3]}"

    # Take the permission away and the rule bites on exactly the ids it was licensed for: the guard is not
    # gone, it is informed.
    brief = briefs.brief_for(i18n.PSEUDO_LOCALE)
    assert brief is not None and brief.name_ids
    with i18n.catalog_path(i18n.PSEUDO_LOCALE).open("rb") as handle:
        catalog = read_po(handle, locale=i18n.PSEUDO_LOCALE)
    withheld = set(silently_english(catalog))
    assert set(brief.name_ids) <= withheld, (
        f"the merge stopped seeing {sorted(set(brief.name_ids) - withheld)} as English even without the "
        "exemption, so this test is not measuring the rule it claims to"
    )


# --- a merge may not take translation away -------------------------------------------------------


@pytest.fixture
def merge_tree(tmp_path, monkeypatch):
    """A locale tree a merge can be pointed at, over a corpus this file controls.

    The shipped catalogs are the wrong material for this guard: 1,200 entries of other people's work,
    none of which can be shortened without editing the English first. Two ids and a hand-written catalog
    make the run small enough to read, and the pipeline runs over them unchanged.
    """
    pot = Catalog()
    pot.add("Servers", locations=[("probe.html", 1)])
    pot.add("A conversation held the machine for %(seconds)s s.", locations=[("probe.html", 2)])
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    monkeypatch.setattr(extract_mod, "extract", lambda: pot)
    i18n.reset_catalog_cache()
    return tmp_path


def _seed_catalog(root: Path, locale: str, **entries: str) -> Path:
    """Write one locale's catalog by hand, so a test knows exactly what the merge starts from."""
    catalog = Catalog(locale=i18n.babel_tag(locale))
    for msgid, msgstr in entries.items():
        catalog.add(msgid, msgstr or None, locations=[("probe.html", 1)])
    path = root / locale / i18n.CATALOG_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        write_po(handle, catalog)
    return path


def _catalog_with(entries: dict[str, str]) -> Catalog:
    """A catalog from a `{msgid: msgstr}` map, for the guard's own tests where no file is involved."""
    catalog = Catalog(locale=i18n.PSEUDO_LOCALE)
    for msgid, msgstr in entries.items():
        catalog.add(msgid, msgstr or None, locations=[("probe.html", 1)])
    return catalog


def _shrink_one(catalog: Catalog, *, reauthor: bool = False) -> int:
    """Stand in for a machine filler: rewrite one entry with **less** of the sentence than it held.

    #498 took the model out of `sync`, so nothing in today's pipeline shortens an entry by itself, which
    is precisely why the guard cannot be tested by running the pipeline. What it has to be armed against
    is the next filler — and the one that did the damage was exactly this shape: an entry rewritten from
    the English, coming back well formed and two clauses shorter (#647).
    """
    entry = catalog.get("Servers")
    assert entry is not None and entry.string, "the fixture stopped seeding the entry this rewrites"
    entry.string = "Servers, matey"
    return 1


def _fuzz_one(catalog: Catalog, *, reauthor: bool = False) -> int:
    """Stand in for the other shape #647 measured: the text stays, the `fuzzy` flag stops the page using it."""
    entry = catalog.get("Servers")
    assert entry is not None and entry.string, "the fixture stopped seeding the entry this flags"
    entry.flags.add("fuzzy")
    return 0


def test_a_merge_that_shortens_a_translation_refuses_and_names_the_entry(merge_tree, monkeypatch):
    """#647: the run that shortened two shipped sentences reported a healthy percentage. It may not again.

    The ruling is that the run **refuses** rather than warns, because the alternative is a line inside a
    report nobody reads at the moment they are not looking at the catalogs. It names the entries, because
    the confirmation the flag asks for is a per-entry judgement: this sentence was meant to be shorter,
    that one was four clauses of explanation someone had already paid for.

    And it writes nothing at all — including for the locales that were fine. A run that stopped after
    `en` would leave a tree where one catalog has the new ids and another still carries a sentence the
    first one no longer translates.
    """
    seeded = {
        locale: _seed_catalog(
            merge_tree, locale,
            Servers="Servers ahoy, matey, all hands",
            **{"A conversation held the machine for %(seconds)s s.":
               "A parley held the machine for %(seconds)s s, matey."},
        ).read_bytes()
        for locale in i18n.SUPPORTED_LOCALES
    }
    monkeypatch.setitem(sync_mod._FILLERS, i18n.PSEUDO_LOCALE, _shrink_one)

    with pytest.raises(SystemExit) as refused:
        sync_mod.sync(write=True, quiet=True)

    said = str(refused.value)
    assert "1 entry lost translation" in said, said
    assert "Servers" in said, "the refusal has to name the entry, not just count it"
    assert "--allow-loss" in said, "the refusal has to say how a person confirms it was meant"
    for locale, before in seeded.items():
        after = (merge_tree / locale / i18n.CATALOG_FILENAME).read_bytes()
        assert after == before, f"{locale} was written by a run that refused"


def test_a_confirmed_loss_writes_and_still_reports_what_it_took(merge_tree, monkeypatch, capsys):
    """Confirming the re-authoring changes what the run does, not what it says.

    The ruling wants the line visible in the confirmed case too: a person who approved a re-authoring is
    the reader who wants to know what it did, and the loop is sync refuses → confirm → sync writes →
    the line says what went.
    """
    path = _seed_catalog(
        merge_tree, i18n.PSEUDO_LOCALE,
        Servers="Servers ahoy, matey, all hands",
        **{"A conversation held the machine for %(seconds)s s.":
           "A parley held the machine for %(seconds)s s, matey."},
    )
    monkeypatch.setitem(sync_mod._FILLERS, i18n.PSEUDO_LOCALE, _shrink_one)

    coverages = sync_mod.sync(write=True, quiet=False, allow_loss=True)

    out = capsys.readouterr().out
    assert "1 entry lost translation" in out, out
    assert "--allow-loss" in out, "a confirmed loss has to say it was confirmed"
    assert "Servers, matey" in path.read_text(), "the confirmed run was supposed to write"
    assert coverages[i18n.PSEUDO_LOCALE].translated == 2


def test_a_merge_that_stops_serving_a_translation_says_so_without_refusing(merge_tree, monkeypatch,
                                                                          capsys):
    """A `fuzzy` flag is Babel correctly refusing to vouch for a translation — so it is reported, not gated.

    Refusing here would make every re-worded English sentence an error a person has to wave through, and
    the flag would stop being information. It is reported at all because the flag is invisible in the
    number it does not move: coverage counts the entry as untranslated and the page falls back to English,
    while the terminal just printed a percentage. The second run asks whether the line measures what the
    merge **did**, not what state the catalog happens to be in.
    """
    _seed_catalog(
        merge_tree, i18n.PSEUDO_LOCALE,
        Servers="Servers ahoy, matey, all hands",
        **{"A conversation held the machine for %(seconds)s s.":
           "A parley held the machine for %(seconds)s s, matey."},
    )
    monkeypatch.setitem(sync_mod._FILLERS, i18n.PSEUDO_LOCALE, _fuzz_one)

    sync_mod.sync(write=True, quiet=False)
    out = capsys.readouterr().out
    assert "stops translating" in out and "Servers" in out, out

    monkeypatch.delitem(sync_mod._FILLERS, i18n.PSEUDO_LOCALE)
    sync_mod.sync(write=True, quiet=False)
    assert "stops translating" not in capsys.readouterr().out, (
        "the line counts entries that are already fuzzy, so a run is blamed for a flag it did not set"
    )


def test_the_loss_guard_reads_a_shorter_answer_and_not_the_six_lookalikes() -> None:
    """The guard's own edges, where a naive "is the string shorter" would report a clean merge as damage.

    An id the merge no longer carries is not loss: Babel moved it to the catalog's obsolete set with its
    text, and `_check`'s drift report is where "the English stopped rendering" belongs. A blank answer
    getting blanks back is not loss. A longer answer is not loss. And a plural pair counts **per form**,
    because a catalog that empties the second form while keeping the first is a hole in a sentence.
    """
    before = _catalog_with({
        "Kept": "Kept, matey",
        "Shrank": "A long answer, matey",
        "Emptied": "Was translated, matey",
        "Gone": "Was translated, matey",
        "Grew": "Short, matey",
        "Same": "Same, matey",
        "Blank": "",
    })
    after = _catalog_with({
        "Kept": "Kept, matey",
        "Shrank": "Shorter",
        "Emptied": "",
        "Grew": "A longer answer than before, matey",
        "Same": "Same, matey",
        "Blank": "",
    })  # `Gone` is simply absent from `after`: the English stopped rendering.
    assert list(translation_loss(before, after)) == [
        ("Emptied", "form 0 lost its translation"),
        ("Shrank", f"form 0 shrank {len('A long answer, matey')} → {len('Shorter')} characters"),
    ]

    was = Catalog(locale=i18n.PSEUDO_LOCALE)
    was.add(("one model", "%(n)s models"), ("one model, matey", "many models, matey"))
    now = Catalog(locale=i18n.PSEUDO_LOCALE)
    now.add(("one model", "%(n)s models"), ("one model, matey", ""))
    assert translation_loss(was, now) == (("one model", "form 1 lost its translation"),)


@pytest.mark.slow
def test_the_shipped_catalogs_lose_nothing_to_a_merge(capsys) -> None:
    """The guard reads clean on the real catalogs, so every future run's `loss` line means something.

    A guard that always fires is a guard someone passes `--allow-loss` to without reading. This is the
    same corpus-level check `test_a_sync_of_an_already_synced_tree_changes_no_bytes` makes about bytes,
    aimed at the new rule, and it writes nothing.
    """
    sync_mod.sync(write=False, quiet=False)
    out = capsys.readouterr().out
    assert "loss " not in out, out
    assert "stops translating" not in out, out


def test_every_authored_catalog_says_who_authored_it():
    """The header is the file's answer to "may I hand-edit this?", so it has to name the real author.

    An entry hand-tuned into a catalog the next run overwrites is work nobody sees twice, which is why
    both `sync` and `author` write this text and this test checks it is the current one. The second half
    is the `zh-Hans` shape specifically: part of that catalog is written from a ruling in
    `docs/terminology.md` rather than from a completion, and a header that says only "the model wrote
    this" mis-states the provenance of the entries the guide settles (#558).
    """
    authored = [code for code in i18n.SUPPORTED_LOCALES if briefs.brief_for(code) is not None]
    assert authored, "no shipped locale has a brief, so no catalog claims an author"
    for code in authored:
        with i18n.catalog_path(code).open("rb") as handle:
            header = read_po(handle, locale=i18n.babel_tag(code)).header_comment
        # `write_po` re-wraps a header comment at its own width, so the wording is what is being checked,
        # not where the line breaks land.
        said = " ".join(one for line in header.splitlines() for one in line.lstrip("# ").split())
        assert "scripts/locale/author.py" in said, f"{code}: {header}"
        if briefs.brief_for(code).terminology_locale:
            assert "docs/terminology.md" in said and "word for word" in said, (
                f"{code}: its header credits the model alone, and the guide answers some of its ids"
            )


def test_the_one_line_a_person_wrote_says_so_beside_itself():
    """The header's "do not hand-edit" is only fair while every entry really came from the author.

    The landing page's hero sentence is the exception: nine asks returned it as the English with `arrr`
    on it or as the English with the `<strong>` markers dropped, so it was written by hand once and kept
    — which the catalog's own rule (#353) honours. The note beside the entry is what makes that visible
    to a reader, and this test is what stops a silent hand-edit from borrowing the cover. #565 gave the
    tool's own entries the same treatment from the other side: an entry it wrote carries
    `author.AUTHOR_MARKER` instead of a "by hand" note, and the entry the tool could not translate
    carries its own refusal note — every commented entry has to say one of those, so the comment can
    never become decoration.
    """
    with i18n.catalog_path(i18n.PSEUDO_LOCALE).open("rb") as handle:
        catalog = read_po(handle, locale=i18n.PSEUDO_LOCALE)
    commented = [(str(message.id), " ".join(message.user_comments)) for message in catalog
                 if message.id and message.user_comments]
    assert commented, "a catalog with no note about who wrote what cannot be reviewed"
    unexplained = [one for one in commented
                   if "by hand" not in one[1] and author.AUTHOR_MARKER not in one[1]]
    assert unexplained == [], f"entries carry comments that do not say who wrote them: {unexplained[:3]}"
    assert any("author refused" in one[1] for one in commented), (
        "the line the author could not translate is not marked as its own case: "
        f"{[one[0][:60] for one in commented]}"
    )


# --- the write paths ------------------------------------------------------------------------------

def test_ui_locale_refuses_a_language_with_no_catalog():
    """Both write paths, because a setting that silently renders English reads as a broken product."""
    with pytest.raises(ValueError) as raised:
        i18n.validate_locale("fr")
    assert "en" in str(raised.value) and "pir" in str(raised.value)
    with pytest.raises(ValueError):
        asyncio.run(set_runtime_setting("ui_locale", "fr"))
    # The boot path validates too: `BUNCHA_AI_UI_LOCALE=fr` is a startup error, not a page that
    # looks un-translated. `ValidationError` is a `ValueError`, so the two paths read alike.
    with pytest.raises(ValidationError):
        Settings(ui_locale="fr")
    assert i18n.validate_locale(" PIR ") == "pir"
    assert i18n.validate_locale("pir-GB") == "pir"


def test_the_profile_form_stores_a_choice():
    with TestClient(app) as client:
        _login(client)
        page = client.get("/profile")
        assert page.status_code == 200
        assert "Deployment default (en)" in page.text, "the blank option must name what it follows"
        r = client.post("/profile/locale",
                        data={"locale": "pir", "csrf_token": client.cookies.get("lr_csrf")},
                        follow_redirects=False)
        assert r.status_code == 303
        assert _stored_locale() == "pir"
        followed = client.get("/profile")
        assert 'value="pir"' in followed.text and 'selected' in followed.text


def test_the_profile_form_can_clear_the_choice_back_to_the_default():
    _set_locale("pir")
    with TestClient(app) as client:
        _login(client)
        r = client.post("/profile/locale",
                        data={"locale": "", "csrf_token": client.cookies.get("lr_csrf")},
                        follow_redirects=False)
        assert r.status_code == 303
        assert _stored_locale() is None


def test_the_profile_form_refuses_an_unsupported_language_and_changes_nothing():
    _set_locale("pir")
    try:
        with TestClient(app) as client:
            _login(client)
            r = client.post("/profile/locale",
                            data={"locale": "de", "csrf_token": client.cookies.get("lr_csrf")},
                            follow_redirects=False)
            assert r.status_code == 422
            assert "ui_locale must be one of" in r.text
            assert _stored_locale() == "pir"
    finally:
        _set_locale(None)


def test_the_settings_page_offers_the_locale_and_the_reference_stays_english():
    """The reference is operator-facing documentation; #353 translates the UI, not the vocabulary."""
    with TestClient(app) as client:
        _login(client)
        english = client.get("/settings")
        assert 'name="ui_locale"' in english.text
        assert "Interface language" in english.text
        translated = client.get("/settings?lang=pir")
        assert '<html lang="pir">' in translated.text
        assert "Interface language" in translated.text
        assert "Global queue depth" in translated.text


def _branding_card(page: str) -> str:
    """The Branding card's markup, so a page-wide assertion cannot pass on another card's control.

    #391 took the anchor off `<h2>Branding</h2>` and onto the `<section>` that carries the control.
    The heading is a message id now, so under `pir` it renders whatever that locale's catalog calls it
    and the old anchor raised `ValueError` on a page that is otherwise answering perfectly — the guard
    was steering by copy, which is the one thing a locale is guaranteed to move. Every card on this page
    is one `<section class="settings-section">`, and the control's own `id` is markup the sweep does not
    touch, so bounding the slice by those two keeps the assertion card-local in any language.
    """
    control = page.index('id="ui_locale"')
    start = page.rindex('<section class="settings-section">', 0, control)
    end = page.find('<section class="settings-section">', control)
    return page[start:end if end != -1 else len(page)]


def test_the_default_language_is_a_choice_from_the_languages_this_build_ships():
    """#378: the maintainer's answer to "what is `ui_locale` for" was "keep it, as a dropdown".

    The control used to be the generic text box every Branding field gets, which made the operator
    type a language code the write path had already decided whether to accept: `fr` could only ever
    fail the save. A select over `LOCALE_OPTIONS` offers exactly the vocabulary `validate_locale`
    accepts, which is the same list the header switch and the Profile page read.

    Exactly one option carries `selected`. #353's chrome control established the rule, and it is not
    pedantry: a `<select>` with two selected options renders whichever the browser likes, and a
    `<select>` with none shows the first entry while the stored value is something else — both say
    the deployment defaults to a language it does not.
    """
    with TestClient(app) as client:
        _login(client)
        branding = _branding_card(client.get("/settings").text)
        assert '<select id="ui_locale" name="ui_locale">' in branding
        assert '<input id="ui_locale"' not in branding, "the default language must not be free text"

        control = branding[branding.index('<select id="ui_locale"'):branding.index("</select>")]
        offered = re.findall(r'<option value="([^"]+)"', control)
        assert offered == [tag for tag, _ in i18n.locale_options()], (
            "the Settings page, the header switch and the Profile page offer one vocabulary"
        )
        assert control.count("selected") == 1
        for _tag, label in i18n.locale_options():
            assert label in control
        assert '"fr"' not in control, "a language with no catalog cannot be offered, only refused"


def test_saving_the_default_language_from_the_dropdown_changes_every_page():
    """The dropdown is not decoration: its value is what the chain's last rung reads.

    Posted on its own, which is allowed — `POST /settings` takes the whitelist intersected with the
    form, so this moves `ui_locale` and nothing else. The admin account carries no language of its
    own here, so the deployment default is what the page resolves to.
    """
    _set_locale(None)
    asyncio.run(set_runtime_setting("ui_locale", "en"))
    try:
        with TestClient(app) as client:
            _login(client)
            branding = _branding_card(client.get("/settings").text)
            english = branding[branding.index('<select id="ui_locale"'):branding.index("</select>")]
            assert '<option value="en" selected>English</option>' in english

            r = client.post("/settings",
                            data={"ui_locale": "pir", "csrf_token": client.cookies.get("lr_csrf")},
                            follow_redirects=False)
            assert r.status_code == 303
            assert '<html lang="pir">' in client.get("/settings").text

            saved = _branding_card(client.get("/settings").text)
            control = saved[saved.index('<select id="ui_locale"'):saved.index("</select>")]
            assert '<option value="pir" selected>' in control
            assert control.count("selected") == 1
    finally:
        asyncio.run(set_runtime_setting("ui_locale", "en"))


def test_a_template_that_does_not_parse_is_reported_not_dropped_silently():
    """The coverage number is only a measurement if a template cannot vanish from it in silence.

    #391 found this by being fooled by it. `{% trans name=value trimmed %}` is a
    `TemplateSyntaxError` — the flag has to precede the variables — and Babel's answer to a template it
    cannot parse is to yield *no messages from it*, without raising. So `sync` printed the previous
    run's total (95 ids), reported 100 % filled for both locales, and exited 0, while the page whose
    block was malformed had just stopped contributing to the corpus. A sweep of the remaining 17
    templates run against that number would have reported success on nothing.

    So the guard is in both directions: the real corpus parses, and the exact mistake that hid the
    page is caught rather than swallowed.
    """
    assert extract_mod.corpus_parse_errors() == []

    # The order that hid signup.html, and the one that is legal, checked at the granularity the
    # extractor needs — a reported error is what stops the run, silence is what does not.
    assert extract_mod.parse_error("{% trans c=x trimmed %}a {{ c }} b{% endtrans %}")
    assert extract_mod.parse_error("{% trans trimmed c=x %}a {{ c }} b{% endtrans %}") is None

    # The same template rendered through the app's own environment: `parse_error` agrees with the
    # renderer about what is valid, so the guard cannot drift into rejecting markup pages ship with.
    from buncha_ai.admin.web import templates

    templates.env.parse("{% trans trimmed c=x %}a {{ c }} b{% endtrans %}")


@pytest.mark.slow
def test_a_sync_of_an_already_synced_tree_changes_no_bytes(tmp_path, monkeypatch):
    """#773/#789: nothing in a catalog moves unless a message does.

    Three generated things used to change on their own, and each one made conflicts with no content
    in them: the `POT-Creation-Date` header was restamped on every run (`Catalog.update` copies the
    template's header, and the template is extracted fresh), a merge then copied whichever branch's
    stamp it saw, and every `#:` reference carried a source **line number** — so two branches that
    each added a line to `admin/web.py` disagreed about `:398` vs `:399` for entries neither had
    touched. Measured across one day's queue, several otherwise-green pull requests were kicked back
    for those lines alone, and a merge server that rebases for you gives the same sentence it gives a
    genuine overlap, so the kick-back could not say which kind of conflict it was.

    Pinned at what the merge queue needs: two syncs of one tree are byte-identical, the stamp is the
    constant every branch agrees on, and neither the shipped catalogs nor a fresh extraction carries a
    line number in a reference.
    """
    for locale in i18n.SUPPORTED_LOCALES:
        target = tmp_path / locale / i18n.CATALOG_FILENAME
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(i18n.catalog_path(locale).read_bytes())
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    i18n.reset_catalog_cache()

    sync_mod.sync(write=True, quiet=True)
    first = {locale: (tmp_path / locale / i18n.CATALOG_FILENAME).read_bytes()
             for locale in i18n.SUPPORTED_LOCALES}
    stamp = b'"POT-Creation-Date: 1970-01-01 00:00+0000\\n"'
    undated = sorted(locale for locale, blob in first.items() if stamp not in blob)
    assert undated == [], f"{undated} came back without the constant stamp, so a merge can still move it"

    sync_mod.sync(write=True, quiet=True)
    second = {locale: (tmp_path / locale / i18n.CATALOG_FILENAME).read_bytes()
              for locale in i18n.SUPPORTED_LOCALES}
    changed = sorted(locale for locale in second if second[locale] != first[locale])
    assert changed == [], f"two syncs of one tree wrote different bytes in {changed}"

    numbered = [
        (message.id, location)
        for message in extract_mod.extract() for location in message.locations
        if location[1] is not None
    ]
    assert numbered == [], (
        "extraction attached a source line number, so a line moving would change the catalogs: "
        f"{numbered[:3]}"
    )


def test_no_catalog_reference_carries_a_source_line_number():
    """#789: a reference says which file, never which line.

    Every `#:` comment is generated, and a line number in it changes whenever anything above the
    string moves — which every UI pull request does, to `admin/web.py` and the templates alike. Two
    branches then disagree about `:398` vs `:399` for entries neither touched, and the rebase stops
    for nothing. The file is what a reader opens; the line was never worth a conflict.
    """
    numbered = []
    for locale in i18n.SUPPORTED_LOCALES:
        with i18n.catalog_path(locale).open("rb") as handle:
            catalog = read_po(handle, locale=i18n.babel_tag(locale))
        numbered += [
            (locale, message.id, location)
            for message in catalog for location in message.locations if location[1] is not None
        ]
    assert numbered == [], (
        f"{len(numbered)} references still carry a line number, e.g. {numbered[:3]}"
    )
