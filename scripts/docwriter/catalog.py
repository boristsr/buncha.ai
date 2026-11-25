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

# The constant that names the settings no control on the page changes (#303). Membership in it is the fact
# #460 inherits, so it is named here rather than paraphrased: the module already states it.
_BOOT_CONSTANT = "BOOT_ONLY_HELP"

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
    inherited: tuple[str, ...] = ()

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


def _str_sequence(node: ast.AST | None) -> tuple[str, ...] | None:
    """A tuple or list written entirely of string literals, as its strings, or None."""
    if not isinstance(node, (ast.Tuple, ast.List)) or not node.elts:
        return None
    values = [element.value for element in node.elts
              if isinstance(element, ast.Constant) and isinstance(element.value, str)]
    return tuple(values) if len(values) == len(node.elts) else None


def _named_keys(tree: ast.Module) -> dict[str, tuple[str, ...]]:
    """Constants that are only a list of settings keys: `NOTIFY_TUNING` and its neighbours."""
    named: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        name = _assignment_name(node)
        keys = _str_sequence(getattr(node, "value", None))
        if name and keys:
            named[name] = keys
    return named


def _card_of_group(node: ast.AST, named: dict[str, tuple[str, ...]]) -> tuple[str, str, tuple[str, ...]] | None:
    """One `(slug, title, blurb, keys)` group tuple as (card, what the card is for, keys), or None.

    The keys may be written out or named — the real catalog ends `NOTIFY_ADVANCED_GROUP` with
    `NOTIFY_TUNING` — so a bare name is resolved against the key tuples in the same module. The slug is
    dropped because a reader never sees it; the card's *name* and its blurb are what a tooltip needs to be
    understood in.
    """
    if not isinstance(node, ast.Tuple) or len(node.elts) != 4:
        return None
    title, blurb, keys = node.elts[1], node.elts[2], node.elts[3]
    if not all(isinstance(part, ast.Constant) and isinstance(part.value, str) for part in (title, blurb)):
        return None
    if not isinstance(keys, (ast.Tuple, ast.List, ast.Name)):
        # A group's last element is its keys. Requiring that shape is what keeps a four-string tuple
        # elsewhere in the module — four labels, say — from being read as a card definition.
        return None
    claimed = _str_sequence(keys)
    if claimed is None and isinstance(keys, ast.Name):
        claimed = named.get(keys.id)
    return title.value, blurb.value, claimed or ()


def _inherited_context(tree: ast.Module) -> dict[str, tuple[str, ...]]:
    """key -> what this module already says about that key, without anyone typing it (#460).

    Two facts are already machine-readable here, and they are the two most repeated things an agent would
    otherwise write per string: which card a key renders on and what that card is for (`ROUTING_GROUPS`,
    `NOTIFY_ADVANCED_GROUP`), and which keys no control on the page changes (`BOOT_ONLY_HELP`, whose
    comment states why). Deriving them from the parse is what stops "this card is only read at boot" being
    typed twenty times, and it gives a field's label and its tooltip the *same* explanation instead of two
    adjacent ones that drift apart.
    """
    named = _named_keys(tree)
    cards: list[tuple[str, str, tuple[str, ...]]] = []
    boot_only: frozenset[str] = frozenset()
    for node in tree.body:
        name, value = _assignment_name(node), getattr(node, "value", None)
        if value is None:
            continue
        if name == _BOOT_CONSTANT and isinstance(value, ast.Dict):
            boot_only = frozenset(key.value for key in value.keys
                                   if isinstance(key, ast.Constant) and isinstance(key.value, str))
        # A constant whose every element is a four-part tuple is a *list* of cards; one whose value is a
        # single four-part tuple (`NOTIFY_ADVANCED_GROUP`) is one card. Checking all of the elements, not
        # any of them, is what keeps a group whose keys are written out inline from being read as a list of
        # cards whose last card is a tuple of key names.
        if isinstance(value, ast.Tuple) and value.elts and all(
                isinstance(part, ast.Tuple) and len(part.elts) == 4 for part in value.elts):
            candidates: list[ast.AST] = list(value.elts)
        else:
            candidates = [value]
        for group in candidates:
            found = _card_of_group(group, named)
            if found:
                cards.append(found)
    inherited: dict[str, list[str]] = {}
    for card, blurb, claimed in cards:
        for key in claimed:
            inherited.setdefault(key, []).append(f"On the Settings page this key belongs to the {card} card: {blurb}")
    for key in boot_only:
        inherited.setdefault(key, []).append(
            "Boot environment only: no control on the Settings page changes this key, because what it "
            "configures is built when the router starts.")
    return {key: tuple(lines) for key, lines in inherited.items()}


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
             line_starts: list[int], inherited: dict[str, tuple[str, ...]] | None = None) -> None:
    inherited = inherited or {}
    if isinstance(node, ast.Dict):
        for entry_key, value in zip(node.keys, node.values, strict=True):
            # `**OTHER`: the strings are literal entries of the other constant, where they are already
            # reported. Following the unpack would count every tooltip twice.
            if entry_key is None:
                continue
            label = entry_key.value if isinstance(entry_key, ast.Constant) and isinstance(
                entry_key.value, str) else ""
            _collect(value, constant, label, found, path, source, line_starts, inherited)
        return
    if isinstance(node, ast.Tuple):
        for element in node.elts:
            _collect(element, constant, key, found, path, source, line_starts, inherited)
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
            inherited=inherited.get(key, ()) if key else (),
        ))


def catalog_strings(path: Path, repo_root: Path) -> list[CatalogString]:
    """Every operator-facing string literal in one Python module, in line order.

    Each entry carries the context its *key* inherits from this module's own structures (#460), which is
    why the parse is done once for the whole module before the strings are collected: the card a key sits
    on is stated by a different constant than the key's own tooltip.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    rel = rel_path(path, repo_root)
    line_starts = _line_starts(source)
    inherited = _inherited_context(tree)
    found: list[CatalogString] = []
    for node in tree.body:
        name = _assignment_name(node)
        value = getattr(node, "value", None)
        if not name or name.startswith("_") or name in _NON_COPY_CONSTANTS or value is None:
            continue
        _collect(value, name, "", found, rel, source, line_starts, inherited)
    return sorted(found, key=lambda item: (item.path, item.line, item.key))
