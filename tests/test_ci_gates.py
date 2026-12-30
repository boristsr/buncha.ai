"""#599: the cheap gates run in CI, and the shape of that run is pinned here.

`make lint`, `make typecheck` and `make tycheck` existed only on a developer machine, so a change ruff
would have caught reached the integration branch silently. #422 is the measured cost: four dead `# type: ignore`
comments accumulated precisely because nothing read them, each one hiding a real annotation lie.

`.github/workflows/checks.yml` is the fix. What this file guards is the way a CI gate fails, which is not
by breaking — it is by quietly stopping:

- **a step that stops running.** A gate whose command is commented out, renamed, or pointed at a Makefile
  target that no longer exists reports success. So the three targets are read off the workflow and checked
  against the Makefile's own target list: a rename on either side is red here.
- **a pin that was never installed.** #599's ruling makes `uv.lock` the toolchain pin. Two commands do
  that, and neither one does the other's job: `uv lock --check` refuses a manifest that has moved away
  from the lock, and `uv sync --frozen` installs the lock without re-resolving it. The gate's own steps are
  `uv run`, which re-resolves a stale lock and rewrites the file, so a workflow without the pair reads like
  it obeys the lock while obeying the ranges. One test requires both commands, one requires the check
  before the install, one requires both before the first gate, and one keeps every tool version out of the
  file so a number lives in exactly one place.
- **a grant that grew.** The gate holds no credential (`contents: read`, nothing else), and that is what makes
  it safe to leave switched on *and* what makes its pull-request trigger an ordinary lint run rather than a
  privilege. `packages: write` or a `secrets.` reference appears in the publish workflow because it has to;
  appearing here would be a different kind of job. Since the trigger fires on someone else's pull request,
  the actions the job fetches are pinned to their owners too: a `uses:` line runs before any `run:` step, on
  unreviewed input.
- **a trigger that widens.** The gate runs on a pull request because #599's ruling asks for the three checks
  "on a push or a PR" and comment 25660 asked for that half by name after the first version of the file
  declined it. Two things that decision depends on are asserted rather than remembered: `pull_request_target`
  — the spelling that runs the base branch's workflow with base-level access — never appears, and the PR
  branch list is the same list as the push one, so a shipping branch cannot be gated on its push while its
  pull request is skipped. The publish workflow still takes neither trigger, which is what keeps its
  `packages: write` grant unreachable from outside.
- **a suite split by trigger, and re-split by whoever edits the file next.** #599's ruling 27371 put the
  quick set (`make test-quick`, ~7 min) on every push and pull request and the slow set (`make test-long`,
  ~20 min of real sockets and real clocks) on a nightly schedule, and rejected folding the slow class into
  the per-merge run. What that ruling actually protects is a *shape*, so the shape is asserted: the quick
  target is a step of the per-merge job, the slow target is not, the job that runs it is reachable only from
  `schedule` (and the manual run), and the run's concurrency key separates a nightly from a push so a commit
  landing at 03:23 cannot cancel the twenty minutes the ruling chose to spend nightly.
- **a tag entry that says nothing.** A `tags:` attribute the action does not know is parsed and ignored,
  so the entry keeps publishing what it published before the fix and the run is green — #423 published
  the unprefixed `0.1.1` twice that way. The last three tests read the entries against the action's own
  attribute list, assert the release spelling is the `v`-prefixed one the documents name, and hold both
  publish paths to a step that checks the resolved tag list before the image is built.
- **a release that is half-published.** Those steps trust the action's own output, which is the right
  thing to trust about a tag spelling and blind to a push that never landed, and the build matrix runs
  with `fail-fast: false` — so a release where `buncha-ai` published and `buncha-ai-tunnel` did not is a
  green run. #625's ruling adds a job after the matrix that asks GHCR for both packages' tag lists, and
  the tests after it hold the shape that makes it worth having: it `needs` the build job, it checks every
  name the matrix publishes, it asks the registry rather than the action, it duplicates the family table
  only because a matrix job's outputs are unreadable across jobs (so the two copies are asserted equal),
  it reports without un-publishing anything, and it prefers the run's own token so the guard cannot
  become a release blocked behind a secret nobody has created.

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
import textwrap
import urllib.request
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
GATES = WORKFLOWS / "checks.yml"
PUBLISH = WORKFLOWS / "images.yml"

# The three cheap gates #599 names, plus the quick test set ruling 27371 ¶1 added to the same run. Kept as
# two lists rather than one, because the two halves answer different questions here: the cheap gates are
# "seconds each", and the quick set is the part whose absence from CI was the whole cost of #422's class of
# bug reaching the integration branch un-noticed. The slow target is **not** in either list — `SLOW_TARGET` is a thing to
# assert *absent* from the per-merge run.
GATE_TARGETS = ("lint", "typecheck", "tycheck")
QUICK_TARGET = "test-quick"
SLOW_TARGET = "test-long"
PER_MERGE_TARGETS = (*GATE_TARGETS, QUICK_TARGET)

# The one `run:` line in the file that is not a Makefile target: the pair #599's ruling installs with, and
# the pair whose order matters. `uv sync --frozen` is the pin; `uv lock --check` is what notices a manifest
# that has moved away from the lock, which `--frozen` does not. Kept as a constant so the tests that
# require them and the test that permits them cannot drift into permitting something else.
PIN = ("uv lock --check", "uv sync --frozen")

# The action owners `checks.yml` may run: GitHub's own (`actions/checkout`) and the uv installer the
# lockfile pin needs (`astral-sh/setup-uv`). The list matters because the job fires on a pull request, where
# these actions execute on input nobody has reviewed — see the test that reads it.
ACTION_OWNERS = ("actions/", "astral-sh/")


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


def job(doc: dict, name: str) -> dict:
    """One job by name. `steps` is deliberately flat — it is the right shape for "does this file ever run X"
    and the wrong one for "does the run that gates a merge do X", which is what the suite split turns on."""
    jobs = doc.get("jobs") or {}
    assert name in jobs, f"{name} is not a job of this workflow: {sorted(jobs)}"
    return jobs[name]


def run_lines(doc: dict) -> list[str]:
    """Every command the job runs, one entry per shell line, in the order the runner would run them.

    One entry per *line* because the toolchain install is a two-line block scalar, and the order inside it
    is one of the things this file pins — a step is too coarse to assert that two of its own lines swap.
    """
    return [
        line.strip()
        for step in steps(doc)
        for line in str(step.get("run") or "").splitlines()
        if line.strip()
    ]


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


def matrix_packages() -> list[str]:
    """The images one release run publishes, in matrix order — the list a half-release hides against."""
    include = (workflow(PUBLISH).get("jobs") or {})["image"]["strategy"]["matrix"]["include"]
    names = [entry["name"] for entry in include]
    assert names, "the publish job's matrix declares no images"
    return names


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
    for line in run_lines(workflow(GATES)):
        if line in PIN:
            continue  # the pinned install: the other half of this file's contract, and not a Makefile call
        match = re.fullmatch(r"make ([A-Za-z0-9_-]+)", line)
        assert match, f"unrecognised step command: {line!r}"
        assert match.group(1) in targets, f"{GATES.name} runs `make {match.group(1)}`, not a Makefile target"


# --------------------------------------------------------------------- the gate's toolchain is pinned ----

def test_the_gate_installs_the_locked_toolchain_and_checks_the_lock_is_current():
    """#599's ruling names the mechanism, and a comment saying "the lockfile is the pin" is not it.

    Both commands, because they do different jobs and neither does the other's — both measured here.
    `uv sync --frozen` installs the lock and never re-resolves, which is the pin, and it does *not* notice
    a manifest that has drifted from it: a widened `ruff>=0.17.1` with no relock printed
    `Checked 78 packages` and exited 0. `uv lock --check` is the one that refuses. A workflow with only
    the first would be pinning the install and silently unpinning the resolve.
    """
    lines = run_lines(workflow(GATES))
    for command in PIN:
        assert command in lines, f"{GATES.name} never runs {command!r}: {lines}"


def test_the_staleness_check_precedes_the_frozen_install():
    """`--check` first, or the install it was meant to guard has already decided nothing.

    The order inside the step is load-bearing for the same reason the step's position is: a frozen install
    that runs first has already installed the stale lock, and a check after it reports a disagreement
    nobody is being protected from.
    """
    lines = run_lines(workflow(GATES))
    assert lines.index(PIN[0]) < lines.index(PIN[1]), lines


def test_the_pinned_install_completes_before_any_gate_runs():
    """An install after the gates is an install that gates nothing.

    Order, not existence, is what makes the pin real: the gates are `uv run ruff check .` and friends, and
    a bare `uv run` re-resolves a stale lock and rewrites `uv.lock` in the checkout — measured, one
    modified `uv.lock` appeared from a single `uv run ruff --version` after a widened floor. So if a `make`
    step came first, that step's own resolve would have chosen the toolchain already and the frozen step
    would only confirm a set the gate had silently picked.
    """
    lines = run_lines(workflow(GATES))
    assert max(lines.index(command) for command in PIN) < min(
        lines.index(f"make {target}") for target in GATE_TARGETS
    ), lines


def test_the_gate_names_no_tool_version_anywhere():
    """The version lives in one file. Duplicating it here is the drift this rule exists to prevent.

    #599 rejects exact-version pinning in the workflow for the same reason it rejects an unpinned resolve:
    `pyproject.toml` sets floors, `uv.lock` resolves them, and a second copy of a number has to be
    remembered. Actions are pinned by full commit SHA (#1039), not by tool version, so the rule stays
    about tool versions and the action pin is checked separately.
    """
    for number, line in enumerate(GATES.read_text(encoding="utf-8").splitlines(), 1):
        for tool in ("ruff", "mypy", "ty"):
            assert not (re.search(rf"\b{tool}\b", line) and re.search(r"\d+\.\d+", line)), (
                f"{GATES.name}:{number} pins or quotes a {tool} version: {line.strip()}"
            )


def test_the_quick_set_is_a_step_of_the_merge_gate_and_the_slow_set_is_not():
    """#599's ruling 27371 splits the suite by trigger, and a workflow edit can undo that quietly.

    The shape before this ruling was the reverse: the suite was out of CI altogether, and this test asserted
    its absence — *"a workflow edit that added `make test` would be that question answered by whoever typed
    it"*. Ruling 27371 is that question answered, and ¶5 says which half joins the push/PR run (the quick
    set) and which goes nightly (the slow set). The assertion inverts accordingly and keeps its original
    purpose: nobody folds a decision into the file by typing a step, and nobody drags the ~20-minute,
    real-clock half back onto every merge, where the ruling says its flakier members would gate it.
    """
    merge_lines = [
        line.strip()
        for step in job(workflow(GATES), "gates")["steps"]
        for line in str(step.get("run") or "").splitlines()
    ]
    assert f"make {QUICK_TARGET}" in merge_lines, (
        f"the quick set is no longer a step of the run that gates a merge: ruling 27371 ¶1 is that "
        f"`make {QUICK_TARGET}` runs on every push and pull request to a shipping branch: {merge_lines}"
    )
    assert not [line for line in merge_lines if re.fullmatch(rf"make {SLOW_TARGET}", line)], (
        "the slow set is on the merge gate: ruling 27371 ¶2 keeps it nightly precisely because ~20 min of "
        "real sockets and real clocks, with the class's two intermittent tests, would gate every merge"
    )


def test_the_slow_set_runs_on_a_schedule_and_on_nothing_that_merges():
    """A job the ruling calls nightly is only nightly if its trigger and its `if` both say so.

    Two halves, because either can drift alone. `schedule` can vanish and leave the job dead — a step that
    never runs is the failure mode this whole file is written against. Or the job can keep the schedule and
    gain a looser `if`, and then a pull request spends twenty minutes on the half the ruling kept off the
    merge path.

    The scheduled branch is a subset of the gated branches on purpose: GitHub fires a schedule from the file
    as it sits on the branch it names, so a nightly over a branch nothing merged into today re-runs the same
    twenty minutes for no commit. It must still be one of the shipping families, or the nightly is testing a
    branch that cannot ship.
    """
    doc = workflow(GATES)
    sched = triggers(doc).get("schedule")
    assert sched, "no `schedule` trigger: the slow set is never run by anything"
    scheduled = {one["branches"][0] for one in sched} if isinstance(sched, list) else set()
    gated = set(triggers(doc).get("push", {}).get("branches", []))
    assert scheduled and scheduled <= gated, (
        f"nightly branches {sorted(scheduled)} are not a subset of the shipping branches {sorted(gated)}"
    )
    slow = job(doc, "slow-suite")
    condition = str(slow.get("if") or "")
    assert "schedule" in condition, (
        f"the slow job's `if` is {condition!r}: without the event named, a push runs the set the ruling "
        "put nightly"
    )
    assert "pull_request" not in condition and "push" not in condition, (
        f"the slow job's `if` is {condition!r}: it runs on an event that merges code"
    )
    assert any(re.fullmatch(rf"make {SLOW_TARGET}", str(step.get("run") or "").strip())
               for step in slow["steps"]), f"the slow job never runs `make {SLOW_TARGET}`"
    assert {QUICK_TARGET, SLOW_TARGET} <= make_targets(), (
        f"the Makefile defines neither {QUICK_TARGET} nor {SLOW_TARGET}: CI's two halves and the developer's "
        "`make test-quick` / `make test-long` are no longer the same commands"
    )


def test_a_push_cannot_cancel_the_nightly_run():
    """The run least likely to be re-run on purpose is the one a stray push must not interrupt.

    `concurrency.group` is per **run**, not per job, and this workflow cancels an in-flight run on the same
    key (`cancel-in-progress: true`) — which is right for two pushes to one branch and wrong for a nightly
    and a push, which share a branch and share nothing else worth cancelling. `github.event_name` in the key
    is what separates them; a later edit that "simplifies" the expression back to `checks-${ github.ref }`
    would silently hand every 03:23 commit a veto over the slow set.
    """
    group = str((workflow(GATES).get("concurrency") or {}).get("group") or "")
    assert "github.event_name" in group, (
        f"concurrency group {group!r}: a push to the scheduled branch now shares a key with the nightly and "
        "cancels it, because `cancel-in-progress` is true"
    )
    assert "github.ref" in group, (
        f"concurrency group {group!r}: without the ref, two branches' runs cancel one another"
    )
    assert workflow(GATES)["concurrency"].get("cancel-in-progress") is True, (
        "pushes no longer supersede each other; a gate that queues behind its own superseded run reports "
        "on stale code"
    )


def test_every_reported_gate_runs_even_after_an_earlier_one_fails():
    """A commit with both a lint problem and a typing problem gets both named, not the first only.

    `if: always() && !cancelled()` is what does it: a step that inherits the default is skipped once a
    sibling fails, so the second half of a broken commit stays invisible until someone fixes the first half
    and pushes again. The job still fails — `always()` runs the step, it does not excuse it.

    The quick set is counted with the cheap gates for the same reason (ruling 27371 ¶4 names latency, not
    minutes, as the constraint): a run whose lint is red should still answer whether the change broke
    behaviour. The nightly job is not in this list — its single step belongs to a run that has no earlier
    step to be skipped by.
    """
    gated = [step for step in steps(workflow(GATES))
             if str(step.get("run", "")).strip() in {f"make {t}" for t in PER_MERGE_TARGETS}]
    assert len(gated) == len(PER_MERGE_TARGETS), gated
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


def test_the_gate_workflow_triggers_on_pull_requests_to_the_shipping_branches():
    """#599's ruling says the gates run "on a push or a PR"; comment 25660 asked for the missing half by name.

    The first version of `checks.yml` refused this trigger, and its reason was real: a `pull_request` trigger
    anywhere in the repository changes what GitHub's "allow all actions" setting means for all of them. The
    maintainer read that reason and asked for the trigger anyway (25660), which is the ruling this test
    enforces — and the thing that makes the answer safe is the grant next door, not the trigger: a job with
    `contents: read` and no secret can only lint the code it was handed.

    Two spellings have to stay different, so both are asserted. `pull_request` checks the pull request's
    merge commit with a read-only token and no secrets. `pull_request_target` runs the **base** branch's
    workflow with base-level access, so a pull request would execute whatever the merged file says before
    anyone reviewed it — the one spelling a repository with a publish job cannot carry.

    And the PR branch list must be the push branch list. Two lists that drift mean a change to a shipping
    branch is gated on its merge but not on the review that decides to merge it, which is the gap #599's
    wording was closing.
    """
    doc = workflow(GATES)
    trig = triggers(doc)
    assert "pull_request" in trig, (
        "the gate no longer runs on pull requests: ruling 23348 ¶1 is that these three checks run on a push "
        "or a PR, and 25660 is the maintainer asking for this trigger after the first version declined it"
    )
    assert "pull_request_target" not in trig, (
        "`pull_request_target` runs the base branch's workflow with base-level access: it is the spelling "
        "that puts this repository's credentials in reach of a pull request"
    )
    assert (trig["pull_request"] or {}).get("branches") == (trig["push"] or {}).get("branches"), (
        f"the pull-request trigger gates {sorted((trig['pull_request'] or {}).get('branches', []))} while "
        f"the push trigger gates {sorted((trig['push'] or {}).get('branches', []))}: one list, or a shipping "
        "branch can be gated after the merge and not before it"
    )


def test_a_pull_request_run_of_the_gate_holds_nothing_and_runs_nothing_unnamed():
    """A stranger can now start this job, so what it can reach is pinned as YAML rather than as intent.

    Two things make that run harmless, and a workflow edit that adds one step can lose either without anyone
    meaning to: the grant (matched as a YAML grant above, because prose about a scope is not the scope), and
    the set of actions the job fetches and runs. A `uses:` line is the quieter of the two — it runs before
    every `run:` step, at whatever version it names, on input nobody has reviewed. So the owners are listed,
    and an action from anywhere else has to arrive with the decision that widened the list. #418's hardening
    note (docs/security.md §12 item 15) asks for the same discipline as an Actions allowlist in the
    repository settings; this is the copy the repository can check by itself.
    """
    doc = workflow(GATES)
    assert "pull_request" in triggers(doc), "no pull-request trigger, so this guard's premise has gone with it"
    assert doc.get("permissions") == {"contents": "read"}, doc.get("permissions")
    text = GATES.read_text(encoding="utf-8")
    assert not re.search(r"\$\{\{\s*secrets\.", text), "the gate references a secret; it has no reason to"
    for step in steps(doc):
        ref = str(step.get("uses") or "")
        if not ref:
            continue  # a `run:` step is the Makefile target, and every one of those is checked above
        assert ref.startswith(ACTION_OWNERS), (
            f"{step.get('name') or ref} runs an action outside {ACTION_OWNERS} on a job that fires on "
            "someone else's pull request"
        )


# ------------------------------------------------------------- the gate covers what ships ---------

def test_the_gate_runs_for_the_branches_the_publish_job_builds():
    """Gating a branch that publishes nothing is a run nobody acts on; skipping one that ships is the gap.

    The branch list is derived from the publish job's own family table rather than restated, so the two
    files cannot drift; `dev` is deliberately ungated (it publishes `:dev`), while `main` publishes the
    gated `:latest` family (#943).
    """
    families = publish_families()
    branches = triggers(workflow(GATES)).get("push", {}).get("branches", [])
    gated = {branch for branch, family in families.items() if family != "dev"}
    assert set(branches) == gated, (
        f"gate branches {sorted(branches)} do not match the gated publishing branches {sorted(gated)}"
    )
    assert families.get("dev") == "dev" and families.get("main") == "latest", families


def test_the_publish_workflow_keeps_no_checks_gate_because_option_3_was_ruled_skipped():
    """#933 ruled option 3 skipped: the publish path is gated by the branch invariant, not by a re-run.

    Option 2 put required `checks / gates` on `main` with administrator bypass off, so anything mergeable
    passed the checks before it could publish `:latest`; `dev` is the accepted bleeding-edge path and
    publishes `:dev` without a checks gate. Option 3 (a redundant verify step inside `images.yml`) was
    ruled skipped on the record, and option 4 never was. This guard keeps a later "just add the gates to
    the publish job" edit from quietly returning to the pre-#933 shape (#943).
    """
    publish = workflow(PUBLISH)
    commands = " ".join(str(step.get("run", "")) for step in steps(publish))
    for target in PER_MERGE_TARGETS:
        assert f"make {target}" not in commands, (
            f"images.yml now runs `make {target}`: #933 ruled option 3 skipped, so the checks gate belongs "
            "on main's branch protection, not inside the publish workflow"
        )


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


def test_a_release_publishes_the_v_prefixed_tag_and_stable():
    """The spelling every document and every compose file names, asserted where it is decided (#423, #1187).

    `{{version}}` renders `v0.1.1` as `0.1.1`, so the `v` has to be *added* by `prefix=v`. A step
    assertion in the workflow checks the same thing at run time from the action's resolved output; this
    checks the source, which is the half that can fail before a release is cut rather than after a
    private package has been half-published across two matrix legs.

    The moving entry is `stable`, not `latest` (#1187): `latest` has exactly one writer, the gated
    `main` line (#943). While a release also moved `latest`, the next merge to `main` after a release
    silently re-pointed it at a non-release build — so "the latest release" and "the latest gated
    build" could not both name the same tag, and the quickstarts' `:latest` shipped main commits to
    users who read it as "the release".

    The last assertion is the implicit half of the same split (#1187 review): the action's default
    `flavor: latest=auto` generates a `latest` tag for every `type=semver` entry, and that default
    lives outside the `tags:` list this test parses — so the declared entries above can be exactly
    right while the release still moves `latest` through the back door.
    """
    entries = tag_entries("meta-release")
    semver = [e for e in entries if e["type"] == "semver"]
    assert [e.get("pattern") for e in semver] == ["{{version}}", "{{major}}.{{minor}}"], semver
    for entry in semver:
        assert entry.get("prefix") == "v", f"semver entry {entry} publishes the unprefixed spelling"
    assert any(e["type"] == "raw" and e.get("value") == "stable" and "prefix" not in e
               for e in entries), (
        "there is no unprefixed `stable`: a prefixed stable would be a tag nobody types, and the "
        "documents that say `:stable` would be pointing at a tag this job never writes")
    assert not any(e["type"] == "raw" and e.get("value") == "latest" for e in entries), (
        "a release tag moves `latest` again: #1187 gave the moving release tag the name `stable` so "
        "`latest` has exactly one writer, the gated `main` line (#943) — a release that re-points it "
        "hands the quickstarts' tag to whatever merges to `main` next")
    step = next(s for s in steps(workflow(PUBLISH)) if s.get("id") == "meta-release")
    flavor = (step.get("with") or {}).get("flavor") or ""
    assert "latest=false" in flavor, (
        "the release metadata step does not set `flavor: latest=false`: the action's default "
        "`latest=auto` generates `latest` for every `type=semver` entry, so the release would move "
        "`latest` again — the tag #1187 gave to the gated `main` line alone (#943) — through a path "
        "the `tags:` entries cannot show")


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


# ------------------------------------------------- the release is whole, according to the registry ----

# #625's half of the same class. The guards above trust the metadata action's resolved output, which is
# the right thing to trust for "the entry did not mean what it said" and blind to "the push did not
# land". Ruling 23344 chose the shape — one job that needs both matrix legs and checks both packages
# once, against the registry's own tag list — because the failure that matters is the pair: a
# two-image matrix with `fail-fast: false` reports router-published/agent-missing as a green run, and
# a deployment that pulls one half of a release cannot start a tunnel with the other half.
#
# These tests read the job the way the ones above read the build job: about its shape, because the way
# a CI guard fails is not by breaking but by quietly stopping being asked. Package list, needs-edge,
# the credential's precedence, and the copy that tells an operator which refusal they hit are each the
# thing that would go missing first.

GUARD_STEP_NAME = "Both packages answer for the tags this run pushed"


def registry_guard() -> tuple[str, dict, dict]:
    """The job that asks the registry, its name, and its one step."""
    for name, job in (workflow(PUBLISH).get("jobs") or {}).items():
        for step in job.get("steps") or []:
            if str(step.get("name", "")) == GUARD_STEP_NAME:
                return name, job, step
    raise AssertionError(
        "the publish workflow has no job that asks the registry after the matrix. #625's ruling is that "
        "one step per leg cannot see the other leg, so a half-published release is green today; the "
        "guard has to be a job that `needs: image` and checks both packages once.")


def guard_script() -> str:
    """The guard step's embedded Python, dedented back into something that compiles."""
    _, _, step = registry_guard()
    raw = str(step.get("run") or "")
    assert "<<'PY'" in raw, "the guard step no longer runs a Python heredoc"
    return textwrap.dedent(raw.split("<<'PY'", 1)[1].rsplit("PY", 1)[0])


def literal_mapping(name: str) -> dict[str, str]:
    """One `NAME = {"a": "b", ...}` literal from the guard's own script."""
    table = re.search(rf"{name}\s*=\s*\{{(.*?)\}}", guard_script(), re.S)
    assert table, f"the registry guard no longer states {name}, so nothing ties its copy to the build job's"
    return dict(re.findall(r'"([^"]+)":\s*"([^"]+)"', table.group(1)))


def guard_packages() -> list[str]:
    """The package names the guard asks about, from its `PACKAGES` literal."""
    table = re.search(r"PACKAGES\s*=\s*\((.*?)\)", guard_script(), re.S)
    assert table, "the registry guard no longer states which packages it checks"
    return re.findall(r'"([^"]+)"', table.group(1))


def test_a_job_after_the_matrix_asks_the_registry_about_every_package():
    """The guard is a second job, needs the build job, and covers the matrix's full package list.

    `needs` is the whole point of the shape: a step at the end of a leg cannot see the other leg, and the
    run the ruling names as the cost is exactly the one where one leg published. Reading the package list
    off the matrix rather than restating it is what makes adding a third image to the release a red test
    here rather than a package nobody checks — the same derivation #525's branch list uses.
    """
    name, job, step = registry_guard()
    assert name != "image", "the registry guard has to be a second job, not a step in the build job"
    needs = job.get("needs")
    assert "image" in ([needs] if isinstance(needs, str) else list(needs or [])), (
        f"{name} does not need the build job, so it can report a release before anything was pushed")
    assert guard_packages() == matrix_packages(), (
        "the registry guard checks "
        f"{guard_packages()} but the matrix publishes {matrix_packages()}: a released package nobody "
        "asks the registry about is the hole #625 was filed for")
    assert "python3" in str(step.get("run", "")) and "sys.exit(1)" in guard_script(), (
        "the registry guard is a log line; it has to fail the run")


def test_the_registry_guard_reads_the_registry_and_not_the_action():
    """Ruling 23344's evidence choice: the package's tag list, not the metadata step's claim.

    The action's output is already trusted by the two guards above, and a step cannot read another job's
    step outputs anyway; the check that can see a lost push asks GHCR what the package has. Asserting the
    endpoint and the absence of a `steps.meta-` reference is what keeps a future "simplification" from
    quietly turning this back into a duplicate of the guard that already existed.
    """
    script = guard_script()
    assert re.search(r'f"https://ghcr\.io/v2/.*?/tags/list', script), (
        "the guard no longer builds the OCI tag-list URL, so it is not asking the registry what the "
        "package has — which is the one question #625 was filed to get asked")
    assert "ghcr.io/token" in script, (
        "the pull-scope token exchange is gone; a private package answers the tag list with 401, and a "
        "guard that cannot read reports nothing at all")
    assert "steps.meta-" not in script and "steps.bake" not in script, (
        "the registry guard reads another job's step outputs — which it cannot do — rather than the "
        "registry's answer")
    _, _, step = registry_guard()
    for env_name in ("OWNER", "REF_TYPE", "REF_NAME", "SHA"):
        assert env_name in (step.get("env") or {}), (
            f"{env_name} is missing, so the guard cannot derive the tag names this ref publishes")


def test_the_pagination_link_is_resolved_to_the_registry_origin() -> None:
    """#1233: GHCR's `Link` header is a path, and `urllib.request` refuses a URL with no scheme.

    Run 52410145684 (`publish images`, push `main`) built and pushed both images and then died in the guard
    that is supposed to say the release is whole:

    ```
    ValueError: unknown url type: '/v2/boristsr/buncha-ai/tags/list?last=dev-b35fc2f&n=0'
    ```

    That is `rel="next"` handed straight back to `get`. It stayed green for as long as a package's tags fit
    one page; `:dev` and `dev-<sha>` tags accumulate on every push, so once a package crosses the page
    boundary the guard throws on every run. The failure mode is worth naming: the guard's answer becomes a
    traceback, which is indistinguishable from a release that genuinely lost a package — the one thing
    #625 exists to detect.

    The guard's own `next_link` is executed here rather than grep'd, because the bug is in what the function
    returns and not in whether a line is present.
    """
    script = guard_script()
    start, end = script.index("def next_link"), script.index("def tag_list")
    namespace: dict = {}
    # The guard's own function, executed: the assertion is about what it returns, not about a line existing.
    exec(f"import urllib.parse\n{script[start:end]}", namespace)

    relative = namespace["next_link"](
        '</v2/boristsr/buncha-ai/tags/list?last=dev-b35fc2f&n=0>; rel="next", <https://ghcr.io/x>; rel="last"'
    )
    assert relative == "https://ghcr.io/v2/boristsr/buncha-ai/tags/list?last=dev-b35fc2f&n=0", (
        f"a relative `Link` came back as {relative!r}: urllib refuses it, so the guard cannot read the "
        "second page of any package whose tags paginate")
    urllib.request.Request(relative)  # the call that raised the ValueError in the run

    absolute = namespace["next_link"]('<https://ghcr.io/v2/x/tags/list?n=100>; rel="next"')
    assert absolute == "https://ghcr.io/v2/x/tags/list?n=100", f"an absolute link was rewritten to {absolute!r}"
    assert namespace["next_link"]("") is None, "an unpaginated response must end the walk, not loop"


def test_the_guard_script_is_python_and_the_family_copy_matches_the_build_job():
    """Two shapes that break silently: the heredoc's indentation, and a second family table.

    `run: |` plus a quoted heredoc is YAML block scalar whose content is Python, and the one edit that
    ruins it is an indent — so the test compiles what the runner would run. The family table exists twice
    in this file on purpose (a matrix job's step outputs are unreadable from another job, and hoisting the
    decision into a fourth job would put a dependency in front of the step that decides what `:dev`
    means); duplication with a test is the cheap option, and without the test it is a drift.
    """
    compile(guard_script(), "images.yml registry guard", "exec")
    assert literal_mapping("FAMILY_BY_BRANCH") == publish_families(), (
        "the registry guard's family table disagrees with the build job's, so a branch build is checked "
        "against the wrong tag names — and the build job's table is the one that decides what to publish")


def test_the_registry_guard_reports_and_does_not_roll_back():
    """A red run after a push cannot un-publish, so the wording is part of the design (#625 §4).

    The ruling asks that a failure name the missing package, and say what to re-run, and be honest that
    it is a report rather than a rollback. The deletion half is asserted mechanically: an un-publish
    feature would arrive as a DELETE against the registry API, and the packages that did publish are what
    every existing puller still needs — re-cutting a tag is the maintainer's call (#423).
    """
    script = guard_script()
    assert "DELETE" not in script, (
        "the registry guard now calls a registry delete; #625 rules it a report, and the packages that "
        "did publish are what every existing puller still needs")
    for phrase in ("does not list", "Re-run the `image`", "Re-run failed jobs", "does not roll back"):
        assert phrase in script, (
            f"the failure wording has lost {phrase!r}: a missing tag has to name its package and the leg "
            "to re-run, and say plainly that nothing is being un-published")
    assert "GITHUB_STEP_SUMMARY" in script, (
        "a red X with no summary table is what the ticket called 'a red X that tells nobody anything "
        "actionable'")


def test_the_registry_read_offers_the_run_token_first_and_records_the_trade():
    """The credential decision is in the file, so nobody has to discover it during a release (#625 §3).

    `secrets.PACKAGE_READ_TOKEN || github.token` is the whole trade: the run's own token first, the
    long-lived read-only PAT only if the maintainer creates it. So the repository's "no registry secret is
    configured anywhere" story in this file's header stays true, and the guard works either way. Pinned
    here because the two failure states are silent in opposite directions — a secret made *required*
    breaks every release until someone creates it, and a guard that quietly stops being able to read
    reports nothing at all.
    """
    _, job, step = registry_guard()
    env = step.get("env") or {}
    assert "secrets.PACKAGE_READ_TOKEN || github.token" in str(env.get("REGISTRY_TOKEN")), (
        "the registry read no longer prefers the run's own token with the secret as an optional "
        "fallback; making the secret required would hold every release until somebody creates it")
    assert (job.get("permissions") or {}).get("packages") == "read", (
        "the read-only job asks for something other than `packages: read`; the build job's `write` is "
        "not this job's to hold")
    script = guard_script()
    for wording in ("PACKAGE_READ_TOKEN", "read:packages", "classic"):
        assert wording in script, f"the refusal wording lost {wording!r}, which is the trade's record"
    # And the trade is still the only optional secret in the file. A second one is a different decision.
    secrets_used = set(re.findall(r"secrets\.[A-Z_]+", PUBLISH.read_text(encoding="utf-8")))
    assert secrets_used == {"secrets.GITHUB_TOKEN", "secrets.PACKAGE_READ_TOKEN"}, secrets_used


# --------------------------------------------------------------- the mirror is main and dev only ----

def test_the_mirror_target_pushes_only_main_and_dev_and_never_prunes():
    """#418's mirror must not publish feature branches or delete branches on GitHub by accident.

    `git push github --all --prune` pushed every local branch and pruned every GitHub-only branch.
    The target is an explicit allow-list of the two shipping branches, and it never prunes.
    """
    text = (REPO / "Makefile").read_text(encoding="utf-8")
    match = re.search(r"(?ms)^mirror:[^\n]*\n((?:\t[^\n]*\n?)+)", text)
    assert match, "the Makefile has no `mirror` target"
    lines = [line.strip().lstrip("@") for line in match.group(1).splitlines()
             if line.strip() and not line.strip().startswith("#")]
    joined = " ".join(lines)
    assert "git fetch origin" in joined, "mirror must fetch Gitea before pushing its refs"
    push = [line for line in lines if line.startswith("git push github")]
    assert len(push) == 1, f"mirror must be one explicit GitHub push: {lines}"
    command = push[0]
    assert "origin/main:refs/heads/main" in command, command
    assert "origin/dev:refs/heads/dev" in command, command
    assert set(re.findall(r":refs/heads/([A-Za-z0-9_.-]+)", command)) == {"main", "dev"}, command
    for forbidden in ("--all", "--prune", "--mirror", "*"):
        assert forbidden not in joined, f"mirror must not use {forbidden!r}: {lines}"


def test_a_github_failure_annotation_property_escapes_the_nodeid(monkeypatch) -> None:
    """#1238 review: workflow-command properties escape `:` and `,`; a nodeid contains `::`."""
    import io
    import sys
    from types import SimpleNamespace

    from conftest import _annotate_github_failure

    buf = io.StringIO()
    monkeypatch.setattr(sys, "__stdout__", buf)
    crash = SimpleNamespace(message="assert 1 == 2\nmore", lineno=42)
    report = SimpleNamespace(nodeid="tests/test_x.py::test_a[param,1]",
                             longrepr=SimpleNamespace(reprcrash=crash))
    _annotate_github_failure(report)
    line = buf.getvalue().strip()
    assert line.startswith("::error ")
    props, sep, message = line[len("::error "):].partition("::")
    assert sep == "::", "the only raw `::` is the command's property/message separator"
    assert props == "file=tests/test_x.py,line=42,title=FAILED tests/test_x.py%3A%3Atest_a[param%2C1]"
    assert message == "assert 1 == 2%0Amore"
