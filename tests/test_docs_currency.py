"""#291: documentation currency as a guard the suite runs, not an event someone remembers.

The maintainer's ask on #109 (2026-10-31) was that doc-currency reviews become *"an ongoing thing,
somewhat regular, especially before releases"*. #109 has since landed two passes, both by hand — the
right method for prose and the wrong one for anything derivable, because a hand-counted number drifts
again the same way it was counted. #291's half is the derivable part: every claim below is read from
the running app, the registry, the packaged metadata or the CLI, so a change that moves a documented
fact without updating its document fails here.

Each guard is also shown to **fail** on a doctored document. A matcher written against today's docs
proves nothing otherwise — that is the direction the ticket calls out, and #280's real find was a guide
naming `GET /admin/api/v1/live`, a path that answered 404.

Three traps were measured before writing these, and each is asserted as a fact here so a later
"simplification" cannot re-introduce it:

* **Parameter names differ between the schema and the guide.** `docs/api.md` writes
  `GET /v1/responses/{id}` where the schema says `{response_id}` and `GET /v1/models/{model}` where it
  says `{model_id}`. Matching the schema's literal strings reports three documented endpoints as
  undocumented. Every path here is compared with its `{…}` segments collapsed.
* **Runtime keys are not template literals.** The Settings page renders its cards from
  `settings_catalog.py`, so most runtime keys appear in no `.html` file; grepping templates would be
  red while the page is fine.
* **MCP tools are documented with their signature.** `docs/mcp.md` writes
  `` `list_servers(deleted="active")` ``, so a naive search for `` `list_servers` `` reports most tools
  missing. The guard matches the signature form the table actually uses.

What stays a human read is prose, and `docs/development.md`'s currency step says so: this file checks
that the step and the release procedure still exist, not that their sentences are good.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import re
import tomllib
from pathlib import Path
from typing import Any

import httpx
from fastapi.routing import APIRoute, APIWebSocketRoute

from buncha_ai import __version__, cli, settings_catalog
from buncha_ai.admin.mcp_endpoint import MCP_PATH
from buncha_ai.auth.serializers import FLASH_SALT, SESSION_SALT
from buncha_ai.config import Settings
from buncha_ai.main import app
from buncha_ai.settings_runtime import RUNTIME_SETTINGS, env_var_name
from buncha_ai_cli import cli as buncha_cli
from buncha_ai_cli import launch as cli_launch
from buncha_ai_mcp.client import RouterClient
from buncha_ai_mcp.server import build_server

REPO = Path(__file__).resolve().parents[1]
ADMIN_GUIDE = REPO / "docs" / "admin-api.md"
PROXY_GUIDE = REPO / "docs" / "api.md"
MCP_GUIDE = REPO / "docs" / "mcp.md"
DEPLOYMENT = REPO / "docs" / "deployment.md"
REFERENCE = REPO / "docs" / "settings.md"
SECURITY = REPO / "docs" / "security.md"
DEVELOPMENT = REPO / "docs" / "development.md"
AUTHENTICATION = REPO / "docs" / "authentication.md"
ROUTING = REPO / "docs" / "routing.md"
ENV_EXAMPLE = REPO / ".env.example"
AGENTS = REPO / "AGENTS.md"
SELF_HOST_HTTPS = REPO / "docs" / "self-host-https.md"
# Test files, not documents: #879's guard reads the settings pair each one hardcodes, because those
# files are `slow` and the inner loop therefore never checks their copies of the count. Both copies
# exist (same test name); the guard has to watch every one, or the unwatched copy goes stale exactly as
# #1170 found it had (`test_account_self_delete.py` at (148, 123) while the registry read (151, 126)).
ACCOUNT_GATE_TEST = REPO / "tests" / "test_account_disable_gate.py"
ACCOUNT_SELF_DELETE_TEST = REPO / "tests" / "test_account_self_delete.py"
SLOW_SETTINGS_PAIR_TESTS = (ACCOUNT_GATE_TEST, ACCOUNT_SELF_DELETE_TEST)
TUNNEL_AGENT = REPO / "docs" / "tunnel-agent.md"

ADMIN_PREFIX = "/admin/api/v1"
PROXY_PREFIX = "/v1"
HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
# The proxy's catch-all door: it answers every unmatched `/v1/...` with the OpenAI 404 envelope
# (#233's `endpoint_not_supported`), so it is not an endpoint and no guide lists it as one.
CATCH_ALL = "/v1/{}"
# The section whose whole purpose is naming `/v1` paths the router does **not** serve. The reverse
# guard reads it, because a guide that promises an endpoint the app lacks is the drift it exists to
# catch — and a guide that honestly says "not implemented" is not drift.
NOT_IMPLEMENTED_HEADING = "## 2. Not implemented"
_OPERATION = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+`?(/[A-Za-z0-9_{}./-]+)")
_CONVERTER = re.compile(r"\{([^}:]+):[^}]+\}")
# Spelled-out counts, for the one place a guide writes a number as a word.
_NUMBER_WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five"}


# --------------------------------------------------------------------------- the two matchers
def shape(path: str) -> str:
    """The path with its parameter names collapsed: `{model_id}`, `{model}` and `{id}` are one shape."""
    return re.sub(r"\{[^}]*\}", "{}", _CONVERTER.sub(r"{\1}", path.rstrip("/")))


def named_operations(text: str, prefix: str) -> set[tuple[str, str]]:
    """Every ``METHOD `/path``` a guide writes under `prefix`, shapes normalised.

    Deliberately method-aware rather than path-only: a guide that names `GET /admin/api/v1/users` does
    not document the `POST` beside it, and a path-level check would call that covered.
    """
    return {(m.group(1), shape(m.group(2)))
            for m in _OPERATION.finditer(text) if m.group(2).startswith(prefix)}


def flatten(node: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """Every route under `node`, unwrapping FastAPI's include wrappers (#242's technique).

    `_IncludedRouter` keeps its children on `original_router` and its prefix on `include_context`, so a
    walk over `app.routes` alone sees 23 entries and none of the app's actual paths.
    """
    out: list[tuple[str, Any]] = []
    for route in getattr(node, "routes", []):
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            out.extend(flatten(included, prefix + getattr(context, "prefix", "")))
        else:
            out.append((prefix + route.path, route))
    return out


def served_operations(prefix: str, *, exclude_shapes: frozenset[str] = frozenset()) -> set[tuple[str, str]]:
    """Every HTTP method the app really offers under `prefix`, read off the route tree.

    The route tree rather than `/openapi.json`, because a route declared `include_in_schema=False` is
    still a route an operator can reach, and the guide's promise is about behaviour.
    """
    return {(method, shape(path))
            for path, route in flatten(app) if path.startswith(prefix)
            for method in (getattr(route, "methods", None) or set()) & HTTP_METHODS
            if isinstance(route, APIRoute) and shape(path) not in exclude_shapes}


def websocket_paths() -> set[str]:
    """Paths served as WebSocket upgrades — invisible to the OpenAPI schema, and real (#100)."""
    return {shape(path) for path, route in flatten(app) if isinstance(route, APIWebSocketRoute)}


def not_implemented_paths(text: str) -> set[str]:
    """The `/v1` paths a guide declares unsupported, from its own "Not implemented" section."""
    start = text.index(NOT_IMPLEMENTED_HEADING)
    end = text.find("\n## ", start + len(NOT_IMPLEMENTED_HEADING))
    section = text[start: end if end != -1 else len(text)]
    return {shape(match.group(1)).removesuffix("/{}")
            for match in re.finditer(r"(/v1/[A-Za-z0-9_/{}-]+)", section)}


# --------------------------------------------------------------------------- admin REST surface
def test_every_admin_operation_the_app_offers_is_named_in_the_rest_guide() -> None:
    """The forward direction: a route that ships with no entry in `docs/admin-api.md` is red."""
    served = served_operations(ADMIN_PREFIX)
    named = named_operations(ADMIN_GUIDE.read_text(encoding="utf-8"), ADMIN_PREFIX)
    missing = sorted(served - named)
    assert missing == [], f"{len(missing)} admin operations are undocumented: {missing}"
    assert served, "the guard read nothing: no admin operation found on the app"


def test_the_rest_guide_names_no_admin_operation_the_app_does_not_offer() -> None:
    """The reverse direction, which is the half #280 needed (#291).

    The guide's own text is the claim under test here. `GET /admin/api/v1/live` is the historical find:
    a documented route that answered 404, invisible to a forward-only check.
    """
    served = served_operations(ADMIN_PREFIX)
    named = named_operations(ADMIN_GUIDE.read_text(encoding="utf-8"), ADMIN_PREFIX)
    invented = sorted(named - served)
    assert invented == [], f"the guide documents operations that do not exist: {invented}"


def test_the_route_guard_fails_on_a_doctored_rest_guide() -> None:
    """Non-vacuity, both ways: dropping a route hides it, inventing one is reported.

    `GET /admin/api/v1/engine-keys` is dropped from a copy of the real guide, and
    `GET /admin/api/v1/live` — #280's actual find — is added to it.
    """
    text = ADMIN_GUIDE.read_text(encoding="utf-8")
    served = served_operations(ADMIN_PREFIX)
    target = ("GET", shape("/admin/api/v1/engine-keys"))
    assert target in named_operations(text, ADMIN_PREFIX), "the fixture lost its subject"
    stripped = "\n".join(line for line in text.splitlines() if "GET /admin/api/v1/engine-keys" not in line)
    assert len(stripped) < len(text)
    assert target in served - named_operations(stripped, ADMIN_PREFIX), (
        "the matcher still finds a route the document no longer names, so it is not reading the document"
    )
    doctored = text + "\n- `GET /admin/api/v1/live` — a route nobody implemented\n"
    assert ("GET", shape("/admin/api/v1/live")) in named_operations(doctored, ADMIN_PREFIX) - served, (
        "a fabricated route passes the reverse check, so the check cannot find #280's kind of drift"
    )


# --------------------------------------------------------------------------- proxy surface
def test_every_v1_endpoint_the_app_serves_is_named_in_the_proxy_guide() -> None:
    """`docs/api.md` §1 is the surface an OpenAI client codes against; the catch-all is not an endpoint."""
    served = served_operations(PROXY_PREFIX, exclude_shapes=frozenset({CATCH_ALL}))
    named = named_operations(PROXY_GUIDE.read_text(encoding="utf-8"), PROXY_PREFIX)
    missing = sorted(served - named)
    assert missing == [], f"{len(missing)} /v1 endpoints are undocumented: {missing}"


def test_the_proxy_guard_fails_on_a_dropped_surface_row() -> None:
    """Non-vacuity for the forward direction: a surface row deleted from §1 is reported missing."""
    text = PROXY_GUIDE.read_text(encoding="utf-8")
    served = served_operations(PROXY_PREFIX, exclude_shapes=frozenset({CATCH_ALL}))
    target = ("POST", shape("/v1/moderations"))
    assert target in served and target in named_operations(text, PROXY_PREFIX)
    stripped = "\n".join(line for line in text.splitlines() if "`POST /v1/moderations`" not in line)
    assert len(stripped) < len(text), "the fixture's subject is not a row of its own"
    assert target in served - named_operations(stripped, PROXY_PREFIX), (
        "the matcher still finds an endpoint the guide no longer lists"
    )


def test_the_proxy_guide_promises_no_v1_endpoint_the_app_lacks() -> None:
    """A `/v1` path with a method in front of it must be served, be the WebSocket, or be declared out.

    The two allowances are read from the app and the document rather than hard-coded: `/v1/realtime` is
    a `APIWebSocketRoute` (#100), so no schema entry exists for it, and everything in §2 is a path the
    guide says the router does not support.
    """
    text = PROXY_GUIDE.read_text(encoding="utf-8")
    served = served_operations(PROXY_PREFIX, exclude_shapes=frozenset({CATCH_ALL}))
    allowed = websocket_paths() | not_implemented_paths(text)
    claimed = named_operations(text, PROXY_PREFIX)
    invented = sorted(c for c in claimed if c not in served and c[1] not in allowed)
    assert invented == [], f"the proxy guide offers endpoints the app does not have: {invented}"


def test_the_not_implemented_table_stays_true() -> None:
    """The other direction for §2: a path declared unsupported must still be unsupported.

    A path that later gains a route while staying in that table tells a client it cannot do something the
    router now does — which reads to the SDK as a provider limitation, not as a router change.
    """
    text = PROXY_GUIDE.read_text(encoding="utf-8")
    # HTTP only: §2's closing sentence also mentions the realtime path's *audio wire*, and that path
    # is a WebSocket upgrade rather than an endpoint the table declares out (#100).
    served = {path for _method, path in served_operations(PROXY_PREFIX)}
    declared = not_implemented_paths(text)
    assert declared, "the guide lost its 'Not implemented' section, so the guard has nothing to check"
    live = sorted(p for p in declared if p in served)
    assert live == [], f"declared unsupported but served: {live}"


def test_matching_on_the_schema_literal_spelling_would_call_documented_endpoints_missing() -> None:
    """The trap this file is written around, measured rather than asserted in prose."""
    text = PROXY_GUIDE.read_text(encoding="utf-8")
    literal_misses = sorted({shape(path) for path, route in flatten(app)
                             if path.startswith(PROXY_PREFIX) and isinstance(route, APIRoute)
                             and shape(path) != CATCH_ALL and path not in text})
    assert literal_misses, ("the guide now spells every /v1 path exactly as the schema does — at which "
                            "point the shape-based matcher is still correct, but this measurement is "
                            "the reason it was written")
    named = {p for _m, p in named_operations(text, PROXY_PREFIX)}
    assert all(path in named for path in literal_misses), literal_misses


# --------------------------------------------------------------------------- settings documentation
def boot_only_fields() -> list[str]:
    return [key for key in Settings.model_fields if key not in RUNTIME_SETTINGS]


@contextlib.contextmanager
def label_removed(key: str):
    """Un-catalogue one runtime key, as a contributor who added the field and forgot the entry would.

    Restored on the way out, because `settings_catalog` is the module the page imports and a test that
    left a label missing would break the next one that renders it.
    """
    label = settings_catalog.SETTING_LABELS.pop(key)
    try:
        yield
    finally:
        settings_catalog.SETTING_LABELS[key] = label


def settings_page_gaps() -> list[str]:
    """Every way the Settings page could fail to render a runtime key, as problem strings.

    Split out of the guard so the non-vacuity test can break the catalog and see the gap reported —
    a catalog entry removed by a key added without one is exactly what this catches.
    """
    problems: list[str] = []
    for key in RUNTIME_SETTINGS:
        if key not in settings_catalog.SETTING_LABELS:
            problems.append(f"{key} has no display label")
        if not settings_catalog.SETTING_MEANINGS.get(key):
            problems.append(f"{key} has no meaning line")
        if not settings_catalog.placement(key).startswith("Settings page"):
            problems.append(f"{key} is placed somewhere other than a page card")
    for key in sorted(set(settings_catalog.SETTING_LABELS) - set(RUNTIME_SETTINGS)):
        problems.append(f"{key} has a page label but is not runtime-editable")
    return sorted(problems)


def undocumented_boot_only(deployment_text: str | None = None) -> list[str]:
    """Boot-only fields an operator could not find in the deployment guide (#291's env-name guard).

    Named, not tabulated: `docs/settings.md`'s ownership table says deployment.md carries the
    boot-only settings an operator is *expected* to set and `docs/settings.md` carries all of them
    (#303's answer), so requiring a table row for `bootstrap_admin_password` would demand the guide
    repeat a row it deliberately leaves to the reference. What must not happen is a boot-only field
    whose variable name appears nowhere an operator looks.

    The legitimate exception is derived rather than asserted: `settings_catalog.DERIVED_FLAGS` is
    startup state the router reports rather than a value anyone sets, and those rows say so in
    `docs/settings.md` instead of earning an environment row they would lie about.
    """
    deployment = DEPLOYMENT.read_text(encoding="utf-8") if deployment_text is None else deployment_text
    return sorted(key for key in boot_only_fields()
                  if key not in settings_catalog.DERIVED_FLAGS
                  and f"`{env_var_name(key)}`" not in deployment)


def guide_files() -> list[Path]:
    """Every document a contributor may leave stale, including the agent-facing ones."""
    return [*sorted((REPO / "docs").glob("*.md")), AGENTS, REPO / "README.md"]


# #335: `docs/routing.md` is the routing **current state**, and #309 is its decision history. The
# derivable half of that split is guarded here — the file's shape, the knobs it names, and the fact
# that behaviour citations point at the file rather than at a ticket body nobody can diff.
ROUTING_HEADINGS = (
    "# Routing, queueing and prioritisation — the current state",
    "## 2. The words the router uses about what it knows",
    "## 4. Eligibility — who may serve this request",
    "## 5. Ordering — who is tried first",
    "## 6. Admission and queueing",
    "## 7. Warm handoff on a single-model engine",
    "## 8. Upstream call, failover, and the caller leaving",
    "## 11. Rules that are policy, not tuning",
    "## 12. Approved, and not built",
    "## 13. Knobs on this path",
)

# The Settings-page cards whose knobs shape a routing decision (`settings_catalog.ROUTING_GROUPS`).
# `logging`, `retention` and `security` are deliberately absent: they shape what the router records and
# who may sign in, not which server a request goes to. A key added to one of the eight below must be
# written into the routing document, because that file is what an agent reads before changing routing.
ROUTING_CARDS = frozenset({
    "queueing", "conversation", "residency", "pinflip", "warm", "health", "upstream", "scoring",
})

_KNOB_ROW_RE = re.compile(r"^\| `([a-z][a-z0-9_]+)` \| `([^`]+)` \|")


def routing_knobs(text: str | None = None) -> dict[str, str]:
    """The knob table in `docs/routing.md` §13: every routing-shaping setting with its stated default.

    Only the table is read. Prose mentions a key in a sentence without a default, and a guard that
    demanded a default beside every mention would be a guard on punctuation rather than on facts.
    """
    routing = ROUTING.read_text(encoding="utf-8") if text is None else text
    knobs = {
        match.group(1): match.group(2)
        for line in routing.splitlines()
        if (match := _KNOB_ROW_RE.match(line)) is not None
    }
    assert knobs, "docs/routing.md has no knob table, which would make its default guard vacuous"
    return knobs


def default_text(value: object) -> str:
    """How `docs/routing.md` spells a default: `false`, `256`, `0.25`, and `60` rather than `60.0`.

    One float-integral spelling (no trailing `.0`) is deliberate. The document lists sixty knobs and a
    reader compares two of them; `60` and `60.0` in the same table read like two different numbers, and
    #227's lesson is that a stated number is only worth what its reader can trust.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def test_the_routing_document_exists_with_the_sections_a_request_travels() -> None:
    """#335: the current routing state lives in git, in request order, not in a ticket body.

    #309 carried the current state in its body for two days and one of its maintainer answers cited a
    comment that does not exist. A ticket body has no diff and no review; a file in git drifts as a
    diff, reviewed beside the code that moved it. These assertions are about the file's shape — the
    sections in the order a request travels them — because that ordering is the whole promise the
    document makes to a reader trying to find where their request stopped.
    """
    assert ROUTING.exists(), "docs/routing.md is gone: the routing current state has nowhere to live"
    routing = ROUTING.read_text(encoding="utf-8")
    for heading in ROUTING_HEADINGS:
        assert heading in routing, f"docs/routing.md has lost the section {heading!r}"

    positions = [routing.index(heading) for heading in ROUTING_HEADINGS]
    assert positions == sorted(positions), (
        "docs/routing.md's sections are out of request order: eligibility must come before ordering, "
        "ordering before admission, admission before the warm handoff and the upstream call"
    )

    # The split with #309 has to be stated in both directions, or the two halves overlap and the file
    # becomes a second source of truth — the bug #335 exists to remove.
    assert "#309" in routing, "the file does not point at the ticket that holds the decision history"
    assert "docs/api.md" in routing, (
        "the file must hand the caller-visible refusal shapes to docs/api.md rather than restating them"
    )
    assert "unmeasured" in routing and "supported" in routing and "unsupported" in routing, (
        "the verdict vocabulary has exactly one home, and it is this file (#309's §3)"
    )


def test_every_knob_the_routing_document_names_exists_and_is_stated_with_its_live_default() -> None:
    """The forward guard: a knob named in the routing document is a knob that exists, at that default.

    `docs/routing.md` states a default beside every knob in its table, so a default that moves without
    the document saying so is a lie an agent will route against — #291's failure mode, aimed at the
    file that shapes routing decisions rather than at the operator guide.
    """
    fields = Settings.model_fields
    stale = sorted(f"{key}={stated!r} but the router runs {default_text(fields[key].default)!r}"
                   for key, stated in routing_knobs().items()
                   if key in fields and stated != default_text(fields[key].default))
    assert stale == [], f"docs/routing.md states defaults that are not the shipped ones: {stale}"


def test_the_routing_document_names_no_key_the_catalog_lacks() -> None:
    """The reverse guard: a setting name in the document that nothing reads.

    A routing document that names a renamed or invented key is worse than an operator guide that does,
    because its reader is someone changing routing: they will code against the name, and #66's whole
    discipline is that a name nobody defines must not become a fact.
    """
    invented = sorted(set(routing_knobs()) - set(Settings.model_fields))
    assert invented == [], f"docs/routing.md names settings that do not exist: {invented}"


def test_every_knob_on_a_routing_card_is_named_in_the_routing_document() -> None:
    """Completeness: the Settings-page routing cards and the routing document cover the same keys.

    The cards are the catalog's own claim about which knobs shape a routing decision
    (`settings_catalog.ROUTING_GROUPS`), so they are the list to read rather than a hand-written one
    that drifts — #291's rule that every guard read a live source instead of a counted number. A new
    routing setting that lands without a line in `docs/routing.md` is exactly the silent gap this
    catches: the page shows it, the guide never mentions it, and an agent changing routing never learns
    it exists.
    """
    card_keys = {key for group in settings_catalog.ROUTING_GROUPS
                 if group[0] in ROUTING_CARDS for key in group[3]}
    assert card_keys, "no routing card was matched, which would make this guard vacuous"
    missing = sorted(card_keys - set(routing_knobs()))
    assert missing == [], f"routing settings with no line in docs/routing.md: {missing}"


def test_the_routing_document_guard_fails_on_a_stale_default_and_a_missing_knob() -> None:
    """Non-vacuity (#291's rule): the guards must report a document that has drifted.

    One edit, two reports: a default changed and a knob deleted. A matcher that passes on a stale file
    is the failure #291 was written against, and `docs/routing.md` is the file where a stale number is
    most costly, because its reader is the person rewriting routing.
    """
    routing = ROUTING.read_text(encoding="utf-8")
    knobs = routing_knobs()
    probe_key = next(k for k in knobs if k in Settings.model_fields and knobs[k] != "0")

    moved = routing.replace(f"| `{probe_key}` | `{knobs[probe_key]}` |",
                            f"| `{probe_key}` | `999999` |", 1)
    assert moved != routing, "the probe could not edit the knob table"
    stale = [key for key, stated in routing_knobs(moved).items()
             if key in Settings.model_fields and stated != default_text(Settings.model_fields[key].default)]
    assert stale == [probe_key], f"the default guard missed the changed default: {stale}"

    removed = routing.replace(f"| `{probe_key}` | `{knobs[probe_key]}` |", "", 1)
    assert probe_key not in routing_knobs(removed), "the knob table still lists a deleted row"
    card_keys = {key for group in settings_catalog.ROUTING_GROUPS
                 if group[0] in ROUTING_CARDS for key in group[3]}
    gap = card_keys - set(routing_knobs(removed))
    if probe_key in card_keys:
        assert gap == {probe_key}, f"the completeness guard missed the deleted knob: {gap}"


def test_a_behaviour_citation_in_the_code_points_at_the_document_not_the_ticket() -> None:
    """The tested half of #335's split: code cites `docs/routing.md`, history stays on #309.

    Four citations read *"#309 §4.5"* and *"log entry 2 on #309"* before this move — a reader who
    followed one into a ticket body found prose with no diff, no review, and (twice) a comment
    reference that had drifted. Behaviour citations now name the file; #309 keeps its name only where
    the point genuinely is the history.
    """
    for path in (REPO / "packages/router/src/buncha_ai/proxy/router.py",
                 REPO / "tests/test_start_now_admission.py",
                 REPO / "tests/test_backlog_reader.py"):
        text = path.read_text(encoding="utf-8")
        assert "#309 §" not in text and "#309's log entry" not in text, (
            f"{path.name} cites the ticket body for behaviour again: #309 is the history, "
            "docs/routing.md is the current state"
        )
    assert "docs/routing.md" in (REPO / "packages/router/src/buncha_ai/proxy/router.py").read_text(
        encoding="utf-8"
    ), "the dispatch walk no longer points a reader at the routing document"


def test_the_operating_guide_points_at_the_routing_document_before_routing_changes() -> None:
    """AGENTS.md must name `docs/routing.md`, or an unattended run discovers it by grep (#335).

    Today an agent working on routing reads `docs/api.md` and finds #309 by searching. The pointer is
    what makes "read the current state, then the history, before changing routing" the default path
    instead of an accident — and the `decision` label keeps being the maintainer's signal, untouched.
    """
    guide = AGENTS.read_text(encoding="utf-8")
    assert "docs/routing.md" in guide, "AGENTS.md no longer names the routing current-state file"
    assert "#309" in guide, "the guide no longer names the ticket that holds the decision history"
    routing = ROUTING.read_text(encoding="utf-8")
    assert "AGENTS.md" in routing, (
        "the routing document must point at the guide whose triage rule says a reversal needs the "
        "maintainer, or a reader of the file alone never learns the boundary"
    )


def test_the_release_procedure_carries_the_routing_document_step() -> None:
    """The release procedure gains the one step #335 adds, and it has to say both halves.

    "Routing behaviour moved ⇒ `docs/routing.md` is rewritten in the same commit and #309 gets a log
    entry" is the discipline that keeps the file and the history from diverging, and it belongs in the
    release procedure because a release is the moment someone reads the routing document.
    """
    development = DEVELOPMENT.read_text(encoding="utf-8")
    assert "docs/routing.md" in development, "the contributing guide no longer mentions the routing file"
    release = _section(development, "## Releasing a version")
    assert "docs/routing.md" in release, "the release procedure lost the routing-document step"
    assert "#309" in release, "the release procedure lost the decision-history ticket the step names"


NON_SETTINGS_HEADING = "### Names that look like settings but are not"


def declared_non_settings(text: str | None = None) -> set[str]:
    """`BUNCHA_AI_*` names deployment.md declares are read by something other than `Settings`."""
    deployment = DEPLOYMENT.read_text(encoding="utf-8") if text is None else text
    start = deployment.index(NON_SETTINGS_HEADING)
    end = deployment.find("\n### ", start + len(NON_SETTINGS_HEADING))
    names = {match.group(1) for match in
             re.finditer(r"`(BUNCHA_AI_[A-Z0-9_]+)`", deployment[start:end])}
    assert names, f"deployment.md lost {NON_SETTINGS_HEADING!r}"
    return names


def table_named_variables(deployment_text: str | None = None) -> set[str]:
    """`BUNCHA_AI_*` names inside `docs/deployment.md`'s tables — the half it claims to own."""
    deployment = DEPLOYMENT.read_text(encoding="utf-8") if deployment_text is None else deployment_text
    return {match.group(1) for line in deployment.splitlines() if line.startswith("| `")
            for match in re.finditer(r"`(BUNCHA_AI_[A-Z0-9_]+)`", line)}


def test_every_runtime_setting_is_renderable_by_the_settings_page() -> None:
    """The catalog is the page's source; a runtime key with no label or meaning cannot be shown.

    Checked against `settings_catalog`, never against the templates — see the measurement below.
    """
    assert settings_page_gaps() == []


def test_most_runtime_keys_appear_in_no_template_so_a_template_grep_would_lie() -> None:
    """#291's measured reason for reading the catalog: the page is generated from it."""
    templates = "\n".join(p.read_text(encoding="utf-8")
                          for p in (REPO / "packages/router/src/buncha_ai/templates").glob("*.html"))
    absent = [key for key in RUNTIME_SETTINGS if key not in templates]
    assert len(absent) > len(RUNTIME_SETTINGS) // 2, (
        "the Settings page stopped being catalog-driven; if these literals really moved into the "
        "templates, this guard's premise changed and the check should move with it"
    )


def test_the_page_guard_fails_on_a_key_the_catalog_lost() -> None:
    """Non-vacuity: a settings field added without a catalogue line is the case this catches."""
    victim = sorted(RUNTIME_SETTINGS)[0]
    with label_removed(victim):
        assert settings_page_gaps() == [f"{victim} has no display label"]


def test_every_boot_only_setting_is_an_env_row_or_declared_startup_state() -> None:
    """A field you can only set in the environment has to be findable in the environment guide (#291)."""
    assert undocumented_boot_only() == []

    assert set(boot_only_fields()) >= settings_catalog.DERIVED_FLAGS, (
        "a derived startup flag is runtime-editable, so it is not startup state"
    )
    reference = REFERENCE.read_text(encoding="utf-8")
    for key in settings_catalog.DERIVED_FLAGS:
        assert f"| `{key}` |" in reference, f"{key} is in neither document"
        assert "startup state" in reference.split(f"| `{key}` |", 1)[1].split("\n", 1)[0]


def test_the_environment_table_names_no_variable_that_does_not_exist() -> None:
    """The reverse direction for the environment table: a name there is a promise to an operator.

    Deployment.md's tables name 36 variables today — boot-only ones and the runtime keys an operator
    is pointed at. Any of them being a misspelling is the failure mode the guide itself warns about:
    `env_file` ignores unknown names, so a typo in a guide becomes a deployment that quietly runs on
    the default forever.
    """
    named = table_named_variables()
    assert named, "deployment.md has no variable rows to check, which would make this vacuous"
    fields = {"BUNCHA_AI_" + name.upper() for name in Settings.model_fields}
    invented = sorted(named - fields - declared_non_settings())
    assert invented == [], f"the guide's tables name variables nothing reads: {invented}"


def test_the_env_guide_guard_fails_on_a_secret_it_never_names() -> None:
    """Non-vacuity: #293's `BUNCHA_AI_PII_SECRET` is a boot-only secret this guard insists on."""
    text = DEPLOYMENT.read_text(encoding="utf-8")
    stripped = "\n".join(line for line in text.splitlines()
                         if "BUNCHA_AI_PII_SECRET" not in line)
    assert len(stripped) < len(text), "the vault secret is named nowhere in deployment.md to begin with"
    assert undocumented_boot_only(stripped) == ["pii_secret"], (
        "deleting every mention of the vault secret left it looking documented"
    )
    assert undocumented_boot_only() == [], "the real guide should not trip it"


# --------------------------------------------------------------------------- the one-replica rule (#970)
def test_every_per_minute_guard_is_named_in_the_multi_worker_paragraph() -> None:
    """#970: the deployment guide counts the guards a second worker would duplicate.

    Every `*_per_min` setting is a counter in a process-local dictionary — the failed-sign-in guard, the
    three `/v1` buckets, the two sign-up caps, the identify door (#793), the password re-verification
    door (#954), the notification storm guard. The one-replica rule is stated in terms of that list, so
    a guard added without a line there leaves the paragraph reading complete while the budget an
    attacker gets from a second worker is unstated for the newest guard — the exact shape that makes a
    "supported: single replica" note quietly stop being true.
    """
    keys = sorted(name for name in Settings.model_fields if name.endswith("_per_min"))
    assert keys, "no per-minute setting exists, so this guard needs a different subject"
    text = DEPLOYMENT.read_text(encoding="utf-8")
    start = text.index("**One replica is also what makes every rate guard hold")
    # The section is the marker's paragraph plus its bullet list, and the next section also opens with
    # a bold run, so `\n\n**` is where this one ends.
    paragraph = text[start:text.index("\n\n**", start)]
    missing = [key for key in keys if key not in paragraph]
    assert missing == [], f"guards not named in the multi-worker paragraph: {missing}"


# --------------------------------------------------------------------------- logout semantics (#966)
def test_both_guides_describe_both_sign_out_operations() -> None:
    """#966, #1021: current-browser sign-out and all-browsers sign-out are two distinct operations."""
    auth_text = AUTHENTICATION.read_text(encoding="utf-8")
    sec_text = SECURITY.read_text(encoding="utf-8")
    assert "There are two sign-out operations" in auth_text
    assert "Sign out all browsers" in auth_text and "Sign out all browsers" in sec_text
    assert "sessions_invalidated_at" in auth_text and "sessions_invalidated_at" in sec_text
    assert "Logout deletes the cookie locally." not in auth_text
    bullet = auth_text[auth_text.index("There are two sign-out operations"):][:1200]
    for revocation in ("password change", "deletion", "session epoch", "session_secret"):
        assert revocation in bullet, f"{revocation} is not named in the logout statement"
    assert "#1021" in bullet



# --------------------------------------------------------------------------- the agent's frame rule (#960)
def test_the_agent_guide_says_what_a_frame_may_name() -> None:
    """#960: what the agent will dial is a rule an operator reads before pointing a machine at a router.

    §7 is that reading, so the guide and the client have to agree on two things the prose cannot be
    trusted to keep current: the verb set a frame may use, and the refusal code the agent answers with.
    A guide that names a code the client never sends, or a wider verb set than the one the client
    accepts, is exactly the drift this file exists to catch — and it is the sentence someone uses to
    decide whether to trust a router they do not operate.
    """
    from buncha_ai_tunnel.client import ENGINE_METHODS

    client = (REPO / "packages/tunnel" / "src" / "buncha_ai_tunnel" / "client.py").read_text(encoding="utf-8")
    text = TUNNEL_AGENT.read_text(encoding="utf-8")

    listed = set(text.split("outside `")[1].split("`")[0].split())
    assert listed == set(ENGINE_METHODS), (
        f"the guide's verb set differs from the client's: {sorted(listed ^ set(ENGINE_METHODS))}"
    )
    for code in ("bad_request_frame", "handshake_refused", "bad_frame", "body_too_large",
                 "too_many_requests"):
        assert code in text, f"the guide does not name {code}"
        assert f'"{code}"' in client, f"the client does not emit {code}, so the guide is promising it"


def test_the_proxy_guide_says_what_a_res_head_may_name() -> None:
    """#960: the head bounds an agent author codes against belong to the two relay layers.

    `docs/api.md` states which status a `res` head may carry and what bytes a header name and value may
    hold. Those are not house style: httpx encodes header values as ASCII, and uvicorn writes headers
    through h11, which refuses a value with CR or LF and a status outside 200-999. A guide naming other
    bounds is a promise the endpoint does not keep, and the person it misleads is writing an agent that
    will not know why its answers stop arriving.
    """
    endpoint = (REPO / "packages" / "router" / "src" / "buncha_ai" / "tunnel" / "endpoint.py").read_text(encoding="utf-8")
    text = (REPO / "docs" / "api.md").read_text(encoding="utf-8")

    # One definition each: a second `_is_response_status` silently shadows the first, which is how the
    # range this guard checks nearly drifted out of sync with the prose.
    for name in ("_is_response_status", "_is_header_pairs", "_is_header_pair"):
        assert len(re.findall(rf"^def {name}\(", endpoint, re.M)) == 1, (
            f"{name} is defined twice; the later one silently wins"
        )
    assert "200 <= value <= 599" in endpoint, (
        "the status guard moved and the guide still states the range it replaced"
    )
    assert "200 to 599" in text, "the guide no longer states the status range the endpoint enforces"
    assert "token production" in endpoint, "the header-name guard no longer names what it accepts"
    for phrase in ("token production", "printable ASCII", "CR or LF", "1008"):
        assert phrase in text, f"the guide no longer says {phrase!r}"
    assert "tunnel_hello_not_json" in endpoint and "tunnel_hello_not_an_object" in endpoint, (
        "the hello-frame refusals are unlogged, so the guide's 1008 sentence has no counterpart"
    )

# --------------------------------------------------------------------------- the session guide (#969)
def test_the_session_guide_says_a_password_change_revokes_sessions() -> None:
    """#969: the guide told incident response the opposite of what #276 does.

    `admin/web.py` stamps `sessions_invalidated_at` when a password is written and `admin/users.py`
    stamps it for an administrator's reset, and `auth/deps.py` refuses a cookie issued before the stamp.
    A responder following the old sentence would rotate a compromised account's password and leave every
    other browser of that account signed in, because the sentence said they age out on their own.
    """
    text = AUTHENTICATION.read_text(encoding="utf-8")
    assert "Changing a password does **not** sign existing sessions out" not in text
    bullets = [line for line in text.splitlines() if "Changing a password" in line]
    assert len(bullets) == 1, f"the rule is stated {len(bullets)} times, not once"
    assert "#276" in bullets[0], "the bullet no longer names the ruling it describes"


def test_the_session_guide_names_no_salt_the_code_lacks() -> None:
    """#969: the guide named three salts, and the code signs cookies with two.

    The third was `buncha-ai.csrf`, which stopped existing in #804: the CSRF cookie is an opaque random
    token compared field-to-cookie, so it has no serializer and no salt. A doc that promises a salt an
    operator can rotate is worse than silence — rotating a string that is not in a signature signs
    nobody out and reads as having done something.
    """
    named = set(re.findall(r"`(buncha-ai\.[a-z]+)`", AUTHENTICATION.read_text(encoding="utf-8")))
    missing = named - {SESSION_SALT, FLASH_SALT}
    assert missing == set(), f"the guide names salts the serializers do not use: {sorted(missing)}"


# --------------------------------------------------------------------------- security settings reference
# #719: `docs/security.md` §14 is the security-settings reference — the list an operator reads before
# hardening a box, pointing at the section that carries each rule rather than restating it. Guarded the way
# `docs/routing.md` §13's knob table is: a key named there exists, its stated default is the shipped one, its
# stated tier is the registry's, and the keys the catalog itself treats as security settings are all present.
SECURITY_REF_HEADING = "## 14. Security settings at a glance"

_SECURITY_ROW_RE = re.compile(r"^\| `([a-z][a-z0-9_]+)` \| `([^`]+)` \| (live|boot) \|")

# What the catalog asserts is security-relevant, read from the catalog rather than retyped: the Security
# posture card (#279), the account-signup card, and the Sign-in & sign-up guards card. A key added to any of
# those three must earn a line in the reference, which is the drift this guard exists for. The reference's
# other rows — rate ceilings, body ceilings, realtime sockets, retention, the disclosure contact — are the
# document's own selection and are deliberately not derived here.
def security_card_keys() -> set[str]:
    keys = set(settings_catalog.POSTURE_HELP) | set(settings_catalog.ACCOUNT_HELP)
    keys |= {key for group in settings_catalog.ROUTING_GROUPS
             if group[0] == "security" for key in group[3]}
    assert keys, "no security card was matched, which would make the completeness guard vacuous"
    return keys


def security_reference_rows(text: str | None = None) -> dict[str, tuple[str, str]]:
    """The §14 table: key → (stated default, stated tier), read from that section only."""
    document = SECURITY.read_text(encoding="utf-8") if text is None else text
    assert SECURITY_REF_HEADING in document, (
        f"docs/security.md has no {SECURITY_REF_HEADING!r} section, which #719 asked for"
    )
    section = document.split(SECURITY_REF_HEADING, 1)[1]
    rows = {match.group(1): (match.group(2), match.group(3))
            for line in section.splitlines()
            if (match := _SECURITY_ROW_RE.match(line)) is not None}
    assert rows, "the security reference has no rows, which would make its guards vacuous"
    return rows


def _stated_default_matches(key: str, stated: str) -> bool:
    """Whether the reference's cell is the shipped default, in the spelling the catalog prints.

    `settings_catalog.default_text` is the reference renderer: it reads the declared field, spells an
    empty string or `None` as `unset` rather than as an empty cell a reader takes for a formatting
    mistake, and resolves a field whose default comes from a factory (`engine_secret_previous` is a
    list) to `[]`. That last case is why this does not reuse the routing table's local `default_text`,
    which formats a value it is handed and would report `PydanticUndefined` as the default of a field
    the code says is empty.
    """
    return stated == settings_catalog.default_text(key)


def test_the_security_reference_names_real_settings_at_their_shipped_defaults() -> None:
    """The forward guard (#291): a key in the security reference exists, at that default and that tier."""
    fields = Settings.model_fields
    invented = sorted(set(security_reference_rows()) - set(fields))
    assert invented == [], f"docs/security.md §14 names settings nothing reads: {invented}"

    stale = sorted(f"{key}={stated!r} but the field default is {Settings.model_fields[key].default!r}"
                   for key, (stated, _tier) in security_reference_rows().items()
                   if key in fields and not _stated_default_matches(key, stated))
    assert stale == [], f"docs/security.md §14 states defaults that are not the shipped ones: {stale}"

    wrong_tier = sorted(f"{key} is stated {tier!r}"
                        for key, (_default, tier) in security_reference_rows().items()
                        if key in fields and (tier == "live") != (key in RUNTIME_SETTINGS))
    assert wrong_tier == [], (
        f"docs/security.md §14 says a key can be changed while running when it cannot, or the reverse: "
        f"{wrong_tier}"
    )


def test_every_security_card_setting_is_in_the_security_reference() -> None:
    """Completeness on the half the catalog owns: a security-card knob without a line here fails."""
    missing = sorted(security_card_keys() - set(security_reference_rows()))
    assert missing == [], f"security settings with no line in docs/security.md §14: {missing}"


def test_the_security_reference_is_linked_from_the_operator_guides() -> None:
    """#719's other half: the reference is findable from where an operator actually starts.

    `deployment.md` is the deployment guide and `settings.md` is the exhaustive field list; a reference
    neither of them points at is a section only someone already reading `security.md` ever finds.
    """
    deployment = DEPLOYMENT.read_text(encoding="utf-8")
    reference = REFERENCE.read_text(encoding="utf-8")
    assert "§14" in deployment and "security.md" in deployment, (
        "deployment.md does not point at the security-settings reference"
    )
    assert "§14" in reference, "settings.md does not point at the security-settings reference"


def _edit_reference_row(document: str, row_prefix: str, replacement: str) -> str:
    """Rewrite one row of the §14 table, and only that table (#772).

    `docs/security.md` names several settings twice — once in the section that explains the rule, once
    in the reference — and the reference guard reads the `SECURITY_REF_HEADING` slice alone. A
    document-wide `replace` therefore edits whichever copy comes first, which for
    `signup_ip_limit_per_min` is §4's table: the probe's edit lands, the reference stays correct, and
    the non-vacuity assertion below reports a guard that missed drift it was never shown. Slicing the
    same way `security_reference_rows` does is what makes the probe test the guard it is paired with.
    """
    head, found, tail = document.partition(SECURITY_REF_HEADING)
    assert found, f"docs/security.md has no {SECURITY_REF_HEADING!r} section to edit"
    return head + found + tail.replace(row_prefix, replacement, 1)


def test_the_security_reference_guard_fails_on_a_stale_default_and_a_deleted_row() -> None:
    """Non-vacuity (#291's rule): the guards must report a reference that has drifted.

    The probe key is chosen from a **sorted** list (#772): `security_card_keys()` is a set, and Python
    randomises string hashes per process, so `next(...)` over it used to pick a different key on every
    run — which turned this test red or green at random whenever one of those keys was a setting the
    document names twice.
    """
    document = SECURITY.read_text(encoding="utf-8")
    rows = security_reference_rows()
    probe_key = next(key for key in sorted(security_card_keys()) if key in rows)
    probe_cell = f"| `{probe_key}` | `{rows[probe_key][0]}` |"

    moved = _edit_reference_row(document, probe_cell, f"| `{probe_key}` | `999999` |")
    assert moved != document, "the probe could not edit the security table"
    assert not _stated_default_matches(probe_key, security_reference_rows(moved)[probe_key][0]), (
        f"the default guard missed the changed default for {probe_key}"
    )

    removed = _edit_reference_row(document, probe_cell, "")
    assert probe_key not in security_reference_rows(removed), "the table still lists a deleted row"
    assert security_card_keys() - set(security_reference_rows(removed)) == {probe_key}, (
        "the completeness guard missed the deleted row"
    )


def registry_pair() -> tuple[int, int]:
    """The pair every settings-currency guard is stated against: `(fields, runtime-editable)`.

    One function so the prose guards below and #879's guard on the slow file's copy cannot each compute
    it a slightly different way. Cheap by design — two `len()` calls on objects this module already
    imports — because #879's ruling is that this runs in the inner loop on every change.
    """
    return len(Settings.model_fields), len(RUNTIME_SETTINGS)


def test_the_guide_counts_are_the_registry_counts_not_numbers_someone_retyped() -> None:
    """The signpost sentences are checked against derived values, so the test carries no count either.

    Four documents and one docstring state these numbers (#106's census, #303's reference). Each is
    rebuilt from `Settings` and `RUNTIME_SETTINGS` here: a field added without restating a sentence fails
    with that sentence named, which is the drift #291 exists to stop.
    """
    fields, runtime = registry_pair()
    boot = len(boot_only_fields())
    deployment = _flat(DEPLOYMENT.read_text(encoding="utf-8"))
    assert f"Of the {fields} settings fields, {runtime} are runtime-editable" in deployment
    assert f"The Settings page shows all {runtime} in cards" in deployment
    assert f"all {runtime} stay runtime-editable" in deployment

    reference = _flat(REFERENCE.read_text(encoding="utf-8"))
    assert f"of the {fields} settings fields, **{runtime} are runtime-editable**" in reference
    assert f"and **{boot} are boot-only**" in reference
    assert f"All {fields} fields" in reference
    assert f"{_NUMBER_WORDS[len(settings_catalog.DERIVED_FLAGS)]} of these rows are startup state" \
        in reference

    rest_guide = _flat(ADMIN_GUIDE.read_text(encoding="utf-8"))
    assert f"**{runtime} of the {fields} settings fields**" in rest_guide
    from buncha_ai.admin import api as admin_api

    assert f"{runtime} of the router's {fields} settings fields" in _flat(
        admin_api.read_settings.__doc__ or "")


# The only shape #879's guard parses: the slow file's own hardcoded pair. Indentation is part of the
# line, so it is matched rather than assumed away.
_SLOW_PAIR_RE = re.compile(r"^\s*assert \(fields, runtime\) == \((\d+), (\d+)\)$", re.MULTILINE)


def test_the_slow_file_that_hardcodes_the_settings_pair_is_not_left_behind() -> None:
    """#879 (ruled 2026-12-17, option A): the inner loop polices the copies that live in the slow set.

    `test_account_disable_gate.py` and `test_account_self_delete.py` each carry a
    `test_the_ticket_adds_no_setting_and_no_notification_switch` asserting the same
    `(fields, runtime)` pair, beside a comment block that is the ticket-by-ticket history of the
    settings surface — the part worth keeping, which is why option B (delete the copies and snapshot the
    fact here instead) was rejected. Both files are `pytestmark = pytest.mark.slow`, so until this guard a
    setting added in the ~4-minute inner loop left a copy stale until someone ran the ~6-minute long
    set, or until someone noticed by hand: #668, #714 and #616 each moved the numbers without touching
    it, which is the three-times-in-a-week the files' own comments record.

    Both copies are checked (#1170): the first version of this guard read only the gate file, and the
    self-delete copy was still asserting (148, 123) when the registry read (151, 126) — a nightly red
    again. A guard that watches one of two copies only halves the drift.

    The cost the ruling accepts on the record is that the failure arrives as "go edit a file you are not
    running", so the message names that file and prints both pairs. What the pair's history block is for —
    the sentence about *why* the numbers moved — stays where it was.
    """
    live = registry_pair()
    for path in SLOW_SETTINGS_PAIR_TESTS:
        pairs = _SLOW_PAIR_RE.findall(path.read_text(encoding="utf-8"))
        assert len(pairs) == 1, (
            f"{path.relative_to(REPO)} has {len(pairs)} hardcoded (fields, runtime) assertions, "
            f"not the one this guard reads ({pairs}). Point the guard at the right line or fold the copies "
            "together; a guard that silently reads the wrong one is worse than the drift it replaces."
        )
        hardcoded = (int(pairs[0][0]), int(pairs[0][1]))
        assert hardcoded == live, (
            f"{path.relative_to(REPO)} hardcodes the settings pair as {hardcoded}, but the "
            f"registry is {live}. Edit that file: its `assert (fields, runtime) == {hardcoded}` line, and the "
            "history block above it that names the ticket which moved the numbers. The file is marked slow, "
            "which is exactly why the inner loop is telling you now instead of the long set finding it later."
        )


def test_the_starter_file_names_only_real_settings_or_declared_non_settings() -> None:
    """`.env.example` is a starter file, not an index — but every name in it must mean something.

    Both directions: a variable the app never reads is a misspelling that silently does nothing (the
    `env_file` behaviour `docs/deployment.md` §2 warns about), and a declared "looks like a setting but
    is not" name that *is* a settings field would send an operator to the wrong place.
    """
    fields = {"BUNCHA_AI_" + name.upper() for name in Settings.model_fields}
    written = {m.group(1) for m in re.finditer(r"(?m)^#?\s*(BUNCHA_AI_[A-Z0-9_]+)\s*=",
                                               ENV_EXAMPLE.read_text(encoding="utf-8"))}
    assert written, ".env.example names no variable at all"
    unknown = written - fields
    declared = declared_non_settings()

    assert unknown <= declared, (
        f"the starter file names variables nothing reads: {sorted(unknown - declared)}"
    )
    assert sorted(declared & fields) == [], f"declared non-settings that are real fields: {sorted(declared & fields)}"


def test_the_starter_file_guard_fails_on_a_name_nobody_reads() -> None:
    """Non-vacuity for the env-name guard: a typo'd variable is exactly what it catches."""
    text = ENV_EXAMPLE.read_text(encoding="utf-8") + "\n# BUNCHA_AI_QUEU_WAIT_TIMEOUT_S=45\n"
    written = {m.group(1) for m in re.finditer(r"(?m)^#?\s*(BUNCHA_AI_[A-Z0-9_]+)\s*=", text)}
    fields = {"BUNCHA_AI_" + name.upper() for name in Settings.model_fields}
    assert "BUNCHA_AI_QUEU_WAIT_TIMEOUT_S" in written - fields


# --------------------------------------------------------------------------- MCP surface
def registered_tools() -> list[str]:
    """The tool names the MCP server actually registers, read from the server itself."""
    server = build_server(RouterClient(httpx.AsyncClient()))
    return sorted(tool.name for tool in asyncio.run(server.list_tools()))


def documented_tools(text: str) -> set[str]:
    """Tool names in `docs/mcp.md`'s table, matched in the signature form the table uses."""
    return {match.group(1) for line in text.splitlines() if line.startswith("| `")
            for match in re.finditer(r"`([a-z][a-z_]+)\(", line)}


def test_every_registered_mcp_tool_is_in_the_tools_table() -> None:
    """A tool an agent can call that the guide does not list is a capability nobody finds (#291)."""
    tools = registered_tools()
    documented = documented_tools(MCP_GUIDE.read_text(encoding="utf-8"))
    missing = sorted(set(tools) - documented)
    assert missing == [], f"MCP tools with no table entry: {missing}"
    assert len(tools) >= 12, "the MCP server's surface shrank; check the removal was deliberate"


def test_the_tools_table_names_no_tool_the_server_does_not_register() -> None:
    """And the reverse: the guide promising a tool nobody registered."""
    tools = set(registered_tools())
    invented = sorted(documented_tools(MCP_GUIDE.read_text(encoding="utf-8")) - tools)
    assert invented == [], f"documented MCP tools that do not exist: {invented}"


def test_the_guide_states_the_tool_count_that_exists() -> None:
    """The number an agent plans around has to add up, as #431's shown-once sentence does.

    `docs/mcp.md` states "**N tools**" twice — in the intro and at `/mcp` — and both were still reading
    36 for a surface of 44 until #1202 changed them by hand. The table guards names, so nothing noticed;
    #431 wrote exactly this guard for the instructions' count after getting it wrong there (#431's defect
    class is a count left standing while the list grew).
    """
    text = MCP_GUIDE.read_text(encoding="utf-8")
    stated = [int(match.group(1)) for match in re.finditer(r"\*\*(\d+) tools\*\*", text)]
    assert stated, "the guide stopped stating how many tools it documents"
    count = len(registered_tools())
    assert set(stated) == {count}, f"the guide says {stated} tools and the server registers {count}"


def test_a_naive_name_search_reports_documented_tools_as_missing() -> None:
    """The signature trap: the table writes `list_servers(deleted="active")`, not `list_servers`."""
    text = MCP_GUIDE.read_text(encoding="utf-8")
    tools = registered_tools()
    naive_misses = [name for name in tools if f"`{name}`" not in text]
    assert naive_misses, ("every tool name now appears bare somewhere in the guide; the signature form "
                          "is still the right matcher, and this measurement is why")
    assert all(name in documented_tools(text) for name in naive_misses)


def test_the_mcp_guard_fails_on_a_doctored_table() -> None:
    """Drop a row and the guard must notice the tool is gone."""
    text = MCP_GUIDE.read_text(encoding="utf-8")
    tools = set(registered_tools())
    victim = next(name for name in sorted(tools)
                  if any(line.startswith(f"| `{name}(") for line in text.splitlines()))
    stripped = "\n".join(line for line in text.splitlines() if not line.startswith(f"| `{victim}("))
    assert len(stripped) < len(text)
    assert victim in tools - documented_tools(stripped), (
        f"removing the {victim}() row left it looking documented"
    )


def test_the_guides_name_the_mcp_path_the_router_serves_itself() -> None:
    """The hosted path is a constant in the app, so each guide pointing at it is checked against it (#1160).

    A guide that stopped naming `/mcp` would send an agent to a port nothing opened, while the app went on
    answering: the guides are the only place the two shapes of the MCP surface are told apart in prose.
    """
    for guide in (MCP_GUIDE, ADMIN_GUIDE, REPO / "README.md"):
        assert MCP_PATH in guide.read_text(encoding="utf-8"), (
            f"{guide.name} no longer names the MCP path this router serves itself"
        )


# --------------------------------------------------------------------------- entry points and version
def console_scripts() -> dict[str, tuple[str, str]]:
    """Every packaged command as `name -> (module, attribute)`, read from each pyproject."""
    out: dict[str, tuple[str, str]] = {}
    for package in ("router", "tunnel", "mcp", "cli"):
        pyproject = REPO / "packages" / package / "pyproject.toml"
        scripts = tomllib.load(pyproject.open("rb"))["project"].get("scripts", {})
        for name, target in scripts.items():
            module, _, attribute = target.partition(":")
            out[name] = (module, attribute)
    return out


def advertised_subcommands() -> set[str]:
    """The names `buncha-ai` accepts, read off the help text an operator is shown (#287)."""
    return {match.group(1) for match in re.finditer(r"^  ([a-z][a-z-]+)\s", cli.HELP, re.M)}


def documented_subcommands() -> set[str]:
    """`buncha-ai <subcommand>` spellings the docs use, backticks only.

    Backticks only, because prose writes the bare command beside ordinary words and hyphenated names
    are different commands: `buncha-ai-mcp` and `buncha-ai-tunnel` are console scripts of their own, and
    neither is a subcommand.
    """
    return {match.group(1) for path in guide_files()
            for match in re.finditer(r"`(?:uv run )?buncha-ai ([a-z][a-z-]+)",
                                     path.read_text(encoding="utf-8"))}


def test_the_packaged_commands_resolve_to_their_targets() -> None:
    """A console script that cannot be imported is an install that fails at the user's first command."""
    scripts = console_scripts()
    assert scripts, "no package declares a [project.scripts] entry"
    for name, (module, attribute) in scripts.items():
        target = getattr(importlib.import_module(module), attribute)
        assert callable(target), f"{name} points at a non-callable {module}:{attribute}"


def test_the_rest_guide_and_the_cli_agree_about_subcommands() -> None:
    """#287's surface, kept honest in both directions.

    The router entry point is a dispatcher, so a doc naming `buncha-ai something` is promising a
    command. Anything the docs name must be accepted, and anything the CLI advertises must be written
    down somewhere.
    """
    advertised = advertised_subcommands()
    assert {"run", "restore-preflight"} <= advertised, f"cli.HELP lost a subcommand: {advertised}"
    documented = documented_subcommands()
    invented = sorted(documented - advertised)
    assert invented == [], f"docs name buncha-ai subcommands that do not exist: {invented}"
    undocumented = sorted(advertised - {"run"} - documented)
    assert undocumented == [], f"subcommands the CLI advertises that no doc explains: {undocumented}"


def test_the_cli_guide_names_every_verb_and_every_launch_agent() -> None:
    """#977's own surface, kept honest both ways, the same rule as `buncha-ai`'s subcommands.

    The verb list is read off `--help`, which is what a user sees, and the agent list off the module
    that writes the harness configs. A guide that promises `buncha serve` is a promise the parser does
    not keep, and a verb nobody wrote down is a feature the operator will never find.
    """
    help_text = buncha_cli.build_parser().format_help()
    verbs = set(re.search(r"\{([a-z,-]+)\}", help_text).group(1).split(","))
    agents = set(cli_launch.AGENTS)
    guide = (REPO / "docs/cli.md").read_text(encoding="utf-8")
    # Either spelling counts: the guide writes commands in fenced blocks (a bare line) and names them
    # in prose (backticks). Requiring one of the two would let a verb disappear from the other.
    documented = {match.group(1) for match in re.finditer(r"[`\n]buncha ([a-z][a-z-]+)", guide)}
    documented_agents = {match.group(1)
                         for match in re.finditer(r"[`\n]buncha launch ([a-z][a-z-]+)", guide)}
    missing = sorted(verbs - documented)
    assert missing == [], f"verbs the CLI offers that docs/cli.md never names: {missing}"
    invented = sorted(documented - verbs)
    assert invented == [], f"docs/cli.md names commands the parser does not offer: {invented}"
    assert agents <= documented_agents, f"launch agents missing from docs/cli.md: {agents - documented_agents}"


def test_an_unknown_subcommand_boots_nothing() -> None:
    """The behaviour the entry point's docstring promises, checked here because the docs state it.

    A typo in a systemd unit must not start a server, and `run` must not swallow arguments. Neither call
    starts anything: the refusal paths are the only ones exercised.
    """
    out, err = {"buf": ""}, {"buf": ""}

    class _Sink:
        def __init__(self, store: dict[str, str]) -> None:
            self.store = store

        def write(self, text: str) -> int:
            self.store["buf"] += text
            return len(text)

    writer, errors = _Sink(out), _Sink(err)
    assert cli.dispatch(["restore-preflightx"], out=writer, err=errors) == 2
    assert out["buf"] == "", "an unknown subcommand wrote to stdout"
    assert cli.USAGE in err["buf"], "the refusal did not show the usage line"
    assert "restore-preflightx" in err["buf"] and "not started" in err["buf"]
    assert cli.dispatch(["run", "--reload"], out=writer, err=errors) == 2
    assert "takes no arguments" in err["buf"]


def test_the_version_is_one_number_everywhere_it_is_stated() -> None:
    """The release step's own drift check (#291's release procedure, step 1).

    The version is written in five places — four pyprojects, `buncha_ai.__version__`, and the literal
    the FastAPI app publishes — and `/openapi.json` is the copy an agent reads before calling. A bump
    that misses one of them ships an image and an API document that disagree about what is running.
    """
    versions = {path.name: tomllib.load(path.open("rb"))["project"]["version"]
                for path in (REPO / "packages/router/pyproject.toml",
                             REPO / "packages/tunnel/pyproject.toml",
                             REPO / "packages/mcp/pyproject.toml",
                             REPO / "packages/cli/pyproject.toml")}
    versions["buncha_ai.__init__"] = __version__
    versions["openapi"] = app.openapi()["info"]["version"]
    distinct = sorted(set(versions.values()))
    assert len(distinct) == 1, f"the release number disagrees with itself: {versions}"
    assert distinct[0] == __version__, versions


# --------------------------------------------------------------------------- the practice itself
def _flat(text: str) -> str:
    """Whitespace-normalised: the sentences wrap differently in a markdown table than in a docstring."""
    return " ".join(text.split())


def _section(text: str, heading: str) -> str:
    """One heading's body, up to the next heading of any level."""
    assert heading in text, f"docs/development.md has lost the heading {heading!r}"
    tail = text.split(heading, 1)[1]
    cuts = [c for c in (tail.find("\n## "), tail.find("\n### ")) if c != -1]
    return tail[: min(cuts)] if cuts else tail


def test_the_contributing_guide_carries_the_currency_step_and_the_release_procedure() -> None:
    """#291's second and third halves: the cadence and the release order, in the contributing guide.

    Both belong inside `docs/development.md` rather than in a separate document, so a contributor
    following the feature loop meets them. The assertions are about the facts each passage must carry,
    not its wording.
    """
    development = DEVELOPMENT.read_text(encoding="utf-8")
    currency = _section(development, "### Documentation currency (per change, and at milestone close)")
    assert "docwriter" in currency, "the step dropped the doc tool (#109) in favour of hand-editing"
    assert "tests/test_docs_currency.py" in currency, "the step does not name the guards it runs"
    assert "per change" in currency.lower() and "milestone close" in currency.lower(), (
        "the cadence must say it applies per change and at milestone close (#109's ask)"
    )
    assert "prose" in currency, "the step must say which half stays a human read"

    release = _section(development, "## Releasing a version")
    lowered = release.lower()
    for step in ("pyproject.toml", "alembic", "make check", "documentation currency", "git tag",
                 "dockerfile.router"):
        assert step in lowered, f"the release procedure lost {step!r}"
    assert "no pipeline" in release.lower() or "nothing in the tree" in release.lower(), (
        "the procedure must say plainly that no pipeline enforces it yet"
    )
    assert "#316" in release, "the enforcement half (#316) is not pointed at"


def test_the_operating_guide_points_contributors_at_the_currency_step() -> None:
    """AGENTS.md is what an unattended run reads first, and agents write most of these docs (#291)."""
    guide = AGENTS.read_text(encoding="utf-8")
    assert "docs/development.md" in guide
    assert "Documentation currency" in guide or "Keeping the docs true" in guide
    assert "test_docs_currency" in guide, "the pointer does not say where the checks live"


def test_the_operating_guide_records_the_keep_working_rule() -> None:
    """#737 records the maintainer's queue rule, so an unattended run does not stop to ask.

    The rule was stated in chat on 2026-12-11 and existed nowhere in the repo, which is the whole
    complaint: an agent that finishes one ticket and reports back is following nothing, and the
    maintainer spends a reply telling it to continue. This guards the *prose*, the same way the
    add-the-test rule above does — the behaviour cannot be asserted directly. What has to survive is
    the maintainer's own sentence, the ticket it came from, and the two things that legitimately stop
    a run: a `decision` whose answer has not arrived, and an action only the maintainer can take.
    """
    guide = AGENTS.read_text(encoding="utf-8")
    flat = _flat(guide)
    assert "Keep working through tickets in the milestone until all tickets are done" in flat, (
        "the maintainer's own wording is what a later run matches itself against"
    )
    assert "#737" in flat, "the rule is recorded without naming the ticket it came from"
    assert "`decision`" in flat, "the rule does not say which label is a stop condition"
    assert "deploy" in flat.lower() and "review" in flat.lower(), (
        "the rule names no maintainer-only actions, so a run stops at a deploy or a review it "
        "should have reported and moved past"
    )


def test_every_test_file_named_in_the_docs_exists() -> None:
    """A guide that cites a test file that has gone away sends a reader somewhere that is not there."""
    named = {found for path in guide_files()
             for found in re.findall(r"tests/test_[a-z0-9_]+\.py", path.read_text(encoding="utf-8"))}
    assert named, "no test file is referenced anywhere in the docs, which would itself be suspicious"
    missing = sorted(name for name in named if not (REPO / name).exists())
    assert missing == [], f"docs reference test files that do not exist: {missing}"


def test_the_guidance_says_add_the_test_rather_than_ask_for_it() -> None:
    """An agent that has to ask whether to write a proof spends the maintainer's time to learn what the
    suite already says, and one that quietly skips it leaves a ruling unpinned. The maintainer ruled both
    halves on 2026-12-01: write the proof in the same commit, and put a long-running one in the long set
    rather than dropping it. The split's *mechanism* is guarded by
    `test_the_quick_and_long_sets_the_docs_promise_are_the_configured_ones`; this guards the *rule*, which
    lives only as prose an agent reads before working, so prose is what has to stay true.
    """
    for path in (AGENTS, DEVELOPMENT):
        text = path.read_text(encoding="utf-8")
        flat = _flat(text)
        assert "never ask whether to add tests" in flat.lower(), f"{path.name} no longer rules asking out"
        assert ("long-running tests go in the long set" in flat.lower()
                or "joins the long set" in flat.lower()), (
            f"{path.name} states the add-tests rule without the half about where a slow one goes"
        )


def test_the_quick_and_long_sets_the_docs_promise_are_the_configured_ones() -> None:
    """#354's split is a documented interface, so the config, the Makefile and the prose must agree.

    Nothing runs `-m "not slow"` automatically, so the drift this guard catches is silent: a marker
    renamed in `pyproject.toml`, or a Makefile target dropped, leaves `docs/development.md` describing
    a split that no longer selects anything. The suite itself proves the marker *works* — a test would
    fail to collect under `--strict-markers` — but only when someone runs it that way.
    """
    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    markers = config["tool"]["pytest"]["ini_options"].get("markers", [])
    assert any(marker.startswith("slow:") for marker in markers), (
        "the `slow` marker #354 registers is gone from [tool.pytest.ini_options] markers"
    )
    assert "--strict-markers" in config["tool"]["pytest"]["ini_options"].get("addopts", ""), (
        "without it a misspelled marker selects nothing and reports success"
    )

    makefile = (REPO / "Makefile").read_text(encoding="utf-8")
    for target in ("test-quick", "test-long"):
        assert f"{target}:" in makefile, f"the Makefile lost `make {target}`"

    development = DEVELOPMENT.read_text(encoding="utf-8")
    flat = _flat(development)
    for command in ('-m "not slow"', "-m slow", "make test-quick", "make test-long"):
        assert command in development, f"docs/development.md no longer names {command}"
    assert "make check" in flat and "not the quick set" in flat, (
        "the doc must keep saying the full suite, not the quick set, is the gate"
    )

    tagged = [path for path in (REPO / "tests").glob("test_*.py")
              if "pytest.mark.slow" in path.read_text(encoding="utf-8")]
    assert len(tagged) >= 10, (
        f"only {len(tagged)} test files carry a `slow` mark — the long set has quietly emptied, "
        "and `-m \"not slow\"` is now the whole suite under a different name"
    )


# --------------------------------------------------------------------------- script invocations (#527)

# A document that spells an invocation as `python <path>/script.py` is telling the reader to run a
# command that does not run. Python puts a script's own directory at the front of `sys.path`, so the
# message-catalog package `scripts/locale` (#353, #498) resolves as the standard library's `locale`, and
# on Python 3.14 `argparse` — reaching `locale.normalize` through `gettext` to build its help text —
# dies on the first line of `main()` with a traceback naming argparse, not the shadow. Measured: #527.
# `python -m scripts.<name>` puts the repository root on the path instead, and is what every script in
# `scripts/` documents. The guard keeps the file form from creeping back into an example a reader pastes.
PATH_FORM_INVOCATION = re.compile(
    r"""(?:[A-Za-z0-9_./-]*/)?python[0-9.]*\s+(?:-\S+\s+)*scripts/[A-Za-z0-9_./-]+\.py"""
)
DOC_PAGES = [*sorted((REPO / "docs").glob("*.md")), AGENTS]


def _path_form_invocations(text: str) -> list[str]:
    """Lines where a document asks the reader to run a repo script by path."""
    return [line.strip() for line in text.splitlines() if PATH_FORM_INVOCATION.search(line)]


def test_no_document_asks_a_reader_to_run_a_repo_script_by_path() -> None:
    """Every documented script invocation is the module form, which is the form that runs (#527)."""
    offenders: dict[str, list[str]] = {}
    for path in DOC_PAGES:
        hits = _path_form_invocations(path.read_text(encoding="utf-8"))
        if hits:
            offenders[path.relative_to(REPO).as_posix()] = hits
    assert offenders == {}, (
        f"documents name a script invocation that cannot run: {offenders}"
    )


def test_the_path_form_guard_fails_on_a_quoted_path_invocation() -> None:
    """The matcher is shown to fail on the form #527 found, so the guard above is not vacuous."""
    doctored = (
        "Read a window:\n\n"
        "    .venv/bin/python scripts/queue_guard.py --base https://router --window 1h\n"
    )
    assert _path_form_invocations(doctored), (
        "the matcher accepted `python scripts/queue_guard.py`, the exact form #527 measures as a crash"
    )
    # …and it stays quiet about the forms that do run, including one with a flag before the module name.
    assert _path_form_invocations(
        "    python -m scripts.queue_guard --window 1h\n"
        "    uv run python -m scripts.thrash_report\n"
    ) == []


# --------------------------------------------------------------------------- build-audit recipes (#605)
COOLIFY_GUIDE = REPO / "docs" / "deploy-coolify.md"
BUILD_AUDIT_GUIDES = (DEPLOYMENT, COOLIFY_GUIDE)
BUILD_ROUTE = "/admin/api/v1/build"


def test_the_build_question_has_an_answer_the_deployment_guides_actually_offer() -> None:
    """#605: the build-identity route the recipes name has to exist, and both guides have to name it.

    Both guides used to answer "which build is serving" with `docker image inspect`, and the deployment
    this project documents is a Coolify container nobody has a shell in — so the audit step of the
    rollback procedure was unreadable at exactly the moment it mattered (#464 measured the two hours that
    cost). `GET /admin/api/v1/build` is the answer that works from a laptop. A guide that still names the
    image-metadata read and no longer names that route has quietly removed the recipe it was written to
    give, which is why the route name is asserted per guide rather than once across the docs.
    """
    served = served_operations(ADMIN_PREFIX)
    assert ("GET", shape(BUILD_ROUTE)) in served, (
        "both deployment guides point at this route for the build question; if it is gone they need a "
        "new subject, and the guides are the place that gets decided"
    )
    for guide in BUILD_AUDIT_GUIDES:
        text = guide.read_text(encoding="utf-8")
        assert BUILD_ROUTE in text, (
            f"{guide.name} names no build read that works without a shell on the host"
        )


def test_the_build_recipes_in_the_deployment_guides_name_routes_that_exist() -> None:
    """A procedure's inline route has to resolve, too — the admin-guide guards only read `admin-api.md`.

    These two guides quote admin routes inside procedures (the config export, the registry read, the
    build read) where a typo is discovered mid-deploy, in the one procedure that is time-critical. A
    recipe naming a route the app does not offer is worse than the shell command it replaced, because it
    fails with a `404` and no hint that the guide was wrong.
    """
    served = served_operations(ADMIN_PREFIX)
    for guide in BUILD_AUDIT_GUIDES:
        invented = sorted(named_operations(guide.read_text(encoding="utf-8"), ADMIN_PREFIX) - served)
        assert not invented, f"{guide.name} names admin routes the app does not offer: {invented}"


def test_the_coolify_recipe_asks_the_router_before_it_reaches_for_a_shell() -> None:
    """Order *is* the recipe on this path: the shell read is a cross-check nobody here can run.

    Asserting position rather than presence is deliberate. The failure this prevents is a future edit
    that keeps the route's name somewhere in the file while putting `docker image inspect` back first —
    which is precisely how the recipe became unusable in the first place.
    """
    text = COOLIFY_GUIDE.read_text(encoding="utf-8")
    assert text.index(BUILD_ROUTE) < text.index("docker image inspect"), (
        "the Coolify guide now names a host-side shell read before the read that works on a host with "
        "no shell — the ordering mistake #605 was filed for"
    )


def test_the_build_recipe_guard_fails_on_a_recipe_that_lost_its_route() -> None:
    """The guard is shown able to fail, like every other currency check in this file."""
    text = COOLIFY_GUIDE.read_text(encoding="utf-8")
    assert BUILD_ROUTE in text, "the fixture lost its subject"
    stripped = text.replace(BUILD_ROUTE, "/admin/api/v1/build-removed-by-this-fixture")
    assert BUILD_ROUTE not in stripped.replace("build-removed-by-this-fixture", "")
    invented = named_operations(stripped, ADMIN_PREFIX) - served_operations(ADMIN_PREFIX)
    assert ("GET", shape("/admin/api/v1/build-removed-by-this-fixture")) in invented, (
        "the matcher would not report a renamed build route, so the guard above would pass a broken recipe"
    )


# --------------------------------------------------------------------------- no certificate provisioning (#807)
# #807's ruling (2026-12-14, option A) deletes the certificate-issuing front end this project used to ship —
# the `tls` compose profile (nginx plus two certbot services), `deploy/nginx/`, and the two variables that
# fed it — and answers "this box serves HTTPS itself" with one guide: a Caddy service beside the router,
# obtaining and renewing its own certificates. The maintainer's reason, verbatim: *"the project is complex
# enough without having to handle every which way people want to handle certs."*
#
# A guard is worth having because what was removed was not a defect but a feature the repository had
# re-endorsed four days earlier (#424 fixed that profile's first-issuance ordering on 2026-12-12), so the
# change that brings it back is easy to write and easy to miss. The three checks below hold the rule over
# the files an operator actually runs, not over prose: no compose profile that could carry a front end, no
# front-end image, and no `BUNCHA_AI_*` variable wanting a domain or an email address for a certificate
# authority.

DEPLOY_FILES = (REPO / "docker-compose.yml", REPO / "deploy" / "compose.ghcr.yml")

# The two names the removed profile read. Neither is a `Settings` field and nothing has ever read them; #426
# measured the harm their `required-variable` interpolation did to a deploy that turned the profile *off*,
# which is the bug #807 removes rather than fixes. Assembled from parts so this file's own strings do not
# turn up in its own sweep.
CERT_VARIABLES = ("BUNCHA_AI_" + "DOMAIN", "BUNCHA_AI_" + "CERT_EMAIL")

# Where those names may still appear, each with the count it has: the migration text an operator who deployed
# `--profile tls` needs, saying that nothing reads them now and what the compose error they may still hit
# means.
CERT_VARIABLE_HISTORY = {Path("docs/self-host-https.md"): 3}

# What the sweep reads: the files an operator copies from and the sources that could read a variable. The two
# root design documents stay outside it on purpose — they record the original design, and #586's ruling keeps
# such records from being rewritten every time the state they describe moves.
CERT_SWEEP_ROOTS = (ENV_EXAMPLE, REPO / "README.md", REPO / "docs", REPO / "packages", REPO / "scripts")
CERT_SWEEP_SUFFIXES = {".py", ".md", ".example", ".html", ".yml", ".yaml", ".sh", ".toml", ".json"}


def cert_variable_sweep() -> dict[Path, int]:
    """`path relative to the repo -> occurrences` of the profile-only variables, over live sources."""
    found: dict[Path, int] = {}
    for root in CERT_SWEEP_ROOTS:
        for path in [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file()):
            if "__pycache__" in path.parts or path.suffix not in CERT_SWEEP_SUFFIXES:
                continue
            count = sum(path.read_text(encoding="utf-8", errors="replace").count(name)
                        for name in CERT_VARIABLES)
            if count:
                found[path.relative_to(REPO)] = count
    return found


def test_no_compose_file_declares_a_service_that_could_hold_a_certificate() -> None:
    """The deploy files in this repo run the router and nothing else (#807)."""
    for path in DEPLOY_FILES:
        text = path.read_text(encoding="utf-8")
        images = re.findall(r"(?m)^\s*image:\s*(\S+)", text)
        assert any("buncha" in image for image in images), (
            f"{path.name} stopped naming the router image, so the two assertions below are checking an "
            "unrelated file and this guard has gone vacuous"
        )
        assert not re.search(r"(?m)^\s*profiles:", text), (
            f"{path.name} declares a compose profile again. #807 ruled this project ships no opt-in TLS "
            "front end — and a profile is also how #426's required-variable interpolation reached a deploy "
            "that never asked for one"
        )
        front_end = [image for image in images
                     if any(who in image.lower() for who in ("nginx", "certbot", "caddy"))]
        assert front_end == [], (
            f"{path.name} ships a TLS front end ({front_end}). The answer to that question is now a guide "
            "an operator copies from, not a service this repo starts (#807)"
        )


def test_the_certificate_variables_survive_only_as_migration_text() -> None:
    """Neither variable is documented as live anywhere, and the environment guide stopped claiming them."""
    found = cert_variable_sweep()
    assert sum(CERT_VARIABLE_HISTORY.values()) > 0, "the history table is empty, so this guard proves nothing"
    for rel, expected in CERT_VARIABLE_HISTORY.items():
        assert found.get(rel) == expected, (
            f"{rel} names the profile-only variables {found.get(rel, 0)} times and the table says "
            f"{expected}: either the migration wording moved, or a variable nothing reads is back"
        )
    unexpected = {str(rel): count for rel, count in found.items() if rel not in CERT_VARIABLE_HISTORY}
    assert unexpected == {}, f"the removed variables are documented as live again: {unexpected}"
    assert not (set(CERT_VARIABLES) & declared_non_settings()), (
        "deployment.md's 'names that look like settings but are not' section still lists a variable the "
        "removed profile read, which keeps the starter file's promise of a name with no effect"
    )


def test_the_https_guide_carries_the_header_and_the_move_off_the_profile() -> None:
    """#444's HSTS ask and #807's migration paragraph both live in this one guide.

    #444's documentation half was ruled to close against a single guide rather than two, and the guide is
    that answer only while the header is live configuration rather than a comment — the ask was that the
    guide ship with the header, not without it.
    """
    text = SELF_HOST_HTTPS.read_text(encoding="utf-8")
    live = [line.strip() for line in text.splitlines()
            if line.strip().startswith("header Strict-Transport-Security")]
    assert live, "the guide's Caddyfile no longer sends Strict-Transport-Security (#444)"
    assert all("max-age" in line for line in live), live
    assert "## If you upgraded from the `tls` profile" in text, (
        "the migration paragraph #807 requires is gone: an operator who deployed --profile tls now finds "
        "80 and 443 simply not served, with nothing here to say why"
    )
