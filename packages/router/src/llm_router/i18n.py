"""Interface localisation (#353): gettext catalogs, with English as the source of truth.

The maintainer's ask was a second UI language that they could read and verify themselves — Pirate —
and the follow-up that shaped this module: *"I want it to utilise the same localisation workflow that
something like chinese and other languages will eventually use."* So the mechanism here is the
ordinary one — Babel extraction, one `.po` per locale, gettext lookup at render — and Pirate is only
its first committed catalog. Nothing translates English text at request time by transforming it: a
render-time transform would bypass extraction, catalogs, translator tooling and the coverage metric,
which is the half of the pipeline Chinese needs (`scripts/locale/gen_pirate.py` runs at authoring
time, and a browser asking for `pir` reads an ordinary catalog).

Four rules this module is built around:

* **The `msgid` is the English text, and English is the source.** AGENTS.md makes other languages
  secondary and translated off the English original; gettext catalogs work the same way, so the rule
  and the mechanism agree. For the source locale the lookup is the identity — a hand-edit of
  `locale/en/messages.po` cannot change what English renders, because the message id is the text.
* **A missing entry falls back to the English `msgid`**, never to an empty label. Here the id *is* the
  English text, which is what makes that fallback a real sentence rather than a raw key on the page.
  An incomplete locale is an English UI plus a coverage report saying how far short it is (`coverage`),
  and that is what lets a partly translated language ship.
* **The locale is resolved per request**, in one order: `?lang=` → the account's stored preference
  (`user.locale`, edited on the Profile page) → the `ui_locale` runtime setting → `en`. An unknown
  locale falls back rather than 400, because a browser extension appending `?lang=fr` to a link must
  not break the page. The browser's `Accept-Language` is deliberately *not* read: an account's
  explicit choice and the operator's default are the only things that decide, so nothing about the
  viewer's machine overrides them silently.
* **Formatting is out of scope.** #112's thousands separators and #40's local-time rendering are
  unchanged here: numbers and dates are a second feature with its own decisions, so a translated page
  still shows `$1,234.56` and UTC timestamps.

Locale tags: `en` is ISO 639-1 and ISO 639-3 alike; `pir` is the ISO 639-3 tag Babel assigns to
Pirate English, so `<html lang="pir">` is a registered tag rather than an invented `en-pirate`.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jinja2
from babel.messages.pofile import read_po

LOCALE_DIR = Path(__file__).resolve().parent / "locale"
CATALOG_FILENAME = "messages.po"

# The locale every page falls back to, and the one whose "translation" is the message id itself.
SOURCE_LOCALE = "en"
# ISO 639-3 for Pirate English. It exists so the pseudo-locale can be a real catalog with a real
# language tag instead of a made-up code (see the module docstring for why it is a catalog at all).
PSEUDO_LOCALE = "pir"
# The locales this build ships catalogs for. `ui_locale` validates against it, `resolve_locale`
# accepts only it, and `scripts/locale/sync.py` reports coverage for exactly these — so adding a
# language means one entry here and one directory under `locale/`, not a new mechanism.
SUPPORTED_LOCALES: tuple[str, ...] = (SOURCE_LOCALE, PSEUDO_LOCALE)

# Human names for the shipped locales, as the Profile page's selector prints them. Babel has no locale
# data for `pir` (`Locale.parse("pir")` raises `UnknownLocaleError`), and asking a locale for its own
# name prints it in that language — Chinese arrives as "中文", which an English page should not state as
# if it were the only spelling. So the labels are authored here, keyed by tag; a locale with no entry
# is labelled with its tag rather than guessed at.
LOCALE_LABELS: dict[str, str] = {SOURCE_LOCALE: "English", PSEUDO_LOCALE: "Pirate English"}


def locale_label(locale: str) -> str:
    """The name to show a person for a locale tag, falling back to the tag itself."""
    return LOCALE_LABELS.get(locale, locale)


def locale_options() -> tuple[tuple[str, str], ...]:
    """The selector's choices in supported order, as `(tag, label)` pairs."""
    return tuple((tag, locale_label(tag)) for tag in SUPPORTED_LOCALES)

# The plural rule every catalog in this build declares. Plural *forms* beyond two are not supported
# yet: `ngettext` below selects by "one or not", and `scripts/locale/sync.py` refuses to write a
# catalog whose `Plural-Forms` header says otherwise, so a language with three forms is a loud
# pipeline failure rather than silently wrong copy.
TWO_FORM_PLURAL_RULE = "n != 1"

# Which locale the current render is answering. A context var because each ASGI request runs in its
# own copied context: `render()` sets it and the template reads it through the gettext callables
# installed by `install_jinja`, so two concurrent requests in different languages cannot see each
# other's locale.
current_locale: ContextVar[str] = ContextVar("llm_router_ui_locale", default=SOURCE_LOCALE)


@dataclass(frozen=True)
class Strings:
    """One locale's catalog, in the shape the render path wants.

    `singular` maps a message id to its translation; `plural` maps the singular id to the pair of
    forms. `untranslated` is the ids this locale has not filled — the list behind `coverage`, and the
    exact work list a human translator gets from `msgfmt --statistics`. An obsolete entry is not a
    translation of anything that still renders, so it is dropped rather than kept as a stale string.
    """

    locale: str
    singular: dict[str, str]
    plural: dict[str, tuple[str, str]]
    untranslated: tuple[str, ...]
    plural_rule: str


@dataclass(frozen=True)
class Coverage:
    """How complete one locale is — #353's "completeness is a metric, not a vibe".

    `total` counts the message ids extraction produced (header and obsolete entries excluded),
    `translated` those with a non-empty, non-fuzzy `msgstr`. `percent` is the number the docs quote
    and the tests pin: `en` is complete by construction, `pir` is pinned at 100 %, and a real
    language starts wherever its translator has reached with this same report naming what is left.
    """

    locale: str
    total: int
    translated: int
    untranslated: tuple[str, ...]

    @property
    def percent(self) -> float:
        if self.total == 0:
            return 100.0
        return 100.0 * self.translated / self.total


_catalogs: dict[str, Strings] = {}


def _msgid_text(msgid: str | tuple[str, str]) -> str:
    """A catalog key's singular text — the string `gettext` is called with.

    Babel keys a plural entry as a `(singular, plural)` tuple, and the coverage report lists work left
    to do by what a translator reads: the singular form, once, rather than a tuple per message.
    """
    return msgid[0] if isinstance(msgid, tuple) else str(msgid)


def catalog_path(locale: str) -> Path:
    """Where one locale's catalog lives: `locale/<locale>/messages.po`."""
    return LOCALE_DIR / locale / CATALOG_FILENAME


def reset_catalog_cache() -> None:
    """Forget loaded catalogs. Catalogs are read once per process; a test that rewrites one calls this."""
    _catalogs.clear()


def load_catalog(locale: str) -> Strings:
    """Parse and cache one locale's `.po`. A locale with no catalog is an empty one, not an error.

    Fuzzy entries are ignored rather than trusted: `fuzzy` means a human has to confirm the match, and
    rendering an unconfirmed guess is worse than falling back to English. The header entry (an empty
    message id) is skipped for the reason `msgfmt` skips it, and an obsolete entry — the record of an
    English string that has since moved — is never a translation of anything that still renders, so
    Babel's separate `catalog.obsolete` collection is not read here at all.
    """
    cached = _catalogs.get(locale)
    if cached is not None:
        return cached
    path = catalog_path(locale)
    singular: dict[str, str] = {}
    plural: dict[str, tuple[str, str]] = {}
    untranslated: list[str] = []
    rule = TWO_FORM_PLURAL_RULE
    if path.exists():
        with path.open("rb") as handle:
            catalog = read_po(handle, locale=locale)
        rule = catalog.plural_forms or TWO_FORM_PLURAL_RULE
        for message in catalog:
            if not message.id:
                continue
            if message.fuzzy or not message.string:
                untranslated.append(_msgid_text(message.id))
                continue
            if isinstance(message.id, tuple):
                if isinstance(message.string, tuple):
                    plural[message.id[0]] = (str(message.string[0]), str(message.string[1]))
                else:  # a translator who filled only the singular form: better than nothing
                    singular[message.id[0]] = str(message.string)
            else:
                singular[str(message.id)] = str(message.string)
    cached = Strings(locale, singular, plural, tuple(untranslated), rule)
    _catalogs[locale] = cached
    return cached


def gettext(message: str) -> str:
    """The message id in the locale this request is rendering, or the id itself.

    The source locale short-circuits to the id: English is the source of truth, so `locale/en` is a
    record of the corpus rather than something the render depends on, and an English page cannot be
    changed by a catalog edit. Every other locale falls back to the id when an entry is missing —
    never to an empty string, and never to a visibly raw id in a way that reads as a bug in the page.
    """
    locale = current_locale.get()
    if locale == SOURCE_LOCALE:
        return message
    return load_catalog(locale).singular.get(message) or message


def _plural_index(count: int) -> int:
    """Index into a catalog's two plural forms: 0 for one, 1 for anything else.

    English and Pirate share this rule, which is why it can be hard-coded; a catalog declaring more
    forms is refused at generation time (`TWO_FORM_PLURAL_RULE`), so there is no third form to pick.
    """
    return 0 if count == 1 else 1


def ngettext(singular: str, plural: str, count: int) -> str:
    """Plural form of a message, with the same fallback rule as `gettext`.

    `newstyle` gettext means a template can write `{% trans count=n %}1 server{% pluralize %}{{ count }}
    servers{% endtrans %}`; the id Babel extracts is the singular, so that is the lookup key.
    """
    locale = current_locale.get()
    if locale != SOURCE_LOCALE:
        entry = load_catalog(locale).plural.get(singular)
        if entry:
            return entry[_plural_index(count)]
    return singular if _plural_index(count) == 0 else plural


def normalize_locale(value: Any) -> str | None:
    """A locale-ish value to a supported tag, or None when it names no catalog we have.

    Accepts the shapes a browser or a hand-written query string produces — `PIR`, `pir`, `pir-US`,
    `pir_US` — because the interesting question about `?lang=de-DE` is "do we have `de`", not "is the
    region well-formed". Anything else is None, which callers turn into the fallback rather than a
    refusal.
    """
    if not isinstance(value, str):
        return None
    tag = value.strip().lower().replace("_", "-")
    if not tag:
        return None
    base = tag.split("-", 1)[0]
    return base if base in SUPPORTED_LOCALES else None


def resolve_locale(request: Any = None, user: Any = None, default: Any = None) -> str:
    """The locale this request should render, checked in one order (#353 §3).

    `?lang=` wins because it is the viewer asking *this page* right now; then the account's stored
    preference, which is what they set on the Profile page; then `ui_locale`, the operator's default
    for everyone; then the source locale. Each candidate is normalized, so an unknown value moves to
    the next one instead of ending the chain — an unknown locale falls back to English rather than
    failing the request.

    `user` and `request` are deliberately untyped-ish (`Any`): this is called from the render seam
    with whatever the route has, and an anonymous visitor simply has `user=None`.
    """
    candidates: list[Any] = []
    if request is not None:
        candidates.append(request.query_params.get("lang"))
    candidates.append(getattr(user, "locale", None))
    candidates.append(default)
    for candidate in candidates:
        locale = normalize_locale(candidate)
        if locale is not None:
            return locale
    return SOURCE_LOCALE


def validate_locale(value: Any) -> str:
    """`ui_locale`'s write-time validation: refuse a value with no catalog rather than store it.

    The runtime settings layer types a value but cannot say which strings are legal (#353), so this is
    the vocabulary check. It is a `ValueError` with the list in it because that message is what the
    Settings page flashes and `PUT /admin/api/v1/settings` returns as `detail` — an operator who types
    `fr` has to be told what the router speaks instead of guessing.
    """
    locale = normalize_locale(value)
    if locale is None:
        raise ValueError(
            f"ui_locale must be one of {', '.join(SUPPORTED_LOCALES)} — "
            f"{value!r} has no message catalog here"
        )
    return locale


def coverage(locale: str) -> Coverage:
    """Filled versus unfilled entries in one locale's catalog.

    Read from the `.po` rather than from the render cache, because the two disagree on purpose: a
    fuzzy entry is untranslated here and ignored by the render, and an obsolete entry is neither —
    Babel keeps those out of the iteration so a string that no longer renders cannot lower the
    percentage of the language that still does.
    """
    path = catalog_path(locale)
    if not path.exists():
        return Coverage(locale, 0, 0, ())
    with path.open("rb") as handle:
        catalog = read_po(handle, locale=locale)
    total = 0
    translated = 0
    untranslated: list[str] = []
    for message in catalog:
        if not message.id:
            continue
        total += 1
        if message.fuzzy or not message.string:
            untranslated.append(_msgid_text(message.id))
        else:
            translated += 1
    return Coverage(locale, total, translated, tuple(untranslated))


def install_jinja(environment: jinja2.Environment) -> None:
    """Give a Jinja environment `{% trans %}`, `gettext()` and `_()`.

    The callables read `current_locale` at render time, so one environment serves every locale and
    nothing is cached per template. `newstyle` is what lets a `trans` block interpolate variables
    (`{% trans hours=24 %}Last {{ hours }} h{% endtrans %}`) — the form Babel extracts with
    `%(hours)s` in the id, which is also the only form a real language can reorder.
    """
    environment.add_extension("jinja2.ext.i18n")
    environment.install_gettext_callables(gettext, ngettext, newstyle=True)
