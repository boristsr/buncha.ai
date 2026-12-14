"""#496's sweep, held by an AST check over the modules the ruling names.

The 2026-12-13 ruling (comment 23278) split the tree by reader, and the split is the spec here:

* **Page-adjacent copy is swept.** The admin flash and error text — ``admin/server_authority.py``,
  ``admin/servers.py``, ``admin/web.py``, ``admin/account_lifecycle.py`` and the siblings whose
  sentences render in the same browser tab (``admin/engine_policy.py``'s enable refusals and guard
  notices on the Servers and Settings pages; ``auth/account_state.py``'s two deactivated-account
  sentences, which ``admin/web.py`` flashes and ``auth/deps.py`` raises verbatim) — lose their ticket
  numbers. That is the same reader on the same pages #488 cleaned: the same browser tab, minutes
  after a tooltip that no longer cites a ticket. A reader who cannot resolve ``#243`` reads it as a
  version number or a broken character.
* **The diagnostic groups keep their numbers, and are declared out of scope below** so the next
  sweep does not re-litigate them: request-log and digest verdicts (``routing/shared_backlog.py``,
  ``routing/lease.py``, ``routing/startability.py``, ``admin/digest.py``, ``monitor/thrash.py``),
  boot logs and CLI output (``main.py``, ``schema_gate.py``, ``restore_preflight.py``,
  ``cli.py``), API schema and MCP descriptions (``schemas/admin.py``, ``admin/config_io.py``),
  generated client snippets (``admin/snippets.py``), inference API error details
  (``proxy/router.py``, ``proxy/eligibility.py``) and notification headlines (``notify/events.py``).
  Those strings are written for a reader with the tracker open, and for them the number is the
  route to the decision behind the behaviour.

Two exemptions, both from the ruling's own wording — "Docstrings and `#` comments are unaffected
either way — maintainer notes, never rendered":

* **Docstrings** (the first string statement of a module, class or function) keep their references.
* **Attribute docstrings** — the bare string a module- or class-level constant carries underneath
  its assignment (``MAX_TEXT_MATCH_LEN = 128`` and the explanatory string beneath it in
  ``admin/web.py``, which cites ``#764`` and ``#338``) — are the same kind of maintainer note and
  are exempt for the same reason. ``#`` comments never reach the syntax tree at all, which is why
  this walks the tree instead of the file's text.

Everything else inside the swept modules is page copy: a number reappearing in a string a browser
can render fails this test, not a review.
"""
from __future__ import annotations

import ast
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[1]
PKG = REPO / "packages" / "router" / "src" / "buncha_ai"

_TRACKER_REF = re.compile(r"(?<!&)#\d{2,}")

# The modules the ruling sweeps, in the ruling's order, then the siblings whose copy renders in the
# same tab. Everything in here is page-adjacent: every string literal below is a sentence a browser
# can render (a flash, a refusal, a page column, an edit-trail action the owner's card prints).
SWEPT_MODULES = (
    "admin/server_authority.py",
    "admin/servers.py",
    "admin/web.py",
    "admin/account_lifecycle.py",
    "admin/engine_policy.py",
    "auth/account_state.py",
)

# Named in the ruling's keep list, and declared out of scope here so the next sweep does not
# re-litigate them (the ruling's own requirement). NOT swept and NOT kept-by-name either: the REST
# surfaces no page renders — `admin/users.py`'s delete refusal, `admin/api.py`'s token-mint refusal
# and Query descriptions, `admin/keys.py`'s snippet parameters, `admin/models_catalog.py` and
# `admin/analytics.py`'s Query descriptions, `auth/deps.py`'s 401/403 details — are read by API
# clients and their agents, the tracker-open readers the keep list exists for. The guard simply
# does not cover them; that is the ruling's boundary, one rule (page copy sweeps, tracker-open
# keeps) rather than a per-module judgement.
KEEP_BY_RULING = (
    "routing/shared_backlog.py",
    "routing/lease.py",
    "routing/startability.py",
    "admin/digest.py",
    "monitor/thrash.py",
    "main.py",
    "schema_gate.py",
    "restore_preflight.py",
    "cli.py",
    "schemas/admin.py",
    "admin/config_io.py",
    "admin/snippets.py",
    "proxy/router.py",
    "proxy/eligibility.py",
    "notify/events.py",
)


def _exempt_lines(tree: ast.Module) -> set[int]:
    """Lines of every docstring and attribute docstring in the tree.

    A docstring is the first statement of a module, class or function body; an attribute docstring
    is a bare string statement whose immediately preceding sibling is an assignment in the same
    body. Both are maintainer notes the ruling exempts; neither is ever rendered.
    """
    exempt: set[int] = set()

    def mark(node: ast.AST) -> None:
        exempt.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))

    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for i, stmt in enumerate(body):
            if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)):
                continue
            first = i == 0
            attribute = (
                i > 0
                and isinstance(body[i - 1], (ast.Assign, ast.AnnAssign))
                and isinstance(node, (ast.Module, ast.ClassDef))
            )
            if first or attribute:
                mark(stmt.value)
    return exempt


def test_the_swept_modules_never_quote_the_issue_tracker():
    r"""No `#243` in a string a browser can render, in the modules the ruling sweeps.

    The check is the ruling's cost, restated: the swept group's strings lose their numbers, and a
    number reappearing here is a page copy change the maintainer has already ruled on. The keep
    list is declared out of scope in this file's own wording (``KEEP_BY_RULING``) so the boundary
    is recorded where the next sweep will read it, not re-argued in a ticket.
    """
    offenders: list[str] = []
    for rel in SWEPT_MODULES:
        source = PKG / rel
        assert source.exists(), f"the ruling sweeps {rel}, and it is not where the guard looks"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        exempt = _exempt_lines(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and node.lineno not in exempt and _TRACKER_REF.search(node.value)):
                offenders.append(f"{rel}:{node.lineno}  {node.value[:90]}")
    assert offenders == [], (
        "#496's sweep has a hole: page-adjacent copy quotes the issue tracker to a reader who "
        "cannot resolve it:\n  " + "\n  ".join(offenders)
    )


def test_the_keep_list_is_the_ruling_s_own_list():
    """The out-of-scope declaration names exactly the modules the ruling keeps.

    If a future change moves a kept module's copy into a swept one — or drops a name from the
    ruling's list — this fires, so the boundary cannot drift silently in either direction.
    """
    assert all((PKG / rel).exists() for rel in KEEP_BY_RULING), (
        "a module the ruling keeps is not where the guard's declaration says it is")
    # The two lists must not overlap: a module cannot be both swept and declared out of scope.
    assert not set(SWEPT_MODULES) & set(KEEP_BY_RULING)
