"""`scan`: every piece of interface copy, with who has read it and who will break it (#458).

The command reads and reports. It never calls a model, so it is safe inside a test run and needs no key —
which is what lets it be the first step of a pass rather than a favour.

Three things a work list alone cannot tell an agent:

* **the whole corpus.** Templates and markdown are half of it; the field tooltips, labels and card
  descriptions live as string literals in `settings_catalog.py` — 280 of them, measured — and no part of
  the old tool could see them;
* **its review state** — `todo`, `ok`, `keep`, `drift`, `markup`, from the marker beside it (#457). This
  is what stops a second pass over a page re-asking for text somebody already reviewed;
* **whether a test quotes it.** Page tests assert on exact phrases from templates, so a rewrite that reads
  better can apply cleanly and break the suite. A string with a quote against it has to be changed in the
  test in the same commit, and the only way an agent knows that is if the tool says so.
"""
from __future__ import annotations

import ast
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .catalog import CATALOG_KINDS, catalog_strings
from .nodes import KINDS, extract, prose_counts, rel_path
from .state import Marker, classify, marker_above, normalise, state_counts

# What `scan` looks at when told nothing: every place the repo keeps copy an operator or a reader sees.
# `docs/` and `README.md` are here because they are read by other people and go stale; the catalog module
# is here because it is the largest corpus and the one nobody could previously reach.
_TEMPLATES = "packages/router/src/llm_router/templates"
CATALOG_PATH = "packages/router/src/llm_router/settings_catalog.py"
_SOURCES = (_TEMPLATES, "docs", "README.md", CATALOG_PATH)

# `--kind` accepts both vocabularies. A template kind and a catalog kind never name the same thing, which
# is why the catalog ones are not called `title`: a card's title and a `title="…"` tooltip would otherwise
# be selected by the same word.
ALL_KINDS = KINDS + CATALOG_KINDS

# A test string counts as a quote of interface text in two shapes. A sentence of six words or more is a
# quote: a test does not write a paragraph unless it is pinning one. Below that, 2-5 words count only if
# phrase-shaped, because the shortest things a page test pins are labels and button captions — a word-count
# floor alone would miss every one of them. A bare `not found`, an assertion message, or a code snippet is
# not a quote of anything, and a flag that fires on those is a flag an agent learns to ignore.
_MIN_SENTENCE_WORDS = 6
_MIN_PHRASE_WORDS = 2
_MESSAGE_PUNCTUATION = ":;{}<>|`"


def _is_quote(text: str) -> bool:
    """Whether a test's string literal is interface text being asserted on, rather than incidental text."""
    if "\n" in text:
        return False
    words = prose_counts(text)[0]
    if words >= _MIN_SENTENCE_WORDS:
        return True
    if words < _MIN_PHRASE_WORDS:
        return False
    return text[:1].isupper() and not any(char in _MESSAGE_PUNCTUATION for char in text)

_SKIP_DIRS = {".venv", "__pycache__", "node_modules", "data", ".git", ".local"}

# Enough to name the offender, without turning a row into a paragraph.
_QUOTED_BY = 3


@dataclass(frozen=True)
class Row:
    """One string, where it lives, and the two facts that decide whether to touch it."""

    path: str
    line: int
    kind: str
    text: str
    state: str
    words: int
    spans: int
    key: str = ""
    constant: str = ""
    marker: Marker | None = None
    quoted_by: tuple[str, ...] = field(default=(), compare=False)

    @property
    def ref(self) -> str:
        return f"{self.path}:{self.line}"

    @property
    def ticket(self) -> int | None:
        return self.marker.ticket if self.marker else None

    def display(self, width: int = 96) -> str:
        flat = " ".join(self.text.split())
        return flat if len(flat) <= width else flat[: width - 1] + "…"

    def as_json(self) -> dict:
        payload = asdict(self)
        payload["marker"] = str(self.marker) if self.marker else None
        payload["quoted_by"] = list(self.quoted_by)
        payload["ticket"] = self.ticket  # a scripted pass wants the ticket, not the comment it parsed
        return payload


def default_sources(repo_root: Path) -> list[Path]:
    """The source paths `scan` uses when not pointed at one, existing entries only."""
    return [repo_root / name for name in _SOURCES if (repo_root / name).exists()]


def _walk(target: Path, repo_root: Path) -> list[Path]:
    if target.is_file():
        return [target]
    files: list[Path] = []
    for candidate in sorted(target.rglob("*")):
        if candidate.suffix not in (".html", ".md", ".py"):
            continue
        if set(rel_path(candidate, repo_root).split("/")) & _SKIP_DIRS:
            continue
        files.append(candidate)
    return files


def quote_index(repo_root: Path) -> list[tuple[str, str]]:
    """`(normalised string, test file)` for every substantial string literal the tests assert on.

    Parsed with `ast`, never as text: a quote may span a concatenation or an f-string's constant pieces,
    and only the parsed constant is what the assertion actually compares. Files that do not parse are
    skipped — a test tree in the middle of someone's edit must not stop a copy pass.
    """
    tests = repo_root / "tests"
    if not tests.is_dir():
        return []
    quotes: list[tuple[str, str]] = []
    for path in sorted(tests.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, ValueError, OSError):
            continue
        name = rel_path(path, repo_root)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                normalised = normalise(node.value)
                if _is_quote(normalised):
                    quotes.append((normalised, name))
    return quotes


def quoted_by(text: str, quotes: list[tuple[str, str]]) -> tuple[str, ...]:
    """The test files quoting this string, in either direction.

    A page test quotes the phrase as it stands (`assert "Roll a different generated name." in page`), and
    sometimes quotes a longer sentence that contains the whole node. Both mean the same thing to the agent
    holding a rewrite: this wording is load-bearing in a test.
    """
    flat = normalise(text)
    if not flat:
        return ()
    found = {name for quote, name in quotes if quote in flat or flat in quote}
    return tuple(sorted(found)[:_QUOTED_BY])


def _row(path: str, line: int, kind: str, text: str, key: str, constant: str, source_lines: list[str],
         quotes: list[tuple[str, str]]) -> Row:
    words, spans, all_markup = prose_counts(text)
    marker = marker_above(source_lines, line)
    return Row(path=path, line=line, kind=kind, text=text,
               state=classify(text, marker, all_markup), words=words, spans=spans, key=key,
               constant=constant, marker=marker, quoted_by=quoted_by(text, quotes))


def rows_for(target: Path, repo_root: Path, kinds: tuple[str, ...] = ALL_KINDS,
             quotes: list[tuple[str, str]] | None = None) -> list[Row]:
    """Every string under ``target`` (a file or a directory) in one of ``kinds``, with its review state."""
    found_quotes = quotes if quotes is not None else []
    rows: list[Row] = []
    for path in _walk(target, repo_root):
        source_lines = path.read_text(encoding="utf-8").splitlines()
        if path.suffix == ".py":
            for item in catalog_strings(path, repo_root):
                if item.kind in kinds:
                    rows.append(_row(item.path, item.line, item.kind, item.text, item.key, item.constant,
                                     source_lines, found_quotes))
            continue
        for node in extract(path, repo_root, kinds):
            rows.append(_row(node.path, node.line, node.kind, node.text, "", "",
                             source_lines, found_quotes))
    return _sorted_unique(rows)


def all_rows(repo_root: Path, sources: list[Path] | None = None, kinds: tuple[str, ...] = ALL_KINDS,
             use_quotes: bool = True) -> list[Row]:
    """Rows over every default source, with the test-quote index built once for all of them."""
    quotes = quote_index(repo_root) if use_quotes else []
    rows: list[Row] = []
    for target in (sources or default_sources(repo_root)):
        rows += rows_for(target, repo_root, kinds, quotes)
    return _sorted_unique(rows)


def _sorted_unique(rows: list[Row]) -> list[Row]:
    """In file, line and kind order, and once each: overlapping `--path` arguments must not double-count."""
    seen: dict[tuple[str, int, str], Row] = {}
    for row in rows:
        seen.setdefault((row.path, row.line, row.kind), row)
    return [seen[key] for key in sorted(seen)]


def render_row(row: Row, width: int = 96) -> str:
    """One line, in the shape `list` prints, plus the state and the quote flag."""
    identity = f"{row.ref}  {row.kind:<6}"
    if row.key or row.constant:
        identity += f" {(row.key or row.constant):<26}"
    tail = f" state={row.state}"
    if row.quoted_by:
        tail += f" quoted_by={','.join(Path(name).name for name in row.quoted_by)}"
    return f"{identity} words={row.words:<3} spans={row.spans:<2}{tail}  {row.display(width)}"


def summarise(rows: list[Row], by_file: bool = False) -> str:
    """The progress metric: counts per state — the file lines are what makes a page's worth visible."""
    if not rows:
        # The sentence an agent running a pass actually wants: this page has nothing left in it. A report
        # that prints no rows and no counts is indistinguishable from a report that found nothing to look at.
        return "0 strings · nothing to do"
    if not by_file:
        parts = " · ".join(f"{count} {state}" for state, count in state_counts(rows).items())
        return f"{len(rows)} strings · {parts}"
    lines = []
    for path in sorted({row.path for row in rows}):
        mine = [row for row in rows if row.path == path]
        parts = " · ".join(f"{count} {state}" for state, count in state_counts(mine).items())
        lines.append(f"{path}: {len(mine)} strings · {parts}")
    lines.append(summarise(rows))
    return "\n".join(lines)


def render(rows: list[Row], as_json: bool = False, summary: bool = True) -> str:
    if as_json:
        return json.dumps([row.as_json() for row in rows], ensure_ascii=False, indent=2)
    lines = [render_row(row) for row in rows]
    if summary:
        lines.append("")
        lines.append(summarise(rows, by_file=True))
    return "\n".join(lines)
