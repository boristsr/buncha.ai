"""The other UI corpus: the operator-facing strings living in `settings_catalog.py` (#458).

`list` walks `.html` and `.md`, so it cannot see any of these, and they are the copy an operator
actually reads on the Settings page: the field tooltips, the labels, the per-card descriptions, and the
boot-only answers that exist precisely because those fields have no tooltip. They sit in module-level
dicts and tuples as plain string literals, one long string per entry.

They are read with `ast` rather than a regex for three reasons: the exact string is what has to be
guarded and hashed, the exact line number is what `rewrite --line` selects, and a dict value is only
copy *if it is a value* — a regex over the file cannot tell a key from a label, and it reports the same
text twice because `SETTING_MEANINGS` is built from the eight `**`-unpacked help dicts it shares with
them. Parsing distinguishes that for free: an unpacked entry has no literal node here, so every string is
reported once, from the constant where it is written.

Writing one back is the same problem in reverse, and `ast` answers that too. A parsed constant knows the
span of the source it came from, so a rewrite replaces that literal and nothing else in a 900-line module;
the replacement is emitted as Python source — quoted, escaped, wrapped as adjacent literals at the width
the file already uses — and the spliced module is re-parsed to prove the new text reads back as the entry
it replaced before the tool shows anyone a diff.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from .nodes import Node, rel_path
from .spans import word_count

# The three kinds this corpus contains, kept distinct from the template kinds so `--kind` never means
# "the `title` attribute" and "a card's title" at once.
CATALOG_KINDS = ("label", "help", "group")

# Constants holding dicts or tuples of card definitions. A group carries its own card title and the
# paragraph under it, which is copy, and its slug and its list of setting keys, which is not.
_GROUP_CONSTANTS = frozenset({"ROUTING_GROUPS", "NOTIFY_ADVANCED_GROUP"})
# Constants whose values are short names for things, however wordy some of them get.
_LABEL_CONSTANTS = frozenset({"SETTING_LABELS", "CARD_TITLES", "NOTIFY_TOGGLES"})

# Constants whose values are not prose at all. `REFERENCE_MARKER` and `REFERENCE_END` are the HTML comments
# `render_reference()` writes into the generated docs and looks for to replace its own output: rewriting
# one would break the generator's round trip rather than improve anyone's reading.
_NON_COPY_CONSTANTS = frozenset({"REFERENCE_MARKER", "REFERENCE_END"})

# A key, a slug, an id or an environment variable name: not text a reader reads. Every character is
# lower-case, so `Logging` and `log_level` are told apart without a list of exceptions.
_SLUG_RE = re.compile(r"^[a-z0-9_]+$")

# A long value is written as adjacent literals, one per line, at the width the repo hand-wraps at
# (`pyproject.toml` sets ruff's line-length to 120; this file wraps inside it). Continuation lines carry
# the entry's own indent, which is how the existing multi-line entries are written.
_WRAP_WIDTH = 118
_CHUNK_RE = re.compile(r"[^ ]+ *")


@dataclass(frozen=True)
class CatalogString(Node):
    """One operator-facing string in the catalog: a `Node` that knows the key it belongs to, where its
    literal sits in the source, and how to write itself back as Python.

    ``constant`` is the module-level name the string is written in, which is where the *scope* of a note
    usually belongs: "this card is only read at boot" is a fact about `BOOT_ONLY_HELP`, not about one of
    its 23 entries (#460). ``start``/``end`` are the offsets of the literal *as written* — quoted, and
    sometimes several physical lines long — which is the span a rewrite swaps out.
    """

    kind: str = ""
    path: str = ""
    line: int = 0
    text: str = ""
    note: str = ""
    start: int = -1
    end: int = -1
    constant: str = ""
    key: str = ""
    multiline: bool = False

    @property
    def rewritable(self) -> bool:
        """Whether this string's source span was located, i.e. whether it can be spliced safely."""
        return self.start >= 0 and self.end > self.start

    def replace(self, source: str, new_text: str) -> str:
        """``source`` with this entry's value swapped for ``new_text``, verified by re-parsing it.

        The verification is the obligation. `ast` produced both the text and the offsets, so the spliced
        module must parse and must contain exactly the same entry values as before, with this one changed
        — no neighbour touched, no comma eaten, no entry silently split in two by a bad wrap. If the
        re-parsed constant disagrees, the write is refused: a catalog module corrupted by a copy tool is
        worse than a tooltip left plain.
        """
        if not self.rewritable:
            raise ValueError(f"{self.ref}: could not locate the source of this string to rewrite it")
        updated = _replace_literal(source, self.start, self.end, new_text, self.multiline)
        before = _constant_texts(source, self.constant)
        after = _constant_texts(updated, self.constant)
        expected = list(before)
        if self.text not in expected:
            raise ValueError(f"{self.ref}: this string is not what the module now says it is")
        expected.remove(self.text)
        expected.append(" ".join(new_text.split()))
        if sorted(after) != sorted(expected):
            raise ValueError(f"{self.ref}: the rewritten module does not read back as written")
        return updated


def _quote(text: str) -> str:
    """One double-quoted Python literal, the way this file writes them."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _wrap(text: str, width: int, first_width: int | None = None) -> list[str]:
    """Split at spaces into lines that reconstruct ``text`` exactly when concatenated.

    Each separator stays glued to the chunk before it, so a wrapped entry is the same string to Python
    afterwards: the trailing space inside `"… "` on the file's existing continuation lines is not
    decoration, it is the space between two words. Stripping it is how a wrapped tooltip ends up reading
    `first**and`. Only the final line loses its trailing space, because there is nothing after it.

    ``width`` is the room a continuation line has for text once its indentation and its two quotes are
    counted; ``first_width`` is the same for the first line, which also carries the entry's key.
    """
    lines: list[str] = []
    current = ""
    for chunk in _CHUNK_RE.findall(text):
        budget = first_width if (not lines and first_width) else width
        if current and len(current) + len(chunk) > budget:
            lines.append(current)
            current = chunk
        else:
            current += chunk
    if current:
        lines.append(current.rstrip())
    return lines


def _literal(text: str, lead: str, multiline: bool) -> str:
    """``text`` as the source of a value literal, wrapped the way this file wraps a long one.

    A value that was already spread over several lines keeps that shape. A single-line value is only
    spread when the line it would make is wider than the width the repo hand-wraps at, so a short label
    stays one entry on one line and a long tooltip does not run past the margin.
    """
    flat = " ".join(text.split())
    indent = lead[: len(lead) - len(lead.lstrip())]
    quoted = _quote(flat)
    if not multiline and len(lead) + len(quoted) <= _WRAP_WIDTH:
        return quoted
    pieces = _wrap(flat, _WRAP_WIDTH - len(indent) - 2, first_width=_WRAP_WIDTH - len(lead) - 2)
    return ("\n" + indent).join(_quote(piece) for piece in pieces)


def _replace_literal(source: str, start: int, end: int, new_text: str, multiline: bool) -> str:
    """The literal at ``start:end`` swapped, with the entry's own indent kept on wrapped lines."""
    line_start = source.rfind("\n", 0, start) + 1
    return source[:start] + _literal(new_text, source[line_start:start], multiline) + source[end:]


def _assignment_name(node: ast.AST) -> str:
    """The module-level name one top-level statement assigns to, or ``""``."""
    if isinstance(node, ast.AnnAssign):
        return node.target.id if isinstance(node.target, ast.Name) else ""
    if isinstance(node, ast.Assign):
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        return names[0] if names else ""
    return ""


def _constant_texts(source: str, constant: str) -> list[str]:
    """Every copy string written in one module-level constant, by the same rules `scan` reports."""
    tree = ast.parse(source)
    for node in tree.body:
        if _assignment_name(node) == constant and getattr(node, "value", None) is not None:
            found: list[CatalogString] = []
            _collect(node.value, constant, "", found, "", source, _line_starts(source))
            return [item.text for item in found]
    raise ValueError(f"no constant {constant} in this module")


def _kind_for(constant: str, text: str) -> str:
    """`label`, `help` or `group`, from the constant the string is written in."""
    if constant in _GROUP_CONSTANTS:
        # A group tuple is (slug, title, description, keys): the title is a label, the paragraph is not.
        return "group" if word_count(text) >= 5 else "label"
    if constant in _LABEL_CONSTANTS:
        return "label"
    return "help"


def _line_starts(source: str) -> list[int]:
    starts = [0]
    for chunk in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(chunk))
    return starts


def _offset(source: str, line_starts: list[int], line: int, column: int) -> int:
    """Absolute character offset of an `ast` position.

    `ast` reports `col_offset` in UTF-8 *bytes*, and this catalog is full of em dashes and arrows, so the
    column has to become characters again before it indexes the decoded source. Getting that wrong shifts
    every splice by the width of the punctuation before it — which is why the derived slice is checked
    against what Python says the literal was in :func:`_collect` before the entry is offered as a target.
    """
    raw = line_starts[line - 1]
    nxt = line_starts[line] if line < len(line_starts) else len(source)
    text = source[raw:nxt]
    return raw + len(text.encode("utf-8")[:column].decode("utf-8", errors="replace"))


def _collect(node: ast.AST, constant: str, key: str, found: list[CatalogString], path: str, source: str,
             line_starts: list[int]) -> None:
    if isinstance(node, ast.Dict):
        for entry_key, value in zip(node.keys, node.values, strict=True):
            # `**OTHER`: the strings are literal entries of the other constant, where they are already
            # reported. Following the unpack would count every tooltip twice.
            if entry_key is None:
                continue
            label = entry_key.value if isinstance(entry_key, ast.Constant) and isinstance(
                entry_key.value, str) else ""
            _collect(value, constant, label, found, path, source, line_starts)
        return
    if isinstance(node, ast.Tuple):
        for element in node.elts:
            _collect(element, constant, key, found, path, source, line_starts)
        return
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        text = node.value
        if not text.strip() or _SLUG_RE.match(text.strip()) or node.end_lineno is None:
            return
        start = _offset(source, line_starts, node.lineno, node.col_offset)
        end = _offset(source, line_starts, node.end_lineno, node.end_col_offset)
        # The offsets are derived, so they are checked against what Python itself says the literal was
        # before this entry is offered as a rewrite target. A span that disagrees is still reported — it is
        # copy a reader sees — but never spliced: guessing where a string ends is how a rewrite would eat
        # the entry next to it.
        located = source[start:end] == ast.get_source_segment(source, node)
        found.append(CatalogString(
            kind=_kind_for(constant, text), path=path, line=node.lineno, text=text,
            note=key or constant, start=start if located else -1, end=end if located else -1,
            constant=constant, key=key, multiline=node.end_lineno > node.lineno,
        ))


def catalog_strings(path: Path, repo_root: Path) -> list[CatalogString]:
    """Every operator-facing string literal in one Python module, in line order."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    rel = rel_path(path, repo_root)
    line_starts = _line_starts(source)
    found: list[CatalogString] = []
    for node in tree.body:
        name = _assignment_name(node)
        value = getattr(node, "value", None)
        if not name or name.startswith("_") or name in _NON_COPY_CONSTANTS or value is None:
            continue
        _collect(value, name, "", found, rel, source, line_starts)
    return sorted(found, key=lambda item: (item.path, item.line, item.key))
