"""The ruled bilingual terminology guide, as data (#538).

`docs/terminology.md` is the one place a non-English word is decided. This module reads it and answers the
two questions an agent has, in each direction:

* **writing** — `to_target("pin")` → ``固定``: what word to use, and which words are forbidden.
* **logging** — `to_english("会话保持")` → ``pin``: what this project calls the thing a Chinese reporter
  describes, so a translated issue names the object the code and the UI already name.

It also renders the glossary block the author prompt embeds (`glossary_block`), so the guide and the model
answering for a locale cannot drift apart — the reason #533's pilot wrote 驻留地 for an abstract noun was
that no machine-readable ruling existed to contradict it.

`python -m scripts.locale.terminology --print zh-Hans` gives an agent the same table without reading the
prose around it.

The markdown is the source of truth and the guard lives in `tests/test_terminology.py`: it fails on a row
that parses short, a term ruled twice, a Chinese word claimed by two English terms, a "never write" word
that is also a ruling, a keep-Latin term that is also translated, a term the corpus never says, and a cited
source that is not defined.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TERMINOLOGY = REPO / "docs" / "terminology.md"

# Sub-headings inside a locale section, and what each one's table means. A heading not listed here is prose
# the guards ignore, which is how the "Rulings this section encodes" narrative is allowed to exist.
_KINDS: dict[str, str] = {
    "Ruled terms": "terms",
    "Kept Latin": "latin",
    "Never in the catalog": "never",
    "Ruled entries": "entries",
    "Phrase shapes": "shapes",
    "Reading Chinese that is not our wording": "inverse",
}


@dataclass(frozen=True)
class TermRow:
    """One ruled word: the target, the words that are wrong for *this* English word, and the evidence."""

    english: str
    target: str
    avoid: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class EntryRow:
    """One ruled message id whose answer is not built from the word rules."""

    msgid: str
    target: str
    overrides: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class ShapeRow:
    english: str
    target: str
    why: str


@dataclass(frozen=True)
class InverseRow:
    """What a Chinese reader writes, and what this project calls the thing behind it."""

    source: str
    english: str
    note: str


@dataclass(frozen=True)
class Guide:
    """Everything ruled for one locale."""

    locale: str
    label: str
    terms: tuple[TermRow, ...] = ()
    latin: tuple[str, ...] = ()
    never: tuple[tuple[str, str], ...] = ()
    entries: tuple[EntryRow, ...] = ()
    shapes: tuple[ShapeRow, ...] = ()
    inverse: tuple[InverseRow, ...] = ()
    prose: str = ""

    def term(self, english: str) -> TermRow | None:
        """The ruling for an English word, matching case-insensitively, and ignoring a gloss in brackets.

        A row's key may carry its own disambiguation — `call (to a model)`, `token (the unit)` — because a
        one-word key would be ambiguous to the reviewer. A query for either the bare word or the annotated
        one finds the row.
        """
        key = english.strip().lower()
        for row in self.terms:
            for alt in _alts(row.english):
                if alt.lower() == key or _bare(alt).lower() == key:
                    return row
        return None

    def target_of(self, english: str) -> str | None:
        """The ruled target for an English word, falling back to a whole-message-id ruling.

        The fallback matters: `Analytics` and `Tokens` are nav labels, so they are ruled as ids, not as
        words — and an agent asking "what do I call Analytics" asks the same question either way. Ids are
        matched byte for byte and never split, because an id is exactly what the catalog is keyed on, and
        `Errors / Unsupported` proves a slash cannot be read as "or".
        """
        row = self.term(english)
        if row:
            return row.target
        key = english.strip().strip("`")
        for entry in self.entries:
            if entry.msgid == key:
                return entry.target
        return None

    def avoid(self, english: str) -> tuple[str, ...]:
        """Every target this locale must not use for an English word: the row's own plus the locale-wide bans."""
        row = self.term(english)
        words = _parts(row.avoid[0]) if row and row.avoid else ()
        return tuple(dict.fromkeys(words + tuple(word for word, _ in self.never)))

    def is_kept_latin(self, word: str) -> bool:
        """Whether a whole target is the English identifier, in the English's own case."""
        return any(w == word for w in self.latin)

    def english_for(self, source: str) -> tuple[str, ...] | None:
        """The inverse direction: what this project calls what a Chinese reader wrote.

        Returns every English side that claims the word. The guide rules this map one-to-one, so a tuple
        longer than one is a contradiction a reviewer must resolve — and the guard in
        `tests/test_terminology.py` fails on it rather than picking one silently.
        """
        key = source.strip()
        found = tuple(row.english for row in self.inverse
                      for alt in _alts(row.source) if alt == key)
        return found or None


def _alts(cell: str) -> tuple[str, ...]:
    """One cell often rules several spellings of the same thing (`pin / pinned`, `在线 / 离线`).

    Only ever applied to an *English word* key or a Chinese key — never to a message id, which can contain
    a slash as data.
    """
    return tuple(_clean(p) for p in re.split(r"[·/]", cell) if p.strip())


def _parts(cell: str) -> tuple[str, ...]:
    """A list of words in one cell, `·`-separated, each unquoted the way a single cell would be.

    `/` stays inside a word here: `清空 / 清空节点` is one ban about one concept, and an id or a phrase can
    legitimately contain a slash.
    """
    return tuple(_clean(p) for p in cell.split("·") if p.strip())


def _bare(word: str) -> str:
    """The key with its own bracketed gloss removed: `call (to a model)` → `call`."""
    return re.sub(r"\s*[（(].*?[)）]\s*$", "", word).strip()


def _table_rows(lines: list[str]) -> list[list[str]]:
    """Pipe-separated rows of a markdown table, without the header or the `|---|` separator."""
    rows = []
    for line in lines:
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
            continue
        rows.append(cells)
    return rows[1:] if rows else []


def _clean(cell: str) -> str:
    """Unquote a cell the table wrapped in backquotes, and nothing else.

    The tables quote terms (`` `token` ``) so a reader can tell a word from a sentence. Stripping a leading
    or trailing quote from *any* cell would corrupt a value that legitimately ends in one, so only a fully
    wrapped cell is unwrapped.
    """
    cell = cell.strip()
    if len(cell) >= 2 and cell.startswith("`") and cell.endswith("`"):
        return cell[1:-1].strip()
    return cell


def parse(path: Path = TERMINOLOGY) -> dict[str, Guide]:
    """Every locale section of the guide, keyed by locale code."""
    text = path.read_text(encoding="utf-8")
    guides: dict[str, Guide] = {}
    section: tuple[str, str, list[str]] | None = None
    for block in _sections(text):
        heading, body = block
        if heading.startswith("## "):
            title = heading[3:].strip()
            if title.startswith("Locale:"):
                code, _, label = title[len("Locale:"):].strip().partition(" ")
                label = label.strip("()")
                section = (code, label, list(body))
                continue
            if section is not None:
                guides[section[0]] = _finish(section)
                section = None
            continue
        if section is None:
            continue
        section[2].extend([heading, *body])

    if section is not None:
        guides[section[0]] = _finish(section)
    return guides


def _sections(text: str) -> list[tuple[str, list[str]]]:
    """The file as (heading, body lines) pairs; unheaded text up front is skipped."""
    out: list[tuple[str, list[str]]] = []
    heading, body = "", []
    for line in text.splitlines():
        if line.startswith("#"):
            if heading or body:
                out.append((heading, body))
            heading, body = line.strip(), []
            continue
        body.append(line)
    if heading or body:
        out.append((heading, body))
    return [(h, b) for h, b in out if h]


def _finish(section: tuple[str, str, list[str]]) -> Guide:
    """Turn one locale section's lines into a `Guide`, grouped by its `###` sub-headings."""
    code, label, lines = section
    groups: dict[str, list[str]] = {}
    prose: list[str] = []
    kind = ""
    for line in lines:
        if line.startswith("### "):
            named = _KINDS.get(line[4:].strip(), "")
            if not named:
                prose.append(line)
                continue
            kind = named
            groups.setdefault(kind, [])
            continue
        groups[kind].append(line) if kind else prose.append(line)

    terms = tuple(
        TermRow(cells[0], _clean(cells[1]), _parts(cells[2]), cells[3])
        for cells in _table_rows(groups.get("terms", []))
        if _require(len(cells) >= 4, code, "Ruled terms", cells))
    # The msgid is kept byte for byte apart from the backquotes the table uses to quote it: an id is what the
    # catalog is keyed on, so the guide's key has to be copy-pasteable into `msgcmp`.
    entries = tuple(
        EntryRow(_clean(cells[0]), _clean(cells[1]), _parts(cells[2]), cells[3])
        for cells in _table_rows(groups.get("entries", []))
        if _require(len(cells) >= 4, code, "Ruled entries", cells))
    shapes = tuple(
        ShapeRow(_clean(cells[0]), _clean(cells[1]), cells[2])
        for cells in _table_rows(groups.get("shapes", []))
        if _require(len(cells) >= 3, code, "Phrase shapes", cells))
    inverse = tuple(
        InverseRow(_clean(cells[0]), cells[1], cells[2])
        for cells in _table_rows(groups.get("inverse", []))
        if _require(len(cells) >= 3, code, "Reading Chinese", cells))
    latin = tuple(_clean(cells[0]) for cells in _table_rows(groups.get("latin", [])))
    # "Never in the catalog" is a bullet list, not a table: `* **词元** — why`. A ban reads better as prose
    # and the guard only needs the word, so the two shapes are deliberately different.
    never = tuple(
        (m.group(1), m.group(2).strip(" —"))
        for line in groups.get("never", [])
        if (m := re.match(r"\s*[*-] \*\*(.+?)\*\*(.*)$", line))
    )

    return Guide(locale=code, label=label, terms=terms, latin=latin, never=never,
                 entries=entries, shapes=shapes, inverse=inverse,
                 prose="\n".join(prose).strip())


def _require(ok: bool, code: str, table: str, cells: list[str]) -> bool:
    """Fail loudly rather than silently skipping a row a reviewer wrote and the parser could not read."""
    if not ok:
        raise ValueError(f"{code}: short row in {table}: {' | '.join(cells)}")
    return True


def glossary_block(locale: str, path: Path = TERMINOLOGY) -> str:
    """The ruled words for one locale, as the block a prompt embeds. Empty when nothing is ruled.

    Term first, whole-id overrides after, and the forbidden words beside the term they are wrong for — the
    same order a reviewer reads the file, so a rejected answer can be quoted straight back.
    """
    guide = parse(path).get(locale)
    if guide is None:
        return ""
    lines = [f"Ruled terminology for {guide.locale} ({guide.label}) — {TERMINOLOGY.relative_to(REPO)}:"]
    for row in guide.terms:
        avoid = f" (never {', '.join(row.avoid)})" if row.avoid else ""
        lines.append(f"  {row.english} → {row.target}{avoid}")
    for word in guide.latin:
        lines.append(f"  keep as-is: {word}")
    lines.append("Whole ids answered below are NOT built from the words above:")
    for row in guide.entries:
        lines.append(f"  {row.msgid} → {row.target}")
    lines.append("Phrase shapes to imitate, not strings to paste:")
    for row in guide.shapes:
        lines.append(f"  {row.english} → {row.target}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--print", dest="show", metavar="LOCALE",
                        help="print the ruled table for one locale, for an agent working in either direction")
    parser.add_argument("--list", action="store_true", help="list the locales the guide rules")
    args = parser.parse_args(argv)
    guides = parse()

    if args.list or not args.show:
        for code, guide in sorted(guides.items()):
            print(f"{code:8} {guide.label:12} {len(guide.terms):3} terms  {len(guide.entries):3} ids  "
                  f"{len(guide.latin):3} kept Latin  {len(guide.never):3} never  {len(guide.inverse):3} inverse")
        return 0

    block = glossary_block(args.show)
    if not block:
        print(f"{args.show}: nothing ruled yet. Locales with a section: "
              f"{', '.join(sorted(guides))}", file=__import__("sys").stderr)
        return 1
    guide = guides[args.show]
    print(block)
    print("\nReading the other way (what this project calls what a Chinese reporter writes):")
    for row in guide.inverse:
        print(f"  {row.source} → {row.english}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
