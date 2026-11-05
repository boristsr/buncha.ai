"""Extraction (#353): the message ids are found by extraction, never hand-listed.

The ticket's drift guard is that *"nothing may hand-add a string to a catalog that extraction would
not find"* — so the corpus is walked with Babel and `babel.cfg`, the same mapping `pybabel extract -F
babel.cfg` uses, and the resulting ids are what every locale catalog is merged against. A template
that renders translated text the pot does not contain is therefore a bug the tests catch, in both
directions: an id in a catalog that no template asks for, and an id a template asks for that no
catalog holds.

The `.pot` is a build artifact of this script rather than a hand-written file, and it is committed so
that a reviewer can read the corpus of English copy in one file and diff it.
"""
from __future__ import annotations

from pathlib import Path

from babel.messages.catalog import Catalog
from babel.messages.extract import extract_from_dir
from babel.messages.frontend import parse_mapping_cfg

import llm_router

REPO = Path(__file__).resolve().parents[2]
BABEL_CFG = REPO / "babel.cfg"
LOCALE_DIR = REPO / "packages" / "router" / "src" / "llm_router" / "locale"
POT_NAME = "messages.pot"

# The corpus babel.cfg names, as the mapping file states it: repo-relative, because `pybabel extract`
# is run from the repo root and the `.po` location references should read the same in both tools.
TEMPLATE_GLOB = "packages/router/src/llm_router/templates/**.html"
TEMPLATE_DIR = TEMPLATE_GLOB.split("**", 1)[0].rstrip("/")
TEMPLATE_ABS = REPO / TEMPLATE_DIR

PROJECT = "llm-router"
# Read from the package rather than typed here: `tests/test_docs_currency.py` requires the version to
# be one number everywhere it is stated, and a catalog header that drifts is a pot nobody can trust.
VERSION = llm_router.__version__


def directory_filter(path: str) -> bool:
    """Prune the walk to the corpus.

    Babel calls this with the **absolute** path of each subdirectory it is about to descend into, and
    `extract_from_dir` starts where the mapping file's patterns are relative to — the repository root,
    which contains `.venv`, whose installed packages ship their own templates that would be extracted
    as if they were ours. So keep the template directory itself, anything beneath it, and the ancestors
    the walk has to cross to reach it.
    """
    entry = Path(path)
    return entry.is_relative_to(TEMPLATE_ABS) or TEMPLATE_ABS.is_relative_to(entry)


def extract() -> Catalog:
    """Every translatable message id in the corpus, with the template lines that asked for it."""
    with BABEL_CFG.open("r", encoding="utf-8") as handle:
        method_map, options_map = parse_mapping_cfg(handle, filename=str(BABEL_CFG))
    catalog = Catalog(project=PROJECT, version=VERSION)
    for filename, lineno, message, comments, _context in extract_from_dir(
        str(REPO), method_map, options_map, directory_filter=directory_filter,
    ):
        # A plural `ngettext` site extracts as a `(singular, plural)` tuple; `Catalog.add` keeps both
        # forms and writes the `msgid_plural` a real language's plural rule needs.
        catalog.add(message, auto_comments=comments, locations=[(filename, lineno)])
    return catalog
