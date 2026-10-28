"""Where the text lives: UI strings in templates and prose blocks in markdown (#109).

Extraction is regex-based on purpose. The tool hands a human or an agent the strings worth rewriting and
their exact location; it is not a template parser, and a node it cannot match cleanly is skipped rather
than guessed at. The shapes come from the templates themselves: tooltips are ``title="…"`` attributes
(the native attribute, which ``static/ui.js`` turns into a tap-safe tooltip once JS runs, #140/#170),
page intros are ``<p class="muted">``, field hints are ``<small class="hint">``, and documentation prose
is a markdown paragraph block.

A node is only offered when its *prose* is substantial once the protected spans are lifted out: a
tooltip that is nothing but ``{{ SLUG_HINT }}`` has no prose to rewrite, and listing it would bury the
ones that do.
"""
from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

from .spans import guard, word_count

# What each kind means, so `--kind` is self-describing in --help and in `list` output.
KINDS = ("title", "intro", "hint", "md")

_TITLE_RE = re.compile(r'title="([^"\n]+)"')
_INTRO_RE = re.compile(r'<p class="muted">(.*?)</p>', re.DOTALL)
_HINT_RE = re.compile(r'<small class="hint">(.*?)</small>', re.DOTALL)

# A node below this many prose words is decoration or a bare placeholder, not text to rewrite.
_MIN_WORDS = {"title": 4, "intro": 8, "hint": 4, "md": 8}

# Markdown block starts that are structure, not prose.
_SKIP_MD_PREFIXES = ("#", "|", "```", "> ", "<!--", "[![")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")
_MD_WRAP_WIDTH = 100
_SKIP_DIRS = {".venv", "__pycache__", "node_modules", "data", ".git"}


@dataclass(frozen=True)
class Node:
    """One rewriteable string: its kind, its location, and the text as it currently stands.

    ``text`` is the raw slice of the file, markup and Jinja included — that is what a rewrite must
    preserve around, so it is what the tool guards and diffs. ``start``/``end`` are the offsets of that
    slice, which is how a rewrite is spliced back without disturbing anything beside it.
    """

    kind: str
    path: str
    line: int
    text: str
    note: str = field(default="")
    start: int = -1
    end: int = -1

    @property
    def ref(self) -> str:
        """How ``rewrite`` selects this node."""
        return f"{self.path}:{self.line}"

    @property
    def prose_words(self) -> int:
        return word_count(self.text)

    @property
    def protected_spans(self) -> int:
        """How much of the node is markup or template expression rather than prose."""
        return len(guard(self.text).spans)

    def display(self, width: int = 110) -> str:
        flat = " ".join(self.text.split())
        return flat if len(flat) <= width else flat[: width - 1] + "…"

    def replace(self, source: str, new_text: str) -> str:
        """``source`` with this node's slice swapped for ``new_text``; everything else untouched.

        A markdown paragraph that was wrapped across lines is wrapped again at the width the repo
        writes docs at, keeping the first line's indent so a list item stays a list item. Template
        nodes go back on one line: HTML does not care, and a diff that keeps the surrounding markup
        intact is worth more than preserving the old manual line breaks.
        """
        old = source[self.start:self.end]
        flat = " ".join(new_text.split())
        if self.kind == "md" and "\n" in old:
            indent = old[: len(old) - len(old.lstrip())]
            replacement = "\n".join(textwrap.wrap(flat, width=_MD_WRAP_WIDTH, subsequent_indent=indent))
        else:
            replacement = flat
        return source[:self.start] + replacement + source[self.end:]


def rel_path(path: Path, repo_root: Path) -> str:
    """Repo-relative when it is inside the repo, absolute otherwise (tests use a temp tree)."""
    try:
        return str(path.relative_to(repo_root))
    except ValueError:
        return str(path)


def _nodes(kind: str, path: str, source: str, matches: list[re.Match[str]]) -> list[Node]:
    nodes: list[Node] = []
    for match in matches:
        text = match.group(1)
        if not text.strip() or word_count(text) < _MIN_WORDS[kind]:
            continue
        nodes.append(
            Node(
                kind=kind, path=path, line=source.count("\n", 0, match.start(1)) + 1,
                text=text, start=match.start(1), end=match.end(1),
            )
        )
    return nodes


def extract_html(path: Path, repo_root: Path, kinds: tuple[str, ...]) -> list[Node]:
    source = path.read_text(encoding="utf-8")
    rel = rel_path(path, repo_root)
    nodes: list[Node] = []
    if "title" in kinds:
        nodes += _nodes("title", rel, source, list(_TITLE_RE.finditer(source)))
    if "intro" in kinds:
        nodes += _nodes("intro", rel, source, list(_INTRO_RE.finditer(source)))
    if "hint" in kinds:
        nodes += _nodes("hint", rel, source, list(_HINT_RE.finditer(source)))
    return nodes


def extract_markdown(path: Path, repo_root: Path, kinds: tuple[str, ...]) -> list[Node]:
    """Prose paragraphs, each labelled with the heading it sits under."""
    if "md" not in kinds:
        return []
    rel = rel_path(path, repo_root)
    source = path.read_text(encoding="utf-8")
    nodes: list[Node] = []
    heading = ""
    block: list[str] = []
    block_start = 0
    offset = 0

    def line_of(index: int) -> int:
        return source.count("\n", 0, index) + 1

    def _flush() -> None:
        if not block:
            return
        text = " ".join(block)
        if not text.startswith(_SKIP_MD_PREFIXES) and word_count(text) >= _MIN_WORDS["md"]:
            nodes.append(
                Node(kind="md", path=rel, line=line_of(block_start), text=text, note=heading,
                     start=block_start, end=offset)
            )

    def _reset(next_offset: int) -> None:
        nonlocal block, block_start
        _flush()
        block, block_start = [], next_offset

    for raw in source.splitlines(keepends=True):
        stripped = raw.strip()
        if not stripped:
            _reset(offset + len(raw))
            offset += len(raw)
            continue
        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            _reset(offset + len(raw))
            heading = heading_match.group(1).strip()
            offset += len(raw)
            continue
        if stripped.startswith("```"):
            _reset(offset + len(raw))
            offset += len(raw)
            continue
        if not block:
            block_start = offset
        block.append(stripped)
        offset += len(raw)
    _flush()
    return nodes


def _walk(path: Path, repo_root: Path) -> list[Path]:
    if path.is_file():
        return [path]
    files: list[Path] = []
    for candidate in sorted(path.rglob("*")):
        if candidate.suffix not in (".html", ".md"):
            continue
        if set(rel_path(candidate, repo_root).split("/")) & _SKIP_DIRS:
            continue
        files.append(candidate)
    return files


def extract(target: Path, repo_root: Path, kinds: tuple[str, ...] = KINDS) -> list[Node]:
    """Every rewriteable node under ``target`` (a file or a directory), in file then line order."""
    nodes: list[Node] = []
    for path in _walk(target, repo_root):
        if path.suffix == ".html":
            nodes += extract_html(path, repo_root, kinds)
        elif path.suffix == ".md":
            nodes += extract_markdown(path, repo_root, kinds)
    return sorted(nodes, key=lambda n: (n.path, n.line))


def find(nodes: list[Node], path: str, line: int, kind: str | None = None) -> Node | None:
    """The node at ``path:line`` — optionally of one kind, when several share a line."""
    for node in nodes:
        if node.path == path and node.line == line and (kind is None or node.kind == kind):
            return node
    return None
