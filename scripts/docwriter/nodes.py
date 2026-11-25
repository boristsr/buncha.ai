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
# Long nodes are re-wrapped at this width — the width the docs and templates are written at — minus the
# indent the node sits at. Only happens when the original spanned several lines.
_WRAP_WIDTH = 118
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
        return prose_counts(self.text)[1]

    def display(self, width: int = 110) -> str:
        flat = " ".join(self.text.split())
        return flat if len(flat) <= width else flat[: width - 1] + "…"

    def replace(self, source: str, new_text: str) -> str:
        """``source`` with this node's slice swapped for ``new_text``; everything else untouched.

        Long text is re-wrapped at the width the repo writes at, keeping the original first line's
        indent, so a paragraph stays readable in the file and a markdown list item stays a list item.
        Wrapping happens at spaces, and a protected span (``<code>…</code>``, ``{{ x }}``) contains no
        space inside it, so no span can be broken across lines. A phrase a test quotes as one substring
        must still not be wrapped — that is the caller's judgment, and it is why the diff is printed
        before anything is written.
        """
        old = source[self.start:self.end]
        flat = " ".join(new_text.split())
        if "\n" not in old:
            replacement = flat
        else:
            # A node may begin on the line after its opening tag: keep that break, and keep the
            # whitespace of its first text line as the indent for every wrapped line.
            body = old.lstrip("\n")
            lead = "\n" if old.startswith("\n") else ""
            indent = body[: len(body) - len(body.lstrip())]
            trailing = "\n" if old.endswith("\n") else ""  # keep the break before a closing </p>
            wrapped = textwrap.wrap(
                flat, width=_WRAP_WIDTH - len(indent), initial_indent=indent, subsequent_indent=indent
            )
            replacement = lead + "\n".join(wrapped) + trailing
        return source[:self.start] + replacement + source[self.end:]


_PLACEHOLDER_TOKEN = re.compile(r"^\[\[P\d+\]\]$")


def prose_counts(text: str) -> tuple[int, int, bool]:
    """(prose words, protected spans, all markup) for any string.

    Shared so that `scan`'s catalog rows and its node rows read prose the same way: two implementations of
    "how much of this is worth rewriting" would disagree about the same strings, and the report is the only
    thing an agent trusts.

    `words` keeps the same meaning `list` prints — a protected span counts as one token, so a tooltip with
    a `<code>` in it counts the code as a word. `all_markup` answers the different question of whether
    *anything* is left to read once every span is lifted: a `title="{{ SLUG_HINT }}"` leaves one placeholder
    token and no prose, which is `markup` in #457's states rather than a very short string to rewrite.

    Text already carrying a `[[Pn]]` marker cannot be guarded — see :func:`spans.word_count` — so the span
    count reads zero for it and the word count falls back to counting the text.
    """
    try:
        guarded = guard(text)
    except ValueError:
        return word_count(text), 0, False
    tokens = guarded.prose.split()
    return (len(tokens), len(guarded.spans),
            bool(guarded.spans) and all(_PLACEHOLDER_TOKEN.match(token) for token in tokens))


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
        if stripped.startswith("```") or stripped.startswith("<!--") or stripped.startswith("{#"):
            # A comment line is not prose, and it ends the paragraph above it. This matters as soon as the
            # tool writes a review marker (`<!-- copy ok … -->`) directly above a paragraph: without the
            # break, the comment and the paragraph join into one block, that block starts with `<!--`, and
            # the reviewed paragraph vanishes from the very report that is supposed to count it (#458).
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
