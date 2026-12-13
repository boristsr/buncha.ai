"""The catalog pipeline in one command (#353): extract → merge → report.

`uv run python -m scripts.locale.sync` is the merge half of the workflow:

1. **Extract** with Babel and `babel.cfg`, writing `locale/messages.pot`. Message ids come from the
   corpus, never from a list someone keeps by hand — that is what makes "did we miss a string" a
   question the pipeline answers instead of a guess.
2. **Merge** the pot into each locale's `messages.po`. Babel's `Catalog.update` keeps a locale's
   existing translations, records a changed message id as `previous msgid` so a re-worded English
   string keeps its translation, and moves an id that no longer renders into the catalog's obsolete
   set rather than deleting the translator's work.
3. **Report** coverage per locale, the number `docs/development.md` quotes and the tests pin, the
   entries that came out identical to the English they were translated from, and the entries this run
   would take translation **away** from.
4. **Refuse** rather than do the last of those. A run that would replace a non-empty `msgstr` with a
   shorter or empty one writes nothing at all and names the entries; `--allow-loss` confirms that the
   re-authoring was wanted, and the run then writes and still prints `N entries lost translation`
   (#647 — the damage was a merge that shortened two shipped sentences and reported a healthy
   percentage while it did it).

Writing the translations is not here. A person's catalog is written by a person, and a machine-authored
one — any locale with a style brief in `scripts/locale/briefs.py` — by `scripts/locale/author.py`,
which asks a Gemma and checks every answer (#498). `sync` merges new ids into such a catalog, leaves
them blank, and tells you which command fills them: keeping the write in one place is what makes a
catalog's diff reviewable, and it is why a run of the merge never depends on an endpoint being up.

A locale in `i18n.SUPPORTED_LOCALES` with no directory is created here, untranslated: a language
starts at 0 % and rises as its translator works, and the same report says what is left.

Extraction is not part of a build or a request. Nothing in the router imports this file.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path

from babel.messages.catalog import Catalog, Message
from babel.messages.pofile import read_po, write_po

from buncha_ai import i18n

from . import briefs
from . import extract as extract_mod

# #789: the header's creation date is a **constant**, not a clock.
#
# Babel writes `POT-Creation-Date` from `catalog.creation_date`, and `catalog.update(template)` copies
# the freshly extracted template's header, so every run used to restamp all three catalogs — and a
# merge copies whichever branch's value it sees, so the field still bounced between branches even after
# #773 stopped the sync from moving it. A value two branches cannot agree on is a conflict with no
# content in it, in three files, on every rebase, and a rebase-on-merge that refuses on it cannot say
# whether the author has a re-sync to do or two changes genuinely in each other's way.
#
# The epoch is the conventional "no timestamp": it does not claim a date, cannot go stale, and is the
# same bytes in every branch, every merge and every clone. A catalog's real age is in git, which is
# the only place it was ever trustworthy anyway.
CATALOG_CREATION_DATE = datetime(1970, 1, 1, tzinfo=UTC)


def _fill_identity(catalog: Catalog, *, reauthor: bool = False) -> int:
    """Give the source locale the msgid as its own `msgstr` — English translated as English.

    The render does not read this catalog (`i18n.gettext` returns the id for the source locale), so
    its purpose is to be the record of the corpus at 100 %: it is what a translator diffs against, and
    what makes `en`'s coverage number a measurement rather than a claim. An entry a person settled
    (a `msgstr` with no `fuzzy` flag) is left as it is; a fuzzy one is Babel's guess about a re-worded
    English string, and here the translation *is* the id, so regenerating it cannot be wrong.
    `reauthor` asks for the same rewrite everywhere — which for this locale is a no-op by definition,
    and is why it takes the flag and ignores the distinction.
    """
    filled = 0
    for message in catalog:
        if not message.id or (i18n.is_translated(message) and not reauthor):
            continue
        message.flags.discard("fuzzy")
        message.string = message.id
        filled += 1
    return filled


# What fills an entry that has no translation yet. Only the source locale is filled here, and it is
# filled with itself: English translated as English, so `locale/en/messages.po` can be the record of the
# corpus at 100 %.
#
# Every other locale is written elsewhere. A machine-authored one — any locale with a brief in
# `briefs.py` — is written by `scripts/locale/author.py`, and a locale with no brief is a person's, whom
# the sync serves new ids as blanks. Neither is filled here, and the reason is not tidiness: a merge that
# called a model would make `sync`, and the tests that run it, depend on an endpoint being up, and it
# would put two writers on one file. #498 replaced the third entry this map used to hold — a
# word-substitution generator that could only ever produce Pirate, and which a real language could not
# reuse for any part of its work.
_FILLERS = {
    i18n.SOURCE_LOCALE: _fill_identity,
}


def _pot_copy(pot: Catalog) -> Catalog:
    """A copy of the pot whose `Message` objects the sync is allowed to write into.

    `Catalog.update` inserts a message the catalog has never seen **by reference**, so filling one
    locale's catalog mutates the template's own messages — and the next locale would then start with
    strings it never earned. That is how Pirate ended up holding English copy: `en` is filled first,
    and `pir` was updated from the same objects. Each locale gets its own copy instead.
    """
    copy = Catalog(project=pot.project, version=pot.version,
                   msgid_bugs_address=pot.msgid_bugs_address)
    for message in pot:
        if message.id:
            copy[message.id] = message.clone()
    return copy


def _load_or_create(locale: str, pot: Catalog) -> Catalog:
    """Read a locale's catalog and merge this pot into it, or start it empty against the pot."""
    path = i18n.catalog_path(locale)
    template = _pot_copy(pot)
    if path.exists():
        with path.open("rb") as handle:
            catalog = read_po(handle, locale=i18n.babel_tag(locale))
        catalog.update(template)
    else:
        catalog = Catalog(locale=i18n.babel_tag(locale), project=pot.project, version=pot.version,
                          msgid_bugs_address=pot.msgid_bugs_address)
        catalog.update(template)
    # #773 kept the date the file already carried, which stopped the sync restamping it but not a
    # merge carrying a different branch's value. #789 writes a constant instead — set for a new
    # catalog as well, so the very first file is already the shape every later one agrees on — and
    # the header cannot conflict or claim a date nobody measured.
    catalog.creation_date = CATALOG_CREATION_DATE
    brief = briefs.brief_for(locale)
    if brief is not None:
        # Owned by the brief, on every run whether the file existed or not: the header is where the file
        # says who authors it, and a header pointing at a generator that no longer exists is a licence to
        # hand-edit something the next run overwrites. `author.py` sets the same text, so the two writers
        # agree.
        catalog.header_comment = brief.header_comment
    elif locale == i18n.SOURCE_LOCALE and not path.exists():
        # English's header is authored once and never re-derived — it does not claim who owns the file,
        # because the file is the corpus. A machine-authored locale's header *is* that claim, so it has
        # to be rewritten each run rather than kept from whenever the file happened to be created.
        catalog.header_comment = (
            "# English (en) — the source language: every msgstr is the msgid (#353).\n"
            "# Generated by scripts/locale/sync.py; the page renders the msgid itself, so this\n"
            "# catalog is the record of the corpus that other languages are translated from."
        )
    return catalog


def check_plural_forms(catalog: Catalog, path: Path) -> None:
    """Refuse a catalog whose plural rule the render cannot honour.

    Two rules are honourable: **one form**, which is what a language like Chinese declares
    (`nplurals=1; plural=0;` — #533's decision 1, and the reason a `zh-Hans` catalog is written at all),
    and **two forms**, English's "one or not". `i18n.ngettext` picks a form by counting the forms the entry
    carries, so both of those are answered correctly without a table of expressions.

    Three and six forms — Russian, Arabic — stay refused, as #353 scoped them to their own ticket. The
    count is read from the catalog's own `Plural-Forms` header rather than inferred from its locale tag,
    because that header is what a hand edit would change and what `msgfmt` reads: a locale Babel has never
    heard of (`pir`) reports Babel's default two forms, which is the rule its catalog actually follows.
    """
    forms = catalog.num_plurals
    if forms not in i18n.SUPPORTED_PLURAL_COUNTS:
        raise SystemExit(
            f"{path}: declares `{catalog.plural_forms}`, but the render supports one form "
            f"(`{i18n.ONE_FORM_PLURAL_RULE}`) or two (`nplurals=2; plural={i18n.TWO_FORM_PLURAL_RULE};`). "
            f"Give this locale its own plural-forms work before committing its catalog."
        )


def silently_english(catalog: Catalog, *, name_ids: Iterable[str] = ()) -> tuple[str, ...]:
    """The translated entries that read exactly like the English they were translated from.

    A complete catalog that renders English is the exact thing a machine-authored locale exists to make
    impossible (#388), and the failure is easy to produce by accident: a model answering the English
    because the sentence had nothing to flavour, a copy-through on merge, a person settling an entry by
    pasting the id. So the list has to be empty for the run to write, and it is checked against the
    catalog as it will be committed rather than as the writer remembers it.

    ``name_ids`` is the brief's permission for the opposite case, and it has to reach this check or the two
    rules contradict each other (#559): `Brief.name_ids` says `OpenAI /v1`, `Anthropic Messages` and
    `%(seconds)ss` are *names*, answered with the bare English because the page must print what a reader
    types back; `author.py` writes them that way on purpose, and the author's own checks refuse anything
    **added** to them. A check that only asks "is the string equal to the id" therefore refuses the shipped
    Pirate catalog — the author's correct answer, three entries, and a `sync` that will not write the file
    it is merging. The exemption is the brief's own list rather than a hard-coded triple, so a locale that
    names no ids is exempt from nothing.
    """
    named = set(name_ids)
    silent: list[str] = []
    for message in catalog:
        if not message.id or not i18n.is_translated(message):
            continue
        head = message.id[0] if isinstance(message.id, tuple) else message.id
        if head in named:
            continue
        if isinstance(message.id, tuple):
            forms = message.string if isinstance(message.string, tuple) else (message.string,)
            if all(form == source for form, source in zip(forms, message.id, strict=False)):
                silent.append(head)
        elif message.string == message.id:
            silent.append(str(message.id))
    return tuple(sorted(silent))


def forms_of(message: Message) -> tuple[str, ...]:
    """The strings one entry answers with, one per plural form, blanks kept as blanks."""
    value = message.string
    if isinstance(value, (tuple, list)):
        return tuple("" if form is None else str(form) for form in value)
    return ("" if value is None else str(value),)


def _by_key(catalog: Catalog) -> dict[tuple[str, str | None], Message]:
    """A catalog's entries keyed by what a translation is keyed by: its id text and its context.

    A plural pair keys on its singular form, which is what a report can name and what `read_po` reads
    back; the entry itself is kept, so a caller that has to act on one — put its text back, ask whether
    it was ever served — does not have to look it up twice.
    """
    entries: dict[tuple[str, str | None], Message] = {}
    for message in catalog:
        if message.id:
            entries[(_msgid(message.id), message.context)] = message
    return entries


def _answers(catalog: Catalog) -> dict[tuple[str, str | None], tuple[str, ...]]:
    """Every entry's answer in a catalog."""
    return {key: forms_of(message) for key, message in _by_key(catalog).items()}


def shortened(was: Sequence[str], now: Sequence[str]) -> str | None:
    """Why one entry's `now` forms say **less** than its `was` forms, or None when they do not.

    The one rule behind #647, shared by the two tools that can take translation away. Two shapes count,
    and both were measured in the ticket: an entry whose non-empty `msgstr` becomes **empty**, and one
    that becomes **shorter** — which is how a 4-clause residency note came back from a run as a 2-clause
    one in `pir` and `zh-Hans` with nothing but a healthy coverage percentage beside it. Length is the
    test rather than "is this the same sentence", because the loss this guards is a rewrite that dropped
    clauses: what it leaves behind is a well-formed shorter translation, and no equality check against
    the English can see it.

    Counted per plural form: a pair that keeps its singular and empties its plural is a hole in a
    sentence, not a shorter answer. Returns the wording a report prints, naming the form.
    """
    for index, (before_form, after_form) in enumerate(
            zip_longest(was, now, fillvalue="")):
        if not before_form or after_form == before_form:
            continue
        if not after_form:
            return f"form {index} lost its translation"
        if len(after_form) < len(before_form):
            return f"form {index} shrank {len(before_form)} → {len(after_form)} characters"
    return None


def translation_loss(before: Catalog, after: Catalog) -> tuple[tuple[str, str], ...]:
    """Every entry in a catalog that answered with text in `before` and answers with **less** now.

    One question, one function: `sync` refuses a merge on this, and `scripts/locale/author.py` guards
    each of its own writes with the per-entry `shortened` beside it, so the two tools cannot answer
    "did this run take translation away?" differently (#647's ruling).

    An id `after` no longer carries is **not** a loss and is not reported here: Babel moves it to the
    catalog's obsolete set with its text, and `_check`'s drift report is where "the English stopped
    rendering" belongs. A translation that stays the same length but reorders words is not a loss
    either — a rewrite that keeps everything is what re-authoring is for.

    Sorted by the name a person would search the catalog for: a plural id is named by its singular form.
    """
    now = _answers(after)
    return tuple(sorted(
        (msgid, detail)
        for (msgid, context), was in _answers(before).items()
        if (is_now := now.get((msgid, context))) is not None
        if (detail := shortened(was, is_now)) is not None
    ))


def awaiting_confirmation(before: Catalog, after: Catalog) -> tuple[str, ...]:
    """Entries that were served before this run and are `fuzzy` now, so the render stops serving them.

    The other half of what #647 measured. Flagging one is **correct** — Babel is saying "the English
    moved under this translation" — and refusing a sync for it would make every re-worded sentence an
    error, so this is reported rather than gated. It is reported at all because the flag is silent in
    the coverage number it does not change and loud in the page it turns back to English.
    """
    served = {key: i18n.is_translated(message) for key, message in _by_key(before).items()}
    return tuple(sorted(
        _msgid(message.id)
        for message in after if message.id and "fuzzy" in message.flags
        and served.get((_msgid(message.id), message.context))
    ))


def _read_catalog(locale: str) -> Catalog | None:
    """A locale's catalog as it sits on disk, or None when the locale has no file yet."""
    path = i18n.catalog_path(locale)
    if not path.exists():
        return None
    with path.open("rb") as handle:
        return read_po(handle, locale=i18n.babel_tag(locale))


def _loss_report(losses: dict[str, tuple[tuple[str, str], ...]], *, confirmed: bool) -> list[str]:
    """The lines that name what a run took away, one per locale, clipped to what fits a terminal."""
    lines: list[str] = []
    for locale in sorted(losses):
        lost = losses[locale]
        lines.append(
            f"  loss   {locale}: {len(lost)} {'entry' if len(lost) == 1 else 'entries'} lost "
            f"translation" + (" — confirmed with --allow-loss" if confirmed else "")
        )
        for msgid, detail in lost[:5]:
            shown = msgid if len(msgid) <= 70 else msgid[:67] + "…"
            lines.append(f"         {shown!r}: {detail}")
        if len(lost) > 5:
            lines.append(f"         … and {len(lost) - 5} more")
    return lines


def sync(
    *,
    write: bool = True,
    quiet: bool = False,
    reauthor: bool = False,
    allow_loss: bool = False,
) -> dict[str, i18n.Coverage]:
    """Run the pipeline and return each supported locale's coverage afterwards.

    `reauthor` passes through to the fillers, which after #498 means the source locale — where it is a
    no-op by definition, since an entry's translation *is* its id. Re-authoring a catalog whose author is
    a model is `scripts/locale/author.py --reauthor`, which is the command that can change a flavour; a
    merge never rewrites anybody's finished sentence.

    `allow_loss` confirms that this run is **allowed to take translation away** (#647). Without it a run
    that would replace a non-empty `msgstr` with a shorter or empty one writes nothing at all and names
    the entries, because the damage this project actually took was a sync that shortened two shipped
    sentences and reported a healthy percentage. With it the run writes and still prints
    `N entries lost translation` — a person who confirmed the re-authoring is the reader who wants to
    know what it did.
    """
    pot = extract_mod.extract()
    if write:
        i18n.LOCALE_DIR.mkdir(parents=True, exist_ok=True)
        with (i18n.LOCALE_DIR / extract_mod.POT_NAME).open("wb") as handle:
            write_po(handle, pot, width=78)
    if not quiet:
        print(f"extract  {len(list(pot)) - 1} message ids "
              f"from {extract_mod.sources_label()} → {i18n.LOCALE_DIR / extract_mod.POT_NAME}")

    coverages: dict[str, i18n.Coverage] = {}
    staged: list[tuple[str, Catalog, int]] = []
    losses: dict[str, tuple[tuple[str, str], ...]] = {}
    fuzzied: dict[str, tuple[str, ...]] = {}
    for locale in i18n.SUPPORTED_LOCALES:
        # Read once more, before anything is written to it: the guard compares the file a person
        # committed with what this run would replace it with, and a merged object cannot tell you
        # what it started from.
        on_disk = _read_catalog(locale)
        catalog = _load_or_create(locale, pot)
        check_plural_forms(catalog, i18n.catalog_path(locale))
        filler = _FILLERS.get(locale)
        filled = filler(catalog, reauthor=reauthor) if filler else 0
        if filler:
            # The header entry carries the catalog's own fuzzy bit (`msginit` leaves it set until a
            # translator writes the header), and a fuzzy header on a catalog that reports 100 % is
            # the confusing combination `msgfmt` complains about. A locale this sync fills has
            # nothing left awaiting confirmation.
            catalog.fuzzy = False
        brief = briefs.brief_for(locale)
        if brief is not None:
            silent = silently_english(catalog, name_ids=brief.name_ids)
            if silent:
                raise SystemExit(
                    f"{i18n.catalog_path(locale)}: {len(silent)} entries would render English in a "
                    f"catalog that claims to be translated: {silent[:5]}.\n"
                    f"{locale} is authored by scripts/locale/author.py (--locale {locale}"
                    + (" --only <text>" if len(silent) < 10 else "")
                    + "); it translates these from the id and refuses to write one it "
                    "cannot tell apart from the English."
                )
        if on_disk is not None:
            lost = translation_loss(on_disk, catalog)
            if lost:
                losses[locale] = lost
            held_back = awaiting_confirmation(on_disk, catalog)
            if held_back:
                fuzzied[locale] = held_back
        staged.append((locale, catalog, filled))

    # Refuse before writing any catalog: a run that stops halfway leaves a tree where one locale has
    # the new ids and another kept a sentence someone else wrote, which is the state nobody would
    # choose and nobody would notice until a page mixed the two.
    if losses and not allow_loss:
        raise SystemExit("\n".join([
            "refusing to write: this merge would take translation away from a non-empty entry "
            "(#647), and the run that did that before reported a healthy percentage while it happened.",
            *_loss_report(losses, confirmed=False),
            "",
            "If the entries were meant to be re-authored, re-run with --allow-loss — the run then "
            "writes and still reports what it took.",
            "If they were not, the merge is wrong: fix the msgid, or re-author the locale with "
            "uv run python -m scripts.locale.author --locale <locale>.",
        ]))

    for locale, catalog, filled in staged:
        if write:
            path = i18n.catalog_path(locale)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as handle:
                write_po(handle, catalog, width=78)
        # Coverage is read back from the file rather than from the object: the guard that matters is
        # the one a test can run against what was actually committed.
        i18n.reset_catalog_cache()
        coverages[locale] = i18n.coverage(locale)
        if not quiet:
            coverage = coverages[locale]
            print(f"{locale:>4}   {coverage.translated}/{coverage.total} "
                  f"({coverage.percent:.0f} %)"
                  + (f", {filled} filled" if filled else ""))
            if coverage.untranslated:
                for msgid in coverage.untranslated[:5]:
                    print(f"       untranslated: {msgid!r}")
                if len(coverage.untranslated) > 5:
                    print(f"       … and {len(coverage.untranslated) - 5} more")
                if briefs.brief_for(locale) is not None:
                    print(f"       fill them with: uv run python -m scripts.locale.author "
                          f"--locale {locale}")
    if not quiet:
        for line in _loss_report(losses, confirmed=allow_loss):
            print(line)
        for locale in sorted(fuzzied):
            held_back = fuzzied[locale]
            print(f"  fuzzy  {locale}: {len(held_back)} entries the page stops translating until "
                  f"someone confirms them — {held_back[0]!r}"
                  + (f" (+{len(held_back) - 1} more)" if len(held_back) > 1 else ""))
    return coverages


def _known(locale: str) -> set[str]:
    """Every message id a locale's catalog holds, translated or not — obsolete ones excluded."""
    path = i18n.catalog_path(locale)
    if not path.exists():
        return set()
    with path.open("rb") as handle:
        catalog = read_po(handle, locale=i18n.babel_tag(locale))
    return {_msgid(msg.id) for msg in catalog if msg.id}


def _msgid(msgid: object) -> str:
    """A message id as text: a plural pair keys on its singular form, which is what a catalog is keyed by.

    Typed on what Babel hands rather than on the two shapes this file cares about — its `Message.id` is
    `str | tuple[str, ...] | list[str]`, and naming a narrower type here only moved the complaint to
    every caller.
    """
    if isinstance(msgid, tuple):
        return str(msgid[0])
    return str(msgid)


def _check() -> int:
    """Report coverage, and say so when a catalog has drifted from the corpus.

    Both directions, because each one is a different lie: an extracted id a catalog has never heard of
    means a string was added that no locale author was told about, and an entry a catalog holds that
    extraction no longer produces means the English source moved and the catalogs were not re-merged.
    """
    fresh = {_msgid(msg.id) for msg in extract_mod.extract() if msg.id}
    drift: list[str] = []
    for locale in i18n.SUPPORTED_LOCALES:
        coverage = i18n.coverage(locale)
        print(f"{locale:>4}   {coverage.translated}/{coverage.total} ({coverage.percent:.0f} %)")
        known = _known(locale)
        never_seen = sorted(fresh - known)
        stale = sorted(known - fresh)
        if never_seen:
            drift.append(f"{locale}: {len(never_seen)} extracted ids absent from its catalog, "
                         f"e.g. {never_seen[:3]}")
        if stale:
            drift.append(f"{locale}: {len(stale)} entries no longer extracted, e.g. {stale[:3]} "
                         f"— re-run the sync so they are marked obsolete")
    for line in drift:
        print(f"drift   {line}", file=sys.stderr)
    return 1 if drift else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.locale.sync",
        description="Extract UI messages and refresh every locale catalog (#353).",
    )
    parser.add_argument("--check", action="store_true",
                        help="report coverage and catalog drift without writing anything")
    parser.add_argument("--reauthor", action="store_true",
                        help="rewrite every entry from the English message id, not only the ones "
                             "nobody has settled — for a catalog the generator owns end to end (#388)")
    parser.add_argument("--allow-loss", action="store_true",
                        help="confirm that this run may replace a non-empty translation with a shorter "
                             "or empty one; without it such a run writes nothing and names the entries, "
                             "and with it the run still reports what it took (#647)")
    args = parser.parse_args(argv)
    if args.check:
        return _check()
    sync(reauthor=args.reauthor, allow_loss=args.allow_loss)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
