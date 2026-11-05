"""#353: the UI locale pipeline, pinned at the four places a mistake would show up.

The ticket is the maintainer's ask for a second UI language they can read themselves — Pirate — built
on *"the same localisation workflow that something like chinese and other languages will eventually
use"*. That rules out the cheap version: a render-time English transform would prove nothing about
extraction, catalogs, translator tooling or coverage. So `llm_router.i18n` is ordinary gettext, and
`locale/pir/messages.po` is an ordinary catalog that happens to be authored by a script.

What this file guards, and why each one is a real failure rather than a nit:

* **English is byte-for-byte what it was before the pipeline existed.** `{% trans %}` wrapping is a
  refactor of the source locale's own copy, so a page must not gain or lose a word. The visible copy
  is asserted here; `tests/test_page_payload.py` and the rest of the suite hold the markup.
* **The locale chain resolves in one order and never refuses.** `?lang=` → the account's stored
  preference → `ui_locale` → `en`. A browser extension that appends `?lang=fr` must get a working
  English page, not a 400.
* **A missing entry falls back to the message id, and never to a blank label.** That is what lets a
  partly translated language ship as a working page plus a coverage number.
* **Coverage and drift are measured, not asserted blindly.** `pir` is pinned at 100 %, the catalogs
  must agree with what extraction finds in both directions, and no Pirate entry may silently equal
  its English source outside the documented `KEEP_ENGLISH` set — a catalog that renders English while
  reporting 100 % is the failure this whole design exists to make impossible.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import pytest
from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po
from fastapi.testclient import TestClient
from pydantic import ValidationError
from scripts.locale import extract as extract_mod
from scripts.locale import gen_pirate
from scripts.locale.sync import check_plural_forms
from sqlmodel import select

from llm_router import i18n
from llm_router.config import Settings
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.settings_runtime import reset_runtime_settings, set_runtime_setting

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

# Copy that comes straight out of the templates' own `{% trans %}` bodies. If the English page stops
# containing these, wrapping changed the source language rather than only marking it up.
ENGLISH_MARKERS = {
    "/": ["Dashboard", "Welcome,", "Requests in flight", "No servers yet.", "Recent activity"],
    "/keys": ["Client Keys", "Create a key", "Your keys", "Sign out"],
    "/profile": ["Profile", "Change password", "Save language"],
}
# The same pages through Pirate: the greeting, the nav verb, and a function-word change inside a
# sentence long enough that a word-for-word pass could not have produced it by accident.
PIRATE_MARKERS = {
    # The admin's own dashboard: the tiles whose label suffix only a non-admin sees are not here,
    # because this fixture signs in as the bootstrap admin.
    "/": ["Ahoy,", "Walk the plank", "Latest doings", "No servers in these waters",
          "cover the last 24 hours, arrr"],
    "/keys": ["Yer keys", "yer clients send to", "Make a key"],
    # The profile page's own copy is not wrapped yet (Phase 1 is base chrome + dashboard + keys), so
    # only the nav proves the locale reached this page.
    "/profile": ["Walk the plank"],
}


def test_pirate_replaces_the_english_copy_on_every_wrapped_page():
    with TestClient(app) as client:
        _login(client)
        for path, markers in PIRATE_MARKERS.items():
            page = client.get(f"{path}?lang=pir")
            assert page.status_code == 200, path
            for marker in markers:
                assert marker in page.text, f"{path} did not translate {marker!r}"
            # English copy the pirate catalog has replaced, gone rather than doubled up.
            assert "Sign out" not in page.text, path

_PLACEHOLDER = re.compile(r"%\([A-Za-z_][A-Za-z0-9_]*\)s|%\d*\.\d*[dsf]")
_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]*)?>")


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
            assert "Board the ship" in client.get("/login").text
            assert "Board the ship" not in client.get("/login?lang=en").text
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
    """The context var is per-request state; a leaked locale would translate the next visitor."""
    with TestClient(app) as client:
        _login(client)
        assert "Yer keys" in client.get("/keys?lang=pir").text
        assert "Your keys" in client.get("/keys").text
        assert i18n.current_locale.get() == i18n.SOURCE_LOCALE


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


# --- the committed catalogs ----------------------------------------------------------------------

def test_both_shipped_catalogs_are_complete():
    """`en` is complete by construction; `pir` is complete because its generator has run.

    A real language starts below 100 % and rises as its translator works — the same report names what
    is left, which is what makes a partly translated locale shippable rather than embarrassing.
    """
    for locale in i18n.SUPPORTED_LOCALES:
        report = i18n.coverage(locale)
        assert report.total > 0, f"{locale} ships no catalog at all"
        assert report.percent == 100.0, f"{locale} is {report.percent:.1f} %: {report.untranslated[:3]}"
        assert report.untranslated == ()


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
            catalog = read_po(handle, locale=locale)
        held = {
            msgid[0] if isinstance(msgid, tuple) else msgid
            for msgid in (m.id for m in catalog) if msgid
        }
        assert held == extracted, (
            f"{locale}: {(sorted(held - extracted)[:3], sorted(extracted - held)[:3])} "
            f"catalog vs corpus. Run `uv run python -m scripts.locale.sync`."
        )


def test_the_pirate_catalog_keeps_every_placeholder_and_every_tag():
    """A message id whose interpolation or element moved is a broken page, not a joke.

    `gen_pirate.pirate` holds these aside; this reads the *committed* file, so the guard catches a
    generator change as well as a hand-edit.
    """
    catalog = i18n.load_catalog(i18n.PSEUDO_LOCALE)
    for msgid, msgstr in catalog.singular.items():
        assert _PLACEHOLDER.findall(msgid) == _PLACEHOLDER.findall(msgstr), msgid
        assert _TAG.findall(msgid) == _TAG.findall(msgstr), msgid


def test_no_pirate_entry_is_silently_english(tmp_path):
    """Identical-to-English is allowed only where `KEEP_ENGLISH` says so, with a reason.

    This is the guard that catches the bug the generator was written into: Babel inserts a template's
    `Message` objects by reference, so filling one locale used to write into the template and hand
    the next locale English copy it had never produced. A complete catalog that renders English is
    exactly what a pseudo-locale must not be able to be.
    """
    pot = extract_mod.extract()
    generated = Catalog(locale=i18n.PSEUDO_LOCALE)
    for message in pot:
        if message.id:
            generated[message.id] = message.clone()
    gen_pirate.fill(generated)
    assert gen_pirate.unhandled(generated) == ()
    pairs = generated_by(generated)
    unchanged = {msgid for msgid, msgstr in pairs.items() if msgid == msgstr}
    assert unchanged == gen_pirate.KEEP_ENGLISH
    # And the file in the repo is what the generator produces today: a stale or hand-tuned catalog is
    # a diff away from this assertion rather than a surprise on someone's next sync.
    committed = i18n.load_catalog(i18n.PSEUDO_LOCALE)
    assert {**committed.singular, **{k: v[0] for k, v in committed.plural.items()}} == pairs


def test_the_generator_never_overwrites_a_settled_entry():
    """Re-running after new strings must not destroy a translation somebody else wrote."""
    catalog = Catalog(locale=i18n.PSEUDO_LOCALE)
    catalog.add("Servers", "Servers")            # settled: a msgstr with no fuzzy flag
    catalog.add("Keys", "Keys", flags=["fuzzy"])  # Babel's guess about moved English
    catalog.add("Recent activity")               # nobody has written this yet
    assert gen_pirate.fill(catalog) == 2
    assert catalog["Servers"].string == "Servers"
    assert catalog["Keys"].string == gen_pirate.pirate("Keys")
    assert not catalog["Keys"].fuzzy
    assert catalog["Recent activity"].string == "Latest doings"


def test_the_pirate_generator_reaches_the_copy_the_ticket_asked_for():
    """Yarr, mateys, and dollars as doubloons — asserted on real ids, not on a sample sentence."""
    assert gen_pirate.pirate("Welcome,") == "Ahoy, matey,"
    assert gen_pirate.pirate("Sign out") == "Walk the plank"
    assert gen_pirate.pirate("Your keys") == "Yer keys"
    assert gen_pirate.pirate("Total costs") == "Total plunder"
    assert gen_pirate.pirate("Costs") == "Plunder"
    # Markup and interpolation come back untouched, and a label gains no flourish it did not ask for.
    assert gen_pirate.pirate("Revoke %(name)s?") == "Revoke %(name)s, matey?"
    assert gen_pirate.pirate("Servers") == "Servers"


# --- the write paths ------------------------------------------------------------------------------

def test_ui_locale_refuses_a_language_with_no_catalog():
    """Both write paths, because a setting that silently renders English reads as a broken product."""
    with pytest.raises(ValueError) as raised:
        i18n.validate_locale("fr")
    assert "en" in str(raised.value) and "pir" in str(raised.value)
    with pytest.raises(ValueError):
        asyncio.run(set_runtime_setting("ui_locale", "fr"))
    # The boot path validates too: `LLM_ROUTER_UI_LOCALE=fr` is a startup error, not a page that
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


def generated_by(catalog: Catalog) -> dict[str, str]:
    """A catalog's `msgid → msgstr` pairs, singular form only, header excluded."""
    out: dict[str, str] = {}
    for message in catalog:
        if not message.id:
            continue
        if isinstance(message.id, tuple):
            forms = message.string if isinstance(message.string, tuple) else (message.string,)
            out[message.id[0]] = forms[0] if forms else ""
        else:
            out[message.id] = str(message.string or "")
    return out
