"""Extraction (#353): the message ids are found by extraction, never hand-listed.

The ticket's drift guard is that *"nothing may hand-add a string to a catalog that extraction would
not find"* — so the corpus is walked with Babel and `babel.cfg`, the same mapping `pybabel extract -F
babel.cfg` uses, and the resulting ids are what every locale catalog is merged against. A template
that renders translated text the pot does not contain is therefore a bug the tests catch, in both
directions: an id in a catalog that no template asks for, and an id a template asks for that no
catalog holds.

The `.pot` this script writes is a **local build artifact**: `.gitignore` carries `*.pot`, and
`git ls-files` confirms `locale/messages.pot` has never been tracked (#392). It is the pot only — a
staging file `sync` merges each locale into — and nothing reads it at runtime or in the tests, where
the drift guard re-extracts rather than trusting a written-down copy.

The corpus a reviewer reads and diffs is committed, and it is `locale/en/messages.po`: English is the
source language, so every entry there is the message id as both msgid and msgstr, with the template
and line the id came from beside it. That is one file holding the same English copy the `.pot` holds,
kept honest by the same both-directions guard, so a second generated file would add a way to be stale
without adding anything to read. The two locale catalogs are committed for a different reason again —
they are authored work.
"""
from __future__ import annotations

from pathlib import Path

from babel.messages.catalog import Catalog
from babel.messages.extract import extract_from_dir
from babel.messages.frontend import parse_mapping_cfg

import buncha_ai

REPO = Path(__file__).resolve().parents[2]
BABEL_CFG = REPO / "babel.cfg"
LOCALE_DIR = REPO / "packages" / "router" / "src" / "buncha_ai" / "locale"
POT_NAME = "messages.pot"

# The corpus babel.cfg names, as the mapping file states it: repo-relative, because `pybabel extract`
# is run from the repo root and the `.po` location references should read the same in both tools.
TEMPLATE_GLOB = "packages/router/src/buncha_ai/templates/**.html"
TEMPLATE_DIR = TEMPLATE_GLOB.split("**", 1)[0].rstrip("/")
TEMPLATE_ABS = REPO / TEMPLATE_DIR
# #537: three Python modules, named one file at a time for the same reason `babel.cfg` names them. A
# directory pattern here would pull every admin error detail and flash string into the catalog before
# anything renders it — which is #543's scope, not this one.
PYTHON_GLOBS = (
    "packages/router/src/buncha_ai/admin/web.py",
    "packages/router/src/buncha_ai/admin/engine_policy.py",
    "packages/router/src/buncha_ai/admin/display.py",
)
# The roots the walk must descend into: the template directory and the directories holding each named
# module. `extract_from_dir` prunes a directory it is told to skip, so an ancestor of a corpus file has
# to be kept as well as the file's own directory.
CORPUS_ROOTS: tuple[Path, ...] = (TEMPLATE_ABS, *(REPO / glob for glob in PYTHON_GLOBS))

PROJECT = "buncha-ai"
# Read from the package rather than typed here: `tests/test_docs_currency.py` requires the version to
# be one number everywhere it is stated, and a catalog header that drifts is a pot nobody can trust.
VERSION = buncha_ai.__version__


def directory_filter(path: str) -> bool:
    """Prune the walk to the corpus.

    Babel calls this with the **absolute** path of each subdirectory it is about to descend into, and
    `extract_from_dir` starts where the mapping file's patterns are relative to — the repository root,
    which contains `.venv`, whose installed packages ship their own templates that would be extracted
    as if they were ours. So keep each corpus root, anything beneath it, and the ancestors the walk has
    to cross to reach it (#537 added the two named Python modules to that set).
    """
    entry = Path(path)
    return any(entry.is_relative_to(root) or root.is_relative_to(entry) for root in CORPUS_ROOTS)


def sources_label() -> str:
    """What `sync` prints as the corpus, in the spelling `babel.cfg` uses."""
    return ", ".join((TEMPLATE_GLOB, *PYTHON_GLOBS))


def parse_error(source: str) -> str | None:
    """The Jinja syntax error in `source`, or None if it parses.

    The environment is built the way `admin/web.py` builds the one every page renders through — the
    i18n extension, and the same block-whitespace settings — so what fails here is what would fail at
    render, not an approximation of it.
    """
    import jinja2

    environment = jinja2.Environment(extensions=["jinja2.ext.i18n"], trim_blocks=True, lstrip_blocks=True)
    try:
        environment.parse(source)
    except jinja2.TemplateSyntaxError as error:  # the template name is the caller's to report
        return f"line {error.lineno}: {error.message}"
    return None


def corpus_parse_errors() -> list[str]:
    """Templates in the corpus that Jinja cannot parse, as `name: error` strings.

    #391, learned the hard way: Babel does not raise when it cannot parse a template, it yields no
    messages from it. A `{% trans name=value trimmed %}` block is a `TemplateSyntaxError` — the flag
    has to come before the variables — and the file it sat in simply stopped contributing ids while
    `sync` printed the previous run's total and 100 % filled, green. The sweep's whole point is that
    the coverage number is a measurement rather than a hope, so the corpus is parsed before it is
    extracted: a template that does not parse is reported, never silently dropped.
    """
    errors = []
    for path in sorted(TEMPLATE_ABS.glob("*.html")):
        error = parse_error(path.read_text(encoding="utf-8"))
        if error:
            errors.append(f"{path.name}: {error}")
    return errors


def extract() -> Catalog:
    """Every translatable message id in the corpus, with the template lines that asked for it."""
    errors = corpus_parse_errors()
    if errors:
        raise ValueError(
            "templates in the corpus do not parse, so Babel would extract nothing from them: "
            + "; ".join(errors)
        )
    with BABEL_CFG.open("r", encoding="utf-8") as handle:
        method_map, options_map = parse_mapping_cfg(handle, filename=str(BABEL_CFG))
    catalog = Catalog(project=PROJECT, version=VERSION)
    for filename, _lineno, message, comments, _context in extract_from_dir(
        str(REPO), method_map, options_map, directory_filter=directory_filter,
    ):
        # A plural `ngettext` site extracts as a `(singular, plural)` tuple; `Catalog.add` keeps both
        # forms and writes the `msgid_plural` a real language's plural rule needs.
        #
        # #789: the reference records **which file** asked for the message, never which line. The line
        # number is generated metadata that moves whenever anything above it in the source moves, so
        # every pair of UI branches disagreed about `:398` vs `:399` for entries neither had touched,
        # and a rebase had to stop and ask. The file is what a reader opens to find a string; the line
        # was never worth a conflict, and Babel writes `#: path` when the line is absent.
        catalog.add(message, auto_comments=comments, locations=[(filename, None)])
    return catalog
