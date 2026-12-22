"""#914: the paths that decide what the built artifact does have a named owner, and the owner list is alive.

`.github/CODEOWNERS` and `.github/dependabot.yml` are both controls that fail the same way: not by
breaking, but by quietly covering nothing. A rule whose path does not exist still parses, the rules above
it still apply, and the file reads as if it protects something — which is precisely the failure this
repository has been chasing sideways all month (#625's registry assertion, #653's mirror staleness, #599's
"a step that stops running"). So the rules are not asserted by restating them here; they are resolved
against the tracked tree.

What that caught on the day this was written, before any guard existed: the list as drafted in #914 named
`/templates/` and `/packages/router/src/buncha_ai/security/`. Neither path exists. Templates live inside
the package (`packages/router/src/buncha_ai/templates/`), and `security` is two modules, not a directory.
Both would have been committed as a control that owned nothing, and nothing else in the repository would
have said so.

The other half is the class of change the file exists for: `.github/workflows/` is owned by its directory,
so a workflow added tomorrow is owned tomorrow, without anyone remembering to add it to a list. That is
asserted against a path that does not exist yet, which is the only way to test "the rule generalises"
rather than "the rule matches today's files".
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CODEOWNERS = REPO / ".github" / "CODEOWNERS"
DEPENDABOT = REPO / ".github" / "dependabot.yml"

# The maintainer's login on GitHub, where the mirror that publishes the images lives. #914 names it
# explicitly, and a rule for a login that does not exist is a rule that approves nothing.
MAINTAINER = "@boristsr"

# Same skip list as `tests/test_image_names.py`, which also walks the whole tree: the directories are not
# part of what this project publishes or documents, and `secure_content/` is the repo's git-ignored
# working dir (AGENTS.md), where the live upgrade's notes and admin tokens live.
SKIP_DIRS = {
    ".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__", "node_modules",
    "dist", "build", "data", "secure_content",
}


def tracked_paths() -> list[str]:
    """Repo-relative paths of every file in the tree outside the skip list, `/`-separated."""
    out: list[str] = []
    for current, dirs, files in os.walk(REPO):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in files:
            rel = (Path(current) / name).relative_to(REPO).as_posix()
            out.append(rel)
    return out


def rules() -> list[tuple[str, list[str]]]:
    """`(pattern, owners)` for every rule in `.github/CODEOWNERS`, in file order."""
    parsed: list[tuple[str, list[str]]] = []
    for line in CODEOWNERS.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        pattern, _, owner_text = stripped.partition(" ")
        owners = [owner for owner in owner_text.split() if owner]
        assert owners, f"rule {pattern!r} names no owner, so it enforces nothing"
        parsed.append((pattern, owners))
    assert parsed, "no rules parsed from .github/CODEOWNERS"
    return parsed


def _matches(pattern: str, rel: str) -> bool:
    """GitHub's CODEOWNERS matching, for the forms this file uses.

    Every rule here is anchored with a leading `/` (`test_no_rule_is_unanchored` keeps it that way), so
    translation is direct: `/` at the end means the directory and everything under it, `*` is one path
    segment's worth of characters, and anything else is literal.
    """
    body = pattern[1:]
    if body.endswith("/"):
        escaped = re.escape(body)
        return bool(re.match(escaped + r"(?:.*)$", rel))
    escaped = re.escape(body).replace(r"\*", "[^/]*")
    return bool(re.fullmatch(escaped, rel))


def owner_of(rel: str) -> list[str]:
    """Who owns a path: the owners of the last matching rule, which is GitHub's precedence.

    Empty means nobody — the answer that would otherwise be silent, since "no owner" and "the default
    team owns it" look the same from the outside and are different things to act on (#66's distinction
    between "it does not" and "I did not look").
    """
    owners: list[str] = []
    for pattern, rule_owners in rules():
        if _matches(pattern, rel):
            owners = rule_owners
    return owners


def test_the_file_exists_and_the_maintainer_is_the_only_owner_named() -> None:
    """A shorter owner list is a shorter review path, so any name other than the maintainer's is a change
    this ticket did not ask for and must be seen, not absorbed."""
    named = {owner for _, owners in rules() for owner in owners}
    assert named == {MAINTAINER}


def test_every_rule_owns_at_least_one_tracked_file() -> None:
    """The dead-pattern guard, and the reason this test is the point of the commit.

    A rule whose path does not exist is not a missing owner, it is a silently absent one: the file parses,
    the surrounding rules apply, and a reviewer sees a rule for the thing they think is protected. This is
    how #914's drafted list came with `/templates/` and `/packages/router/src/buncha_ai/security/` in it.
    """
    files = tracked_paths()
    dead = [pattern for pattern, _ in rules()
            if not any(_matches(pattern, rel) for rel in files)]
    assert not dead, (
        f"{len(dead)} CODEOWNERS rule(s) own nothing: {dead}. Fix the path or delete the rule — a rule "
        "that matches no file leaves those paths unowned while the file reads as if they were covered."
    )


@pytest.mark.parametrize("rel", [
    # The workflow that publishes the image the live instance is deployed from, and the gate workflow.
    ".github/workflows/images.yml",
    ".github/workflows/checks.yml",
    # The controls themselves: a review gate that owns its own file is one a stranger cannot widen.
    ".github/CODEOWNERS",
    ".github/dependabot.yml",
    # Both images.
    "Dockerfile.router",
    "Dockerfile.tunnel",
    "docker-compose.yml",
    "deploy/compose.ghcr.yml",
    # The gate entry points (`checks.yml` runs `make ...`), the toolchain pin, and what gets installed.
    "Makefile",
    "uv.lock",
    "pyproject.toml",
    # Ignoring a path hides it from review.
    ".gitignore",
    # What a caller may do, and the pages that mint a token.
    "packages/router/src/buncha_ai/security.py",
    "packages/router/src/buncha_ai/security_headers.py",
    "packages/router/src/buncha_ai/templates/base.html",
    "packages/router/src/buncha_ai/templates/settings.html",
])
def test_a_path_that_decides_what_the_artifact_does_is_owned(rel: str) -> None:
    assert owner_of(rel) == [MAINTAINER], f"{rel} is not owned by {MAINTAINER}"


def test_a_workflow_added_next_to_the_existing_ones_is_already_owned() -> None:
    """The rule has to generalise, because the change this file exists to stop is a workflow nobody
    thought of. Asserted against a file that does not exist: matching today's two workflows only would
    pass on a list of today's two workflows."""
    assert owner_of(".github/workflows/evil-new-publisher.yml") == [MAINTAINER]
    assert owner_of(".github/workflows/deep/nested/thing.yml") == [MAINTAINER]


def test_no_rule_is_unanchored() -> None:
    """An unanchored pattern matches at any depth, so a bare `Makefile` would own every nested one and a
    bare `settings.html` would own any file of that name in the tree. That is a wider claim than #914
    makes, and a wider claim quietly is worse than a narrow one loudly."""
    unanchored = [pattern for pattern, _ in rules() if not pattern.startswith("/")]
    assert not unanchored, f"unanchored CODEOWNERS rule(s): {unanchored}"


def _directory(value: str) -> Path:
    """Resolve a Dependabot `directory:` against the repository root.

    `/` means the root, and `REPO / "/"` is `Path("/")` — the same trap in pathlib form as the one #653's
    GHCR read fell into, and it fails by pointing the guard at the filesystem instead of at the lockfile.
    """
    return REPO if value in ("/", "") else REPO / value


def test_the_dependabot_entries_point_at_manifests_those_ecosystems_read() -> None:
    """Same class of failure, other file: an entry whose directory does not hold the manifest is a bot
    that opens no pull requests, which is indistinguishable from a quiet week."""
    doc = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    assert doc["version"] == 2
    entries = doc["updates"]
    ecosystems = {entry["package-ecosystem"] for entry in entries}
    assert ecosystems == {"uv", "github-actions"}

    # One entry for the workspace: the root `uv.lock` resolves all three members, so a per-member entry
    # would be a second bot chasing the same lock.
    uv_entries = [entry for entry in entries if entry["package-ecosystem"] == "uv"]
    assert len(uv_entries) == 1, "the workspace resolves through one lockfile at the root"
    assert uv_entries[0]["directory"] == "/", "the uv entry must point at the workspace root"

    for entry in entries:
        directory = _directory(entry["directory"])
        name = entry["package-ecosystem"]
        assert directory.is_dir(), f"{name}: directory {entry['directory']!r} is not in the tree"
        if name == "uv":
            assert (directory / "uv.lock").is_file(), "the uv entry does not point at the workspace lock"
            assert (directory / "pyproject.toml").is_file(), "the uv entry does not point at the manifest"
        else:
            workflows = list((REPO / ".github" / "workflows").glob("*.yml"))
            assert workflows, "the github-actions entry has no workflow in .github/workflows to update"


def test_the_bots_are_weekly_and_capped_so_they_cannot_outpace_review() -> None:
    """#914's point is that a bump becomes a pull request in the review queue. A daily bot with an
    uncapped open limit turns that queue into a firehose, and the free plan's runner quota is shared with
    `checks.yml`, which is the job whose green means a deploy was allowed."""
    entries = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))["updates"]
    for entry in entries:
        assert entry["schedule"]["interval"] == "weekly", f"{entry['package-ecosystem']} is not weekly"
        assert entry["open-pull-requests-limit"] <= 5, f"{entry['package-ecosystem']} can open too many at once"
