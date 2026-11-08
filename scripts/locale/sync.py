"""The catalog pipeline in one command (#353): extract → merge → fill → report.

`uv run python -m scripts.locale.sync` is the whole workflow:

1. **Extract** with Babel and `babel.cfg`, writing `locale/messages.pot`. Message ids come from the
   corpus, never from a list someone keeps by hand — that is what makes "did we miss a string" a
   question the pipeline answers instead of a guess.
2. **Merge** the pot into each locale's `messages.po`. Babel's `Catalog.update` keeps a locale's
   existing translations, records a changed message id as `previous msgid` so a re-worded English
   string keeps its translation, and moves an id that no longer renders into the catalog's obsolete
   set rather than deleting the translator's work.
3. **Fill** what the locale's author produces. `en` gets the identity — the msgid *is* the English
   text — and `pir` gets `scripts/locale/gen_pirate.py`. Both leave a settled entry (a `msgstr` with
   no `fuzzy` flag) alone, so a human's finished translation survives a re-run, and both regenerate a
   fuzzy one, which is Babel's guess about a changed English string rather than anyone's work.
   `--reauthor` asks for every entry instead, which is the switch for a catalog whose author is a
   generator: it is what lets a change of flavour reach the committed file rather than only the strings
   added after it (#388).
4. **Report** coverage per locale, the number `docs/development.md` quotes and the tests pin.

A locale in `i18n.SUPPORTED_LOCALES` with no directory is created here, untranslated: a language
starts at 0 % and rises as its translator works, and the same report says what is left.

Extraction is not part of a build or a request. Nothing in the router imports this file.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po

from llm_router import i18n

from . import extract as extract_mod
from . import gen_pirate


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
        if not message.id or (message.string and not message.fuzzy and not reauthor):
            continue
        message.flags.discard("fuzzy")
        message.string = message.id
        filled += 1
    return filled


# Each locale's catalog author: what fills an entry that has no translation yet. A locale absent from
# this map is maintained by a person, so the sync merges new ids and leaves them empty for them to
# write — which is how Chinese arrives in this repo without this file knowing anything about it.
_FILLERS = {
    i18n.SOURCE_LOCALE: _fill_identity,
    i18n.PSEUDO_LOCALE: gen_pirate.fill,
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
            catalog = read_po(handle, locale=locale)
        catalog.update(template)
        return catalog
    catalog = Catalog(locale=locale, project=pot.project, version=pot.version,
                      msgid_bugs_address=pot.msgid_bugs_address)
    catalog.update(template)
    if locale == i18n.PSEUDO_LOCALE:
        catalog.header_comment = "\n".join(gen_pirate.header_comments())
    elif locale == i18n.SOURCE_LOCALE:
        catalog.header_comment = (
            "# English (en) — the source language: every msgstr is the msgid (#353).\n"
            "# Generated by scripts/locale/sync.py; the page renders the msgid itself, so this\n"
            "# catalog is the record of the corpus that other languages are translated from."
        )
    return catalog


def check_plural_forms(catalog: Catalog, path: Path) -> None:
    """Refuse a catalog whose plural rule the render cannot honour.

    `i18n.ngettext` selects "one" or "other", which is English's rule and Pirate's. A language with
    three forms — Russian, Arabic — needs the header's expression parsed, and that is a decision for
    its own ticket (#353 names it as out of scope). Discovering it here, when the catalog is written,
    is much better than discovering it as wrong copy on a page.
    """
    rule = (catalog.plural_forms or "").strip()
    if rule and "nplurals=2" not in rule:
        raise SystemExit(
            f"{path}: declares `{rule}`, but the render supports only the two-form rule "
            f"`{i18n.TWO_FORM_PLURAL_RULE}`. Give this locale its own plural-forms work before "
            f"committing its catalog."
        )


def sync(*, write: bool = True, quiet: bool = False, reauthor: bool = False) -> dict[str, i18n.Coverage]:
    """Run the pipeline and return each supported locale's coverage afterwards.

    `reauthor` passes through to every locale's catalog author: rewrite every entry from the English
    message id, rather than only the ones nobody has settled. It exists for a catalog whose author *is*
    the generator — see `gen_pirate.fill` — because otherwise a change to the flavour can never reach
    the committed file (#388).
    """
    pot = extract_mod.extract()
    if write:
        i18n.LOCALE_DIR.mkdir(parents=True, exist_ok=True)
        with (i18n.LOCALE_DIR / extract_mod.POT_NAME).open("wb") as handle:
            write_po(handle, pot, width=78)
    if not quiet:
        print(f"extract  {len(list(pot)) - 1} message ids "
              f"from {extract_mod.TEMPLATE_GLOB} → {i18n.LOCALE_DIR / extract_mod.POT_NAME}")

    coverages: dict[str, i18n.Coverage] = {}
    for locale in i18n.SUPPORTED_LOCALES:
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
        if locale == i18n.PSEUDO_LOCALE:
            # A generated locale is only evidence of a working pipeline if its entries are actually
            # translations, so **nothing** may come out identical to its message id (#388). It used to
            # be allowed on the ids `KEEP_ENGLISH` names, and that allowance is how every tile on the
            # maintainer's dashboard rendered English inside a catalog reporting 100 %: the list bought
            # a copy-through, and a copy-through is not a translation. Those ids now keep their English
            # word *inside a decoration*, so refusing everything identical catches a group that lost
            # its decoration style as well as a string nobody gave a rule.
            silent = gen_pirate.unhandled(catalog)
            if silent:
                raise SystemExit(
                    f"{i18n.catalog_path(locale)}: {len(silent)} entries would render English in a "
                    f"catalog that claims to be translated: {silent[:5]}.\n"
                    f"Give them a rule in scripts/locale/gen_pirate.py, or name them in one of its "
                    f"groups — which decorates the English word, never copies it through. "
                    f"If the file is stale from an earlier rule set, re-run with --reauthor."
                )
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
    return coverages


def _known(locale: str) -> set[str]:
    """Every message id a locale's catalog holds, translated or not — obsolete ones excluded."""
    path = i18n.catalog_path(locale)
    if not path.exists():
        return set()
    with path.open("rb") as handle:
        catalog = read_po(handle, locale=locale)
    return {_msgid(msg.id) for msg in catalog if msg.id}


def _msgid(msgid: str | tuple[str, str]) -> str:
    return msgid[0] if isinstance(msgid, tuple) else str(msgid)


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
    args = parser.parse_args(argv)
    if args.check:
        return _check()
    sync(reauthor=args.reauthor)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
