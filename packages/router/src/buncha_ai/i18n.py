"""Interface localisation (#353): gettext catalogs, with English as the source of truth.

The maintainer's ask was a second UI language that they could read and verify themselves — Pirate —
and the follow-up that shaped this module: *"I want it to utilise the same localisation workflow that
something like chinese and other languages will eventually use."* So the mechanism here is the
ordinary one — Babel extraction, one `.po` per locale, gettext lookup at render — and Pirate is only
its first committed catalog. Nothing translates English text at request time by transforming it: a
render-time transform would bypass extraction, catalogs, translator tooling and the coverage metric,
which is the half of the pipeline Chinese needs (`scripts/locale/author.py` translates a catalog at
authoring time, and a browser asking for `pir` reads an ordinary catalog).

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
  (`user.locale`, edited on the Profile page) → the browser-session cookie → the browser's
  `Accept-Language` → the `ui_locale` runtime setting → `en`. An unknown locale falls back rather
  than 400, because a browser extension appending `?lang=fr` to a link must not break the page.
  The three candidates that are somebody's *choice* come first — the query for this page, the cookie
  for this browser, the account for this person everywhere — and only then the two things that were
  never asked: what the browser advertises and what the deployment defaults to. #353's follow-up
  (comment 10979) is what put `Accept-Language` in the chain and asked for a session cookie: the
  maintainer's words were *"try and autodetect the best language, defaulting to english, when one is
  not manually selected"*. Detection can only ever name a locale this build ships a catalog for, so
  a browser full of languages the router has not translated changes nothing.
* **Formatting is out of scope.** #112's thousands separators and #40's local-time rendering are
  unchanged here: numbers and dates are a second feature with its own decisions, so a translated page
  still shows `$1,234.56` and UTC timestamps.

Locale tags: `en` is ISO 639-1 and ISO 639-3 alike; `pir` is the ISO 639-3 tag Babel assigns to
Pirate English, so `<html lang="pir">` is a registered tag rather than an invented `en-pirate`; and
`zh-Hans` (#558, the language #533 ruled) is a BCP 47 tag carrying its script subtag, which is the
spelling a browser sends and a reader types, while `babel_tag` is the one place it becomes the `zh_Hans`
that Babel parses (#540). Tags are matched **including** the script, so a reader who asks for a script
this build has no catalog for is not served the one it happens to have.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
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
# Simplified Chinese: the first language rather than a pseudo-locale, and the reason the pipeline was
# built the way it was (#353's "the same localisation workflow that something like chinese and other
# languages will eventually use"). #533 ruled its brief, #540 ruled its tag, #558 ships it. The tag is
# BCP 47 with its script subtag, because that is what a browser sends, what a reader pastes into
# `?lang=`, and what `<html lang>` has to carry for font and hyphenation to be chosen correctly;
# `babel_tag` is the only place the POSIX spelling `zh_Hans` exists.
ZH_HANS_LOCALE = "zh-Hans"
# The locales this build ships catalogs for. `ui_locale` validates against it, `resolve_locale`
# accepts only it, and `scripts/locale/sync.py` reports coverage for exactly these — so adding a
# language means one entry here and one directory under `locale/`, not a new mechanism. A language
# listed here is not a claim that it is finished: coverage is the number that says how far it got.
SUPPORTED_LOCALES: tuple[str, ...] = (SOURCE_LOCALE, PSEUDO_LOCALE, ZH_HANS_LOCALE)

# Human names for the shipped locales, as the Profile page's selector prints them. Babel has no locale
# data for `pir` (`Locale.parse("pir")` raises `UnknownLocaleError`), and asking a locale for its own
# name prints it in that language — Chinese arrives as "中文", which an English page should not state as
# if it were the only spelling. So the labels are authored here, keyed by tag; a locale with no entry
# is labelled with its tag rather than guessed at.
LOCALE_LABELS: dict[str, str] = {SOURCE_LOCALE: "English", PSEUDO_LOCALE: "Pirate English",
                                  ZH_HANS_LOCALE: "简体中文"}

# #813's ruling (2026-12-14, comments 24461 and 24462): the topbar marker beside the language name
# is a real flag, on the maintainer's mapping — English to the Australian flag (he reads the UI in
# en-AU), Pirate English to the same flag (the pirate flag "won't be immediately obvious", and a joke
# glyph in the one control that says "unexpected language" undercuts it), zh-Hans to the PRC flag.
# A locale with no entry gets no marker: the ruling gives future locales "the correct or most
# recognisable flag" for the people who read them, which is a decision for the ticket that adds the
# locale, not a guess made here.
LOCALE_FLAGS: dict[str, str] = {SOURCE_LOCALE: "au", PSEUDO_LOCALE: "au", ZH_HANS_LOCALE: "cn"}


def locale_label(locale: str) -> str:
    """The name to show a person for a locale tag, falling back to the tag itself."""
    return LOCALE_LABELS.get(locale, locale)


def locale_options() -> tuple[tuple[str, str], ...]:
    """The selector's choices in supported order, as `(tag, label)` pairs."""
    return tuple((tag, locale_label(tag)) for tag in SUPPORTED_LOCALES)


# The browser-session choice (#353's follow-up, comment 10979): the language a visitor picked from the
# control in the page chrome, remembered for this browser only. It is deliberately *not* the account
# preference — that is `User.locale`, and it follows the person onto any machine — and it is not a
# signed value: a locale tag is a display choice, not a claim about who the caller is, and a plain tag
# is what lets the Profile page, the `?lang=` query and this cookie all speak the same vocabulary.
# #353's original design refused a cookie for the *account's* preference (two machines would read two
# languages, and clearing it would undo their choice); this cookie does not replace that, it covers the
# visitor who has no account to hold a choice on.
LOCALE_COOKIE = "lr_locale"
# A year, not a session: the choice is a preference, and a visitor who picks a language expects it to
# still be there tomorrow. It is also how an anonymous visitor's choice survives at all.
LOCALE_COOKIE_MAX_AGE = 365 * 24 * 60 * 60

# The plural rules a catalog may declare, and the only two the render honours. English and Pirate are
# two-form; Chinese and Japanese are one-form (#533's decision 1 for `zh-Hans`), and `ngettext` below
# selects by counting the forms the entry actually has, so a one-form catalog is served its single string
# for every count. Three and six forms — Russian, Arabic — are still refused at generation time
# (`scripts/locale/sync.check_plural_forms`), which is what keeps a language the render cannot honour a
# loud pipeline failure rather than copy that is subtly wrong.
TWO_FORM_PLURAL_RULE = "n != 1"
ONE_FORM_PLURAL_RULE = "nplurals=1; plural=0;"
SUPPORTED_PLURAL_COUNTS = (1, 2)

# Which locale the current render is answering. A context var because each ASGI request runs in its
# own copied context: `render()` sets it and the template reads it through the gettext callables
# installed by `install_jinja`, so two concurrent requests in different languages cannot see each
# other's locale.
current_locale: ContextVar[str] = ContextVar("buncha_ai_ui_locale", default=SOURCE_LOCALE)


@dataclass(frozen=True)
class Strings:
    """One locale's catalog, in the shape the render path wants.

    `singular` maps a message id to its translation; `plural` maps the singular id to **the forms that
    locale has**, which is two for English and Pirate and one for a language whose `Plural-Forms` header
    declares a single form (#539). Nothing here assumes the pair: `ngettext` picks a form by index and
    clamps to the forms the entry carries, so a one-form locale answers every count with its one string
    instead of reaching for a second one that was never written. `untranslated` is the ids this locale has
    not filled — the list behind `coverage`, and the exact work list a human translator gets from
    `msgfmt --statistics`. An obsolete entry is not a translation of anything that still renders, so it is
    dropped rather than kept as a stale string.
    """

    locale: str
    singular: dict[str, str]
    plural: dict[str, tuple[str, ...]]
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


def is_translated(message: Any) -> bool:
    """Whether one catalog entry carries text in **every form the render would ask it for**.

    One question, five askers: `load_catalog` and `coverage` here, and `scripts/locale/sync.py`'s
    identity filler and `scripts/locale/author.py`'s todo list and coverage check at authoring time. They
    each wrote their own `bool(message.string)`, and for the corpus's first plural site that shared
    test was wrong in the one direction that hides itself: Babel hands a message id nobody has
    translated yet the string `("", "")`, and **a tuple of two empty strings is truthy**. The entry
    then read as translated, `fill` left it alone as someone's settled work, `coverage` counted it and
    printed 100 %, and `ngettext` served whichever empty form the count selected — a hole punched in
    the middle of a sentence on a page whose metrics said nothing was left to do.

    So the test is on the forms, not on the container: a plural entry needs text in **both**, because
    `ngettext` picks a form by count and has no way to notice the chosen one is blank. `fuzzy` is
    here for the same reason the render ignores it — it is Babel's note that a person still has to
    confirm the guess. Whitespace counts as empty: `" "` is the same hole wearing a space.
    """
    if message.fuzzy:
        return False
    forms = message.string if isinstance(message.string, tuple) else (message.string,)
    return all(form and str(form).strip() for form in forms)


def _msgid_text(msgid: str | tuple[str, str]) -> str:
    """A catalog key's singular text — the string `gettext` is called with.

    Babel keys a plural entry as a `(singular, plural)` tuple, and the coverage report lists work left
    to do by what a translator reads: the singular form, once, rather than a tuple per message.
    """
    return msgid[0] if isinstance(msgid, tuple) else str(msgid)


def catalog_path(locale: str) -> Path:
    """Where one locale's catalog lives: `locale/<locale>/messages.po`."""
    return LOCALE_DIR / locale / CATALOG_FILENAME


# BCP 47 default subtags: the script a tag means when the reader named a language, or a region, but no
# script (#540's matcher rule, which is what makes `zh-CN` Simplified and `zh-TW` not). These are the CLDR
# default-script facts, written down rather than derived, and only for the languages this build splits by
# script — today Chinese, and only Chinese. A language that gains a second catalog has to appear here too:
# `normalize_locale` refuses to guess which of two catalogs a bare language tag means.
LANGUAGE_DEFAULT_SCRIPT: dict[str, str] = {"zh": "Hans"}
REGION_DEFAULT_SCRIPT: dict[str, str] = {"CN": "Hans", "SG": "Hans", "TW": "Hant", "HK": "Hant",
                                          "MO": "Hant"}


def _bcp47(tag: str) -> tuple[str, str, str, tuple[str, ...]]:
    """One locale tag as its BCP 47 parts: `(primary, script, region, rest)`.

    `zh-Hans-CN`, `zh_Hans_CN`, `ZH-hans-cn` and `zh-hans-CN` are the same tag spelled four ways, and the
    two spellings are not interchangeable where the product uses them: the hyphen is what `Accept-Language`,
    `?lang=`, the cookie and `<html lang>` carry, and the underscore is what Babel's `Locale.parse` accepts
    (#540). So the parts are read by **length** — four letters is a script, two is a region — and returned in
    canonical case, which is the only way `zh-hans`, `zh-HANS` and `zh_Hans` can be made to name the same
    catalog. A tag with no primary subtag has nothing to match on and comes back empty.
    """
    primary = script = region = ""
    rest: list[str] = []
    for part in [one for one in tag.strip().replace("_", "-").split("-") if one]:
        if not primary:
            primary = part.lower()
        elif len(part) == 4:
            script = part.title()
        elif len(part) == 2:
            region = part.upper()
        else:
            rest.append(part.upper())
    return primary, script, region, tuple(rest)


def babel_tag(locale: str) -> str:
    """The tag Babel will parse for a tag the product exposes (#540).

    `zh-Hans` is what a browser sends, what `?lang=` carries and what `<html lang>` has to state — a BCP 47
    tag, subtags separated by hyphens. Babel's `Locale.parse` wants the POSIX form, `zh_Hans`, and rejects
    the hyphen outright (`ValueError: expected only letters`), which is *not* the `UnknownLocaleError`
    `Catalog._set_locale` catches: `pir` survives because it is well-formed but unknown, and a script subtag
    after a hyphen is a malformed identifier. So the hyphen form crosses the network and the catalog
    filename, and the underscore form exists only here, at the four call sites that hand a locale to Babel.

    The parts are canonicalised on the way — `normalize_locale` lowercases what a caller sent, so `zh-hans`
    has to arrive at Babel as `zh_Hans` and not `zh_hans` — and a tag Babel has never heard of is still
    fine: that is `pir`'s path, and Babel falls back to its default plural rule.
    """
    primary, script, region, rest = _bcp47(locale)
    if not primary:
        return locale.strip()
    return "_".join([primary] + [one for one in (script, region, *rest) if one])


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
    # The forms of every plural site, keyed by the singular id, at whatever length the catalog declares: the
    # one-form plural locale #539 shipped writes one, and an entry whose second form is empty falls back to
    # the English `msgid_plural`, which is how a catalog reporting 100 % can still render English.
    plural: dict[str, tuple[str, ...]] = {}
    untranslated: list[str] = []
    rule = TWO_FORM_PLURAL_RULE
    if path.exists():
        with path.open("rb") as handle:
            catalog = read_po(handle, locale=babel_tag(locale))
        rule = catalog.plural_forms or TWO_FORM_PLURAL_RULE
        for message in catalog:
            if not message.id:
                continue
            if not is_translated(message):
                untranslated.append(_msgid_text(message.id))
                continue
            if isinstance(message.id, tuple):
                # A plural site. Babel hands a one-form locale's entry a 1-tuple (`("个模型",)`), not a bare
                # string, so the forms are read as whatever length the catalog has rather than assumed to be
                # two (#539). The bare-string branch is a two-form entry someone filled in one form only:
                # better than nothing, and `ngettext` clamps to it.
                forms = message.string if isinstance(message.string, tuple) else (message.string,)
                plural[message.id[0]] = tuple(str(form) for form in forms)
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


def _plural_index(count: int, forms: int = 2) -> int:
    """Which of a catalog's plural forms a count asks for.

    English and Pirate are two-form, so "one or not" is their rule and `forms` is 2. A one-form locale
    (#539) has one string for every count, and the clamp is what returns it: the answer is not "pick the
    second form and hope", it is that there is no second form. A catalog with three forms cannot reach this
    line — `scripts/locale/sync.check_plural_forms` refuses it at generation — and if one were hand-written
    anyway the clamp serves its first form rather than raising inside a page render.
    """
    index = 0 if count == 1 else 1
    return min(index, max(forms, 1) - 1)


def ngettext(singular: str, plural: str, count: int) -> str:
    """Plural form of a message, with the same fallback rule as `gettext`.

    `newstyle` gettext means a template can write `{% trans count=n %}1 server{% pluralize %}{{ count }}
    servers{% endtrans %}`; the id Babel extracts is the singular, so that is the lookup key.
    """
    locale = current_locale.get()
    if locale != SOURCE_LOCALE:
        entry = load_catalog(locale).plural.get(singular)
        if entry:
            return entry[_plural_index(count, len(entry))]
    return singular if _plural_index(count) == 0 else plural


def normalize_locale(value: Any) -> str | None:
    """A locale-ish value to a supported tag, or None when it names no catalog we have.

    Accepts the shapes a browser or a hand-written query string produces — `PIR`, `pir`, `pir-US`,
    `pir_US`, `zh-Hans`, `zh_Hans`, `ZH-HANS`, `zh-Hans-CN` — because the interesting question about
    `?lang=de-DE` is "do we have `de`", not "is the tag well-formed". Anything else is None, which callers
    turn into the fallback rather than a refusal.

    The script subtag is **kept**, because dropping it is what made a `zh-Hans` catalog unreachable: the
    old rule cut every tag down to its primary subtag, so a Chinese reader's `zh-Hans-CN` arrived asking for
    `zh`, and a `SUPPORTED_LOCALES` entry of `zh-Hans` could never be named by anything (#540). The matching
    rule #540 ruled, in the order it is applied:

    * A script the reader named is honoured, and a catalog that names no script answers for its language
      whatever script they named — `en` covers `en-Latn`, `pir` covers `pir-US`.
    * A language or region with no script is completed from the default-subtag tables above: `zh-CN` and a
      bare `zh` are Simplified, and `zh-TW`/`zh-HK` are Traditional, which today means **no catalog** — a
      繁體 reader gets English rather than being handed the Simplified copy they did not ask for. The day a
      `zh-Hant` catalog lands, the same rule resolves it with no change here.
    * Nothing is guessed between two catalogs of the same language: a language that splits by script has to
      say which one a bare tag means, in `LANGUAGE_DEFAULT_SCRIPT`.
    """
    if not isinstance(value, str):
        return None
    primary, script, region, _ = _bcp47(value)
    if not primary:
        return None
    matches = [one for one in SUPPORTED_LOCALES if _bcp47(one)[0] == primary]
    if not matches:
        return None
    if not script and any(_bcp47(one)[1] for one in matches):
        script = REGION_DEFAULT_SCRIPT.get(region) or LANGUAGE_DEFAULT_SCRIPT.get(primary) or ""
    for one in matches:
        candidate_script = _bcp47(one)[1]
        if not candidate_script or candidate_script == script:
            return one
    return None


def detect_locale(header: Any) -> str | None:
    """The best language the browser advertises that this build can actually speak (#353 follow-up).

    `Accept-Language` arrives as an ordered, weighted list (`de-DE,de;q=0.9,en-US;q=0.8`), and the
    honest question is not "what does the browser want" but "what does the browser want *that we
    have*". Matching is therefore against `SUPPORTED_LOCALES` — the same vocabulary `ui_locale`
    validates against and `sync.py` reports coverage for — so a browser asking only for Chinese on a
    build with no Chinese catalog contributes nothing rather than producing a page that is secretly
    English with a `lang` attribute to match.

    Weights are respected: a `q=0.5` Pirate request beats a bare `en` only if nothing with a higher
    weight is one we ship. A missing, empty or malformed header is `None`, which the caller reads as
    "the browser said nothing", and `*` is skipped for the same reason — a wildcard is the absence of
    a preference, not a preference for English.
    """
    if not isinstance(header, str) or not header.strip():
        return None
    best: str | None = None
    best_weight = -1.0
    for part in header.split(","):
        tag, _, parameters = part.strip().partition(";")
        weight = 1.0
        if parameters:
            quality = parameters.partition("q=")[2].strip()
            try:
                weight = float(quality)
            except ValueError:
                continue  # a malformed weight is this entry saying nothing, not the whole header
        if weight <= 0 or tag.strip().lower() == "*":
            continue
        locale = normalize_locale(tag)
        if locale is not None and weight > best_weight:
            best, best_weight = locale, weight
    return best


# The chain's rungs, named. A page that resolved a language without anybody asking should say so —
# the chrome control uses this to show "Automatic" as the current setting rather than pretending the
# viewer picked English.
LOCALE_SOURCES: tuple[str, ...] = ("query", "account", "cookie", "browser", "default", "fallback")
# The rungs that are a person's own decision, so the language control can mark a named language as
# their choice and "Automatic" as not. `browser` and `default` are deliberately absent: a header the
# visitor never set and an operator's default are not choices the viewer can be shown as having made.
EXPLICIT_LOCALE_SOURCES: tuple[str, ...] = ("query", "account", "cookie")


def _locale_candidates(request: Any = None, user: Any = None,
                       default: Any = None) -> list[tuple[str, Any]]:
    """The chain in order, as `(rung, value)` pairs, before any of it is normalized.

    One list is what keeps `resolve_locale` and `locale_source` from drifting: the order is stated
    once, here, and both of them read it. Values are passed through un-normalized because the caller
    has to say *which* candidate answered, not only that one did.
    """
    candidates: list[tuple[str, Any]] = []
    if request is not None:
        candidates.append(("query", request.query_params.get("lang")))
    candidates.append(("account", getattr(user, "locale", None)))
    if request is not None:
        candidates.append(("cookie", request.cookies.get(LOCALE_COOKIE)))
        candidates.append(("browser", detect_locale(request.headers.get("accept-language"))))
    candidates.append(("default", default))
    return candidates


def locale_source(request: Any = None, user: Any = None,
                  default: Any = None) -> tuple[str, str]:
    """The locale to render *and* the rung of the chain that decided it.

    The second half exists for the language control in the page chrome (#353's follow-up): a page
    whose language came from a browser header or a deployment default has to offer "Automatic" as
    what is currently in force, because marking English as selected would tell the viewer they had
    chosen English when nobody had. `resolve_locale` is the same walk with that detail discarded.
    """
    for name, candidate in _locale_candidates(request, user, default):
        locale = normalize_locale(candidate)
        if locale is not None:
            return locale, name
    return SOURCE_LOCALE, "fallback"


def resolve_locale(request: Any = None, user: Any = None, default: Any = None) -> str:
    """The locale this request should render, checked in one order (#353 §3, widened by comment 10979).

    `?lang=` wins because it is the viewer asking *this page* right now; then the account's stored
    preference, which is what they set on the Profile page and follows them onto any machine; then the
    session cookie, which is the same person asking *this browser* and is how a visitor with no
    account keeps their choice; then what the browser advertises, which is a guess nobody made; then
    `ui_locale`, the operator's default for everyone; then the source locale. Each candidate is
    normalized, so an unknown value moves to the next one instead of ending the chain — an unknown
    locale falls back to English rather than failing the request.

    The order is a rule, not a detail: a choice somebody made outranks a fact about the machine they
    are sitting at, and an account's preference outranks a cookie because a cookie left by an earlier
    anonymous visit in this browser must not silence the preference the person later set on their
    account. Detection sits above the deployment default because that default is the thing an
    autodetect was asked to replace for people who never chose, and below both explicit choices
    because a pick should not be undone by a browser header.

    `user` and `request` are deliberately untyped-ish (`Any`): this is called from the render seam
    with whatever the route has, and an anonymous visitor simply has `user=None` and no cookie.
    """
    return locale_source(request, user, default)[0]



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


_NON_LATIN_SCRIPT = re.compile(r"[^\x00-\x7f]")


def answers_in_other_script(answers: Iterable[str]) -> bool:
    """Whether a set of catalog answers is written in a script other than Latin (#546, #533 decision 2).

    The question "why is this English still on the page" has no answer for a locale that answers in Latin,
    so the rule reads the **script of the answers** rather than a name somebody has to add to a list: a
    language joins the enforced set the day its catalog starts answering in Han, and `pir` is exempt
    because Pirate answers in Latin. Majority rather than any, so one Latin term a locale is ruled to keep
    (a model id, `tok/s`) inside an otherwise Han catalog does not flip the answer.
    """
    filled = [one for one in answers if one.strip()]
    if not filled:
        return False
    other = sum(1 for one in filled if _NON_LATIN_SCRIPT.search(one))
    return other * 2 > len(filled)


def catalog_answers_in_other_script(locale: str) -> bool:
    """`answers_in_other_script`, over the answers one locale's catalog actually holds."""
    strings = load_catalog(locale)
    answers = list(strings.singular.values())
    answers.extend(form for forms in strings.plural.values() for form in forms)
    return answers_in_other_script(answers)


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
        catalog = read_po(handle, locale=babel_tag(locale))
    total = 0
    translated = 0
    untranslated: list[str] = []
    for message in catalog:
        if not message.id:
            continue
        total += 1
        if not is_translated(message):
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
