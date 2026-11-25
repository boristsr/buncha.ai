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
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from .nodes import rel_path
from .spans import word_count

# The three kinds this corpus contains, kept distinct from the template kinds so `--kind` never means
# "the `title` attribute" and "a card's title" at once.
CATALOG_KINDS = ("label", "help", "group")

# Constants holding one dict of dicts of card definitions. A group carries its own card title and the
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


@dataclass(frozen=True)
class CatalogString:
    """One operator-facing string in the catalog: its location, and the key or slug it belongs to.

    ``constant`` is the module-level name the string is written in, which is where the *scope* of a note
    usually belongs: "this card is only read at boot" is a fact about `BOOT_ONLY_HELP`, not about one of
    its 23 entries (#460).
    """

    kind: str
    path: str
    line: int
    text: str
    constant: str
    key: str = ""

    @property
    def ref(self) -> str:
        return f"{self.path}:{self.line}"

    @property
    def prose_words(self) -> int:
        return word_count(self.text)


def _kind_for(constant: str, text: str) -> str:
    """`label`, `help` or `group`, from the constant the string is written in."""
    if constant in _GROUP_CONSTANTS:
        # A group tuple is (slug, title, description, keys): the title is a label, the paragraph is not.
        return "group" if word_count(text) >= 5 else "label"
    if constant in _LABEL_CONSTANTS:
        return "label"
    return "help"


def _collect(node: ast.AST, constant: str, key: str, found: list[CatalogString], path: str) -> None:
    if isinstance(node, ast.Dict):
        for entry_key, value in zip(node.keys, node.values):
            # `**OTHER`: the strings are literal entries of the other constant, where they are already
            # reported. Following the unpack would count every tooltip twice.
            if entry_key is None:
                continue
            label = entry_key.value if isinstance(entry_key, ast.Constant) and isinstance(
                entry_key.value, str) else ""
            _collect(value, constant, label, found, path)
        return
    if isinstance(node, ast.Tuple):
        for element in node.elts:
            _collect(element, constant, key, found, path)
        return
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        text = node.value
        if not text.strip() or _SLUG_RE.match(text.strip()):
            return
        found.append(CatalogString(kind=_kind_for(constant, text), path=path,
                                   line=node.lineno, text=text, constant=constant, key=key))


def catalog_strings(path: Path, repo_root: Path) -> list[CatalogString]:
    """Every operator-facing string literal in one Python module, in line order."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    rel = rel_path(path, repo_root)
    found: list[CatalogString] = []
    for node in tree.body:
        if isinstance(node, ast.AnnAssign):
            name = node.target.id if isinstance(node.target, ast.Name) else ""
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            name = targets[0] if targets else ""
        else:
            continue
        if node.value is None or name.startswith("_") or name in _NON_COPY_CONSTANTS:
            continue
        _collect(node.value, name, "", found, rel)
    return sorted(found, key=lambda item: (item.path, item.line, item.key))
