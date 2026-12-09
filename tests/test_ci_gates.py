"""#599: the cheap gates run in CI, and the shape of that run is pinned here.

`make lint`, `make typecheck` and `make tycheck` existed only on a developer machine, so a change ruff
would have caught reached `devnext` silently. #422 is the measured cost: four dead `# type: ignore`
comments accumulated precisely because nothing read them, each one hiding a real annotation lie.

`.github/workflows/checks.yml` is the fix. What this file guards is the way a CI gate fails, which is not
by breaking — it is by quietly stopping:

- **a step that stops running.** A gate whose command is commented out, renamed, or pointed at a Makefile
  target that no longer exists reports success. So the three targets are read off the workflow and checked
  against the Makefile's own target list: a rename on either side is red here.
- **a grant that grew.** The gate holds no credential today (`contents: read`, nothing else), and that is
  what makes it safe to leave switched on. `packages: write` or a `secrets.` reference appears in the
  publish workflow because it has to; appearing here would be a different kind of job.
- **a trigger that widens.** The publish workflow's own note is that a fork's pull request runs nothing
  there, and that is a property someone chose. Adding a `pull_request` trigger to any workflow in the
  repository changes what GitHub's "allow all actions" setting means for all of them, so it is decided
  once, on the open ticket (#599), not as a side effect of adding a job.
- **a tag entry that says nothing.** A `tags:` attribute the action does not know is parsed and ignored,
  so the entry keeps publishing what it published before the fix and the run is green — #423 published
  the unprefixed `0.1.1` twice that way. The last three tests read the entries against the action's own
  attribute list, assert the release spelling is the `v`-prefixed one the documents name, and hold both
  publish paths to a step that checks the resolved tag list before the image is built.

The gate covers the branches that ship, read off the publish job's family table rather than restated: a
branch with no tag family publishes nothing, and gating it would be a run nobody acts on.

Nothing here re-checks the product's retired names: `tests/test_image_names.py` walks the whole tree,
`.github/workflows` included, and pins every surviving occurrence to a file and a count (#582, #596), so a
new workflow is already inside that guard.

Both workflows are read as YAML — `pyyaml` is a router dependency already, and parsing the file is what
lets these assertions name a *missing* step instead of a formatting quirk. The one document quirk worth
knowing: GitHub's `on:` key is YAML's boolean `true`, so the trigger block lives under `True` here.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
GATES = WORKFLOWS / "checks.yml"
PUBLISH = WORKFLOWS / "images.yml"

# The three cheap gates #599 names. Not `test`: that half is an open cost decision on the same ticket, and
# a list here that quietly included it would be a decision made by a test.
GATE_TARGETS = ("lint", "typecheck", "tycheck")


def workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(doc: dict) -> dict:
    """The `on:` block. YAML reads that key as the boolean `True`; both spellings are accepted."""
    for key in ("on", True):
        value = doc.get(key)
        if isinstance(value, dict):
            return value
    raise AssertionError("workflow has no `on:` block")


def steps(doc: dict) -> list[dict]:
    jobs = doc.get("jobs") or {}
    assert jobs, "workflow declares no jobs"
    return [step for job in jobs.values() for step in (job.get("steps") or [])]


def make_targets() -> set[str]:
    """Target names the Makefile actually defines (a rule starting at column 0)."""
    text = (REPO / "Makefile").read_text(encoding="utf-8")
    return set(re.findall(r"^([A-Za-z0-9_-]+):", text, re.M))


def publish_families() -> dict[str, str]:
    """The branches the publish job will build for, read off its own family table."""
    text = PUBLISH.read_text(encoding="utf-8")
    table = re.search(r"FAMILIES\s*=\s*\{(.*?)\}", text, re.S)
    assert table, "the publish job's family table is gone: the gate's branch list has no source to follow"
    return dict(re.findall(r'"([^"]+)":\s*"([^"]+)"', table.group(1)))


# --------------------------------------------------------------------------- the gate exists ---------

def test_the_gate_workflow_runs_each_cheap_make_gate():
    """Every gate #599 lists is a step here, spelled the way the Makefile spells it."""
    commands = [step.get("run", "") for step in steps(workflow(GATES))]
    for target in GATE_TARGETS:
        assert any(re.fullmatch(rf"make {target}", command) for command in commands), \
            f"make {target} is not a step of {GATES.name}: {commands}"


def test_the_gate_workflow_calls_targets_the_makefile_defines():
    """A target renamed on one side only is a green CI run that checks nothing."""
    targets = make_targets()
    for step in steps(workflow(GATES)):
        command = step.get("run")
        if command is None:
            continue  # a `uses:` step: checkout and toolchain setup, nothing to gate
        match = re.fullmatch(r"make ([A-Za-z0-9_-]+)", command)
        assert match, f"unrecognised step command: {command!r}"
        assert match.group(1) in targets, f"{GATES.name} runs `make {match.group(1)}`, not a Makefile target"


def test_every_reported_gate_runs_even_after_an_earlier_one_fails():
    """A commit with both a lint problem and a typing problem gets both named, not the first only.

    `if: always() && !cancelled()` is what does it: a step that inherits the default is skipped once a
    sibling fails, so the second half of a broken commit stays invisible until someone fixes the first half
    and pushes again. The job still fails — `always()` runs the step, it does not excuse it.
    """
    gated = [step for step in steps(workflow(GATES)) if str(step.get("run", "")).startswith("make ")]
    assert len(gated) == len(GATE_TARGETS), gated
    for step in gated:
        assert step.get("if") == "always() && !cancelled()", \
            f"{step.get('name')} is skipped when an earlier gate fails"


# --------------------------------------------------------------------- the gate holds nothing ---------

def test_the_gate_workflow_holds_no_credential_or_write_scope():
    """`contents: read` and nothing else: a gate nobody has to audit.

    The publish job carries `packages: write` because publishing is its job. A check job that holds a
    registry or a secret is a check someone has to re-audit every time the file changes, and gates that
    need auditing get switched off.
    """
    doc = workflow(GATES)
    assert doc.get("permissions") == {"contents": "read"}, doc.get("permissions")
    # Matched as a YAML grant, not as a mention: this file explains the grant it does *not* make, and prose
    # about a scope is not the scope. An expression reference to a secret is caught the same way.
    text = GATES.read_text(encoding="utf-8")
    grants = re.findall(r"^\s+([a-z-]+):\s*(read|write|none)$", text, re.M)
    assert grants == [("contents", "read")], grants
    assert not re.search(r"\$\{\{\s*secrets\.", text), "the gate references a secret; it has no reason to"
    assert "workflow_dispatch" in triggers(doc), "no manual run means no way to re-check an older ref"


def test_the_gate_workflow_does_not_trigger_on_pull_requests():
    """The fork decision belongs on #599, not inside a job that happened to need one.

    `images.yml` states the property it wants preserved — a fork's pull request runs nothing there, so its
    `packages: write` grant is unreachable from outside the repository. Any workflow in the repo gaining a
    `pull_request` trigger changes what GitHub's "allow all actions" setting means for the whole repository.
    Removing this assertion is the point at which that decision has been made and recorded.
    """
    doc = workflow(GATES)
    assert "pull_request" not in triggers(doc), (
        "a `pull_request` trigger was added to the gate; #599 has to rule on what that means for the "
        "repository's Actions settings before it exists"
    )


# ------------------------------------------------------------- the gate covers what ships ---------

def test_the_gate_runs_for_the_branches_the_publish_job_builds():
    """Gating a branch that publishes nothing is a run nobody acts on; skipping one that ships is the gap.

    The branch list is derived from the publish job's own family table rather than restated, so the two
    files cannot drift: a new shipping branch has to join the family table to build an image, and the gate
    follows it there.
    """
    families = publish_families()
    branches = triggers(workflow(GATES)).get("push", {}).get("branches", [])
    assert set(branches) == set(families), (
        f"gate branches {sorted(branches)} do not match the publishing branches {sorted(families)}"
    )
    assert families.get("devnext") == "dev", families


# ------------------------------------------------------------- the tags that get published ---------

# `tags:` entries are key-value lists, and an attribute the action does not know is **not** an error and
# not a warning: it is parsed as a key and ignored. `v0.1.1` therefore published `0.1.1`/`0.1`/`latest`
# twice — once under `prefix_pattern=v` (#423), which `type=semver` has never accepted — and both runs
# were green, because the only thing that changed was a string nobody read. The attribute sets below are
# `docker/metadata-action@v5`'s own: the four global attributes (`enable`, `priority`, `prefix`,
# `suffix`) plus the per-type ones, from its README's "Extended attributes and default values" blocks.
GLOBAL_TAG_ATTRS = {"type", "enable", "priority", "prefix", "suffix"}
TYPE_TAG_ATTRS: dict[str, set[str]] = {
    "semver": {"pattern", "value", "match"},
    "pep440": {"pattern", "value", "match"},
    "match": {"pattern", "group", "value"},
    "ref": {"event"},
    "raw": {"value"},
    "sha": {"format"},
    "schedule": {"pattern"},
    "edge": {"branch"},
}


def tag_entries(step_id: str) -> list[dict[str, str]]:
    """The parsed `tags:` entries of one metadata step, as attribute dicts."""
    step = next((s for s in steps(workflow(PUBLISH)) if s.get("id") == step_id), None)
    assert step, f"the publish job has no step with id {step_id!r}"
    raw = (step.get("with") or {}).get("tags")
    assert isinstance(raw, str) and raw.strip(), f"{step_id} declares no tags"
    entries = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        # No `tags:` value in this file contains a comma inside itself, which is the same limitation the
        # action's own CSV-ish parser has — so splitting here cannot disagree with what gets published.
        attrs = dict(pair.split("=", 1) for pair in line.split(",") if "=" in pair)
        assert "type" in attrs, f"{step_id}: entry {line!r} has no `type`"
        entries.append(attrs)
    return entries


def test_every_tag_entry_uses_attributes_the_action_knows():
    """The mechanical half of #423: a misspelled attribute is a silent no-op, so it is a red test.

    The failure is invisible in exactly the direction that matters — the entry keeps working and keeps
    publishing the *old* spelling — so a release can ship a tag no document names and no run can see.
    An attribute name outside the action's own list is a mistake on first writing it, and naming the
    entry that has it is more use than the registry being the one to tell you.
    """
    for step_id in ("meta-release", "meta-dev"):
        for entry in tag_entries(step_id):
            allowed = GLOBAL_TAG_ATTRS | TYPE_TAG_ATTRS.get(entry["type"], set())
            unknown = sorted(set(entry) - allowed)
            assert not unknown, (
                f"{step_id} entry {entry} uses {unknown}, which docker/metadata-action does not "
                f"know; it would be parsed and ignored, and the tag would silently keep its old "
                f"spelling. Known attributes for type={entry['type']}: {sorted(allowed)}")


def test_a_release_publishes_the_v_prefixed_tag_and_latest():
    """The spelling every document and every compose file names, asserted where it is decided (#423).

    `{{version}}` renders `v0.1.1` as `0.1.1`, so the `v` has to be *added* by `prefix=v`. A step
    assertion in the workflow checks the same thing at run time from the action's resolved output; this
    checks the source, which is the half that can fail before a release is cut rather than after a
    private package has been half-published across two matrix legs.
    """
    entries = tag_entries("meta-release")
    semver = [e for e in entries if e["type"] == "semver"]
    assert [e.get("pattern") for e in semver] == ["{{version}}", "{{major}}.{{minor}}"], semver
    for entry in semver:
        assert entry.get("prefix") == "v", f"semver entry {entry} publishes the unprefixed spelling"
    assert any(e["type"] == "raw" and e.get("value") == "latest" and "prefix" not in e
               for e in entries), (
        "there is no unprefixed `latest`: a prefixed latest would be a tag nobody types, and the "
        "documents that say `:latest` would be pointing at a tag this job never writes")


def test_both_publish_paths_guard_the_tags_they_claim():
    """Every trigger asserts its own resolved tag list before the image is built (#525, #423).

    Both triggers had the same hole and paid for it once each: a branch run with no `id` on its family
    step emitted `eee8673` and a bare timestamp, and a release run with an unknown attribute emitted the
    unprefixed triple. Checking the action's own output is the cheap registry question — it cannot see a
    push that failed to land, but it does see the class of bug both of these were, and it costs no
    credential and no half-published release.
    """
    doc = workflow(PUBLISH)
    guards = [s for s in steps(doc) if "tags are the" in str(s.get("name", ""))]
    assert len(guards) == 2, [s.get("name") for s in guards]
    for guard in guards:
        env = guard.get("env") or {}
        claimed = [v for v in env.values() if isinstance(v, str) and "steps.meta-" in v]
        assert claimed, f"{guard.get('name')} does not read a metadata step's outputs"
        assert "python3" in guard.get("run", ""), f"{guard.get('name')} is a log line, not a guard"
        assert "sys.exit(1)" in guard.get("run", ""), f"{guard.get('name')} cannot fail the run"
    # And the two guards are for different triggers, or one of them is dead code.
    assert {g.get("if") for g in guards} == {"github.ref_type == 'tag'", "github.ref_type != 'tag'"}
