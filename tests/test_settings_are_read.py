"""#717: no settings field is a knob nothing turns.

The maintainer's complaint was that the queuing and priority system "seems to have lots of shadow
implementations without the actual implementation" — surface that looks like behaviour and is not. Two
senses of that are checkable without reading anything by hand, and both were measured for the ticket:

* **code paths nobody calls** — every module-level function in `routing/` and `proxy/router.py`
  (159 of them) was counted against every mention in the package and the tests. Five had none, and all
  five are HTTP route handlers (`cancel_response`, `delete_response`, `retrieve_response`,
  `messages_count_tokens`, `images_variations`), which are wired by a URL rather than a Python call.
  Nothing in the queue path is dead, so there is no guard for this half: a scan that can only pass is
  worth less than the audit recorded on #717.
* **settings nothing reads** — this file. `Settings` is the operator's hands on the router, so a field
  that is stored, shown on the Settings page, documented in `docs/settings.md`, and consulted by
  nothing is exactly the shadow #717 describes. #232 is the precedent: `discovery_interval_seconds`
  and `discovery_interval_s` both existed, neither had a reader, and a deployment that set the pre-rename
  spelling of `DISCOVERY_INTERVAL_SECONDS=900` changed nothing while looking configured. #232 deleted
  both by hand; this test is what stops the next one arriving. (The old variable is described rather than
  quoted because `test_env_prefix_shim.py` forbids the retired prefix in any Python file — prose about it
  is still a spelling of it, and that guard is deliberately blunt.)

Measured on the audit run: **139 fields, 0 unread.** The scan is precise rather than a name search —
a field mentioned only in another module's comment or docstring does not pass, and neither does a field
whose only appearance is its own declaration. Three places are skipped because describing a setting is
not reading it: the `class Settings` body, the ALL_CAPS registry literals in `settings_runtime.py`, and
`settings_catalog.py` and `schemas/` whole (their entire job is to describe every field to operators).
Accessors are deliberately *not* skipped, because that is where some reads live: `config.pii_retention_days()`
is the one read of `deleted_account_pii_retention_days`, and
`settings_runtime.anonymous_access_allowed()` is the read of `allow_anonymous_access` through the
`ANON_KEY` constant. A first pass that skipped those two files whole reported four shadows; all four
were the scan's own blind spot, which is why the exclusion is the declaration and not the file.
"""
from __future__ import annotations

import ast
from pathlib import Path

from buncha_ai.config import Settings

REPO = Path(__file__).resolve().parents[1]
PKG = REPO / "packages" / "router" / "src" / "buncha_ai"

#: Files whose whole content is a description of settings rather than a use of them.
DESCRIPTIVE_FILES = {"settings_catalog.py"}
#: Directory of request/response shapes: they echo a value, they do not act on it.
DESCRIPTIVE_DIRS = {"schemas"}


class _Uses(ast.NodeVisitor):
    """Names a module *uses*, skipping the places a setting is declared.

    A name counts when it is an attribute read (`settings.queue_wait_timeout_s`), a keyword argument
    (`save(queue_per_key_depth=...)`), or a string constant (`getattr(settings, ANON_KEY)` resolves to
    a constant somewhere, and `ANON_KEY = "allow_anonymous_access"` is the constant). Declarations are
    subtracted: the annotated assignments inside `class Settings`, and the ALL_CAPS registry literals
    in `settings_runtime.py` whose keys are every runtime-editable field name by construction. A plain
    ALL_CAPS *string* is kept, because that is how `ANON_KEY` names a field it then reads.
    """

    def __init__(self, *, settings_class: bool, registries: bool) -> None:
        self.names: set[str] = set()
        self._settings_class = settings_class
        self._registries = registries

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if not (self._settings_class and node.name == "Settings"):
            self.generic_visit(node)

    @staticmethod
    def _is_registry_literal(value: ast.expr | None) -> bool:
        return isinstance(value, (ast.Dict, ast.List, ast.Set, ast.Tuple))

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._registries and self._is_registry_literal(node.value) and any(
            isinstance(t, ast.Name) and t.id.isupper() for t in node.targets
        ):
            return
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if (
            self._registries
            and isinstance(node.target, ast.Name)
            and node.target.id.isupper()
            and self._is_registry_literal(node.value)
        ):
            return
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.names.add(node.attr)
        self.generic_visit(node)

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg:
            self.names.add(node.arg)
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.names.add(node.value)
        self.generic_visit(node)


def _uses_in(path: Path) -> set[str]:
    rel = path.relative_to(PKG)
    if rel.name in DESCRIPTIVE_FILES or rel.parts[0] in DESCRIPTIVE_DIRS:
        return set()
    visitor = _Uses(settings_class=rel.name == "config.py", registries=rel.name == "settings_runtime.py")
    visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
    return visitor.names


def _readers() -> dict[str, set[str]]:
    readers: dict[str, set[str]] = {}
    for path in sorted(PKG.rglob("*.py")):
        for name in _uses_in(path):
            readers.setdefault(name, set()).add(str(path.relative_to(PKG)))
    return readers


def test_every_settings_field_is_read_by_something_other_than_its_own_declaration() -> None:
    """A field nobody consults is a knob that does nothing, which is #717's complaint in one line.

    When this fails, the field is not necessarily wrong — but it has to be either wired to a decision
    or deleted, the way #232 deleted its two. Leaving it in place while an operator can set it, the
    Settings page can save it, and `docs/settings.md` can explain it is the state #717 was filed about.
    """
    readers = _readers()
    fields = list(Settings.model_fields)
    assert len(fields) > 100, (
        f"the scan sees only {len(fields)} settings fields; if the package moved, this test is vacuous"
    )
    unread = sorted(f for f in fields if f not in readers)
    assert not unread, (
        "these settings are declared, described and saveable, and no router code reads them: "
        f"{unread}. Wire each one to the behaviour it names, or remove it and record the removal in "
        "`docs/settings.md` the way #232's two discovery-interval fields were removed."
    )


def test_the_scan_finds_the_reads_a_loose_name_search_would_invent() -> None:
    """The guard's own strictness, checked on source written for the purpose.

    A comment that names a setting, and a declaration of it, are the two things a grep-based check
    would accept and a reader would reject. This is the difference between a guard that keeps #232 from
    coming back and one that quietly passes it again.
    """
    source = (
        "# queue_wait_timeout_s is what an operator would set, says this comment.\n"
        "class Settings:\n"
        "    queue_wait_timeout_s: float = 600.0\n"
        "RUNTIME_SETTINGS = {\"queue_per_key_depth\": (int, 1, None)}\n"
        "DESCRIPTIVE = {\"model_lease_s\": \"the lease\"}\n"
    )
    visitor = _Uses(settings_class=True, registries=True)
    visitor.visit(ast.parse(source))
    for invented in ("queue_wait_timeout_s", "queue_per_key_depth", "model_lease_s"):
        assert invented not in visitor.names, f"{invented} was counted from a comment or a declaration"

    # And the positive control: the same field, actually read, is counted.
    read = _Uses(settings_class=True, registries=True)
    read.visit(ast.parse("def f(settings):\n    return settings.queue_wait_timeout_s\n"))
    assert "queue_wait_timeout_s" in read.names


def test_the_queue_settings_are_read_where_the_queue_decides() -> None:
    """The fields #717 is about specifically, at the place that decides admission.

    `test_every_settings_field_is_read_...` would pass on a field read by anything anywhere, including
    somewhere that never runs for the queue. These four are the queue's own knobs, so the assertion is
    that `routing/scheduler.py` — the thing that admits, queues and refuses — is one of their readers.
    """
    readers = _readers()
    for field in (
        "queue_global_depth",
        "queue_per_key_depth",
        "queue_wait_timeout_s",
        "family_affinity_max_wait_s",
    ):
        assert "routing/scheduler.py" in readers.get(field, set()), (
            f"{field} is no longer read by routing/scheduler.py; either the queue moved, in which "
            "case point this test at where it went, or the knob stopped doing anything — which is #717."
        )
