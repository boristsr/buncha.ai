"""#914 item 3: the shape of the code scan, pinned so a scanner cannot quietly stop scanning.

`.github/workflows/codeql.yml` is CodeQL over the shipped tree — the control #914 asks for and
distinguishes from #911's prguard: "#914 items are the controls; #911 is triage that sits behind them".
A scanner fails in a way a test suite does not. It does not break; it reports nothing, and a run that
reports nothing is green. So the assertions here are about the parts that can be removed without a red
check:

- **the branch it scans.** A scanner pointed at a branch nobody deploys produces alerts nobody reads.
  Its branch lists are checked against each other, the same rule `tests/test_ci_gates.py` holds on the
  gate: a branch gated on its push cannot be unscanned on its pull request.
- **the trigger that widens.** `pull_request_target` runs the base branch's workflow with base-level
  access before anyone has read the change. Its absence is asserted, not remembered.
- **the grant.** Code scanning needs `security-events: write` and nothing else. The workflow-level grant
  is read-only, and no step may reference a secret: this job can fire on a stranger's pull request, so a
  credential in it would be the credential a fork's code reaches — the exact reason prguard (#911) does
  not run in Actions at all.
- **the upload that a fork cannot make.** GitHub gives a fork's pull request a read-only token, so an
  unconditional upload is not "the scan found nothing", it is a 403 that reads as a broken scanner. The
  analyzer's `upload` input must be the expression that turns the upload off exactly there, and it must
  yield the action's own `always`/`never` literals: `analyze` reads the string `"false"` as
  `failure-only`, which still posts a debugging SARIF on a failed run.
- **the path input, not the path output.** `analyze` writes SARIF where its `output` input says.
  `sarif-output` is what the action *reports*, and GitHub ignores an unknown `with:` key, so naming it
  would write into `../results` outside the checkout and the run would report 0 findings like a clean one.
- **a matrix entry that scans nothing.** `javascript` over a tree with no tracked `.js` file would parse,
  run, and answer "0 alerts" forever. That is the same failure `tests/test_codeowners.py` was written
  about — a pattern whose path does not exist protects nothing — so the languages are checked against the
  files they claim to analyze.
- **a build mode that becomes a lie.** `build-mode: none` is true because this repository builds nothing.
  If a compile step is ever added, an interpretation-mode Python database silently stops seeing generated
  code, so the line is asserted as a decision with a file to change.
- **two clocks that must not share a runner slot.** The nightly scan and the nightly slow test set both
  run `main`. Their crons and their concurrency groups are asserted to differ, because the collision that
  matters is one cancelling the other, not one being slow.

Both workflow files are read as YAML, and the same quirk applies as in `tests/test_ci_gates.py`: GitHub's
`on:` key is YAML's boolean `true`.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
SCAN = WORKFLOWS / "codeql.yml"
GATES = WORKFLOWS / "checks.yml"

# The only action owners this job may execute. `github/codeql-action` is the analyzer itself;
# `actions/checkout` is the same pinned checkout the other two workflows use. Anything else is a third
# party running code before the analysis, on input that may be a stranger's.
ACTION_OWNERS = ("actions/", "github/codeql-action/")

# CodeQL's interpreted-language set. The two entries this workflow uses are inside it by construction,
# which is what makes `build-mode: none` legal: the input is only available for interpreted languages and
# for a job that analyzes one language at a time.
INTERPRETED = {"python", "javascript", "ruby"}


def workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(doc: dict) -> dict:
    """The `on:` block. YAML reads that key as the boolean `true`; both spellings are accepted."""
    for key in ("on", True):
        value = doc.get(key)
        if isinstance(value, dict):
            return value
    raise AssertionError(f"{path_name(doc)} has no `on:` block")


def path_name(doc: dict) -> str:
    return str(doc.get("name") or "workflow")


def job(doc: dict, name: str) -> dict:
    jobs = doc.get("jobs") or {}
    assert name in jobs, f"{path_name(doc)} declares no {name} job"
    return jobs[name]


def steps(doc: dict, name: str) -> list[dict]:
    return job(doc, name).get("steps") or []


def step_with(doc: dict, job_name: str, uses_prefix: str) -> dict:
    for step in steps(doc, job_name):
        if str(step.get("uses") or "").startswith(uses_prefix):
            return step
    raise AssertionError(f"{job_name} has no step using {uses_prefix!r}")


def branch_list(value: object) -> list[str]:
    """A trigger's `branches:` list, which GitHub also accepts as a single string."""
    if isinstance(value, dict):
        branches = value.get("branches")
        if isinstance(branches, str):
            return [branches]
        return list(branches or [])
    if isinstance(value, str):
        return [value]
    return []


def crons(doc: dict) -> list[str]:
    schedule = triggers(doc).get("schedule") or []
    entries = schedule if isinstance(schedule, list) else [schedule]
    return [str(entry.get("cron")) for entry in entries if isinstance(entry, dict)]


SCAN_DOC = workflow(SCAN)
GATES_DOC = workflow(GATES)


# --------------------------------------------------------------------------- what gets scanned

def test_the_scan_covers_the_branch_that_ships_and_its_pull_requests() -> None:
    """A scan of a branch nothing deploys is an alert nobody acts on; a PR with no scan is a gap."""
    own = triggers(SCAN_DOC)
    assert branch_list(own.get("push")) == ["main"]
    assert branch_list(own.get("pull_request")) == ["main"]
    assert crons(SCAN_DOC), "the scanner has no schedule, so shipped code is never re-scanned"
    assert "workflow_dispatch" in own, "the scanner cannot be run on purpose"


def test_the_pull_request_branch_list_is_the_push_branch_list() -> None:
    """The rule `tests/test_ci_gates.py` holds on the gate, applied to the scan.

    A branch scanned on its push but not on its pull request means the first scan that can fail is the one
    after the change is already in.
    """
    own = triggers(SCAN_DOC)
    assert branch_list(own.get("pull_request")) == branch_list(own.get("push"))


def code_lines(text: str) -> str:
    """The file with its comment lines removed, so an assertion is about what runs, not about prose."""
    return re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)


def test_the_trigger_that_runs_before_review_is_absent() -> None:
    """`pull_request_target` runs the base branch's workflow, with base access, before review.

    Checked against the parsed triggers and the non-comment lines: the file's own comment names the
    spelling to explain why it is not used, and a guard that reads prose would then fail on the reason.
    """
    assert "pull_request_target" not in triggers(SCAN_DOC)
    assert "pull_request_target" not in code_lines(SCAN.read_text(encoding="utf-8"))


def test_both_matrix_languages_have_files_to_analyze() -> None:
    """A language with no tracked source reports 0 alerts, which is indistinguishable from a clean tree."""
    languages = job(SCAN_DOC, "analyze")["strategy"]["matrix"]["language"]
    assert set(languages) == {"python", "javascript"}
    assert set(languages) <= INTERPRETED, "a compiled language needs a build, which this job declares none of"

    sources = {
        "python": sorted(p for p in REPO.rglob("*.py") if ".venv" not in p.parts and ".git" not in p.parts),
        "javascript": sorted(
            p for p in REPO.rglob("*.js") if ".venv" not in p.parts and ".git" not in p.parts and "node_modules" not in p.parts
        ),
    }
    for language in languages:
        assert sources[language], f"{language} is in the matrix with no tracked .{('py' if language == 'python' else 'js')} file"


# --------------------------------------------------------------------------- what it can reach

def test_the_workflow_level_grant_is_read_only() -> None:
    assert SCAN_DOC.get("permissions") == {"contents": "read"}


def test_the_job_takes_only_the_grant_that_files_an_alert() -> None:
    """`security-events: write` uploads SARIF. Everything else here would be a second capability."""
    granted = job(SCAN_DOC, "analyze").get("permissions") or {}
    assert granted.get("security-events") == "write"
    assert granted.get("contents") == "read"
    assert set(granted) == {"contents", "security-events", "actions"}, f"the job asks for {sorted(granted)}"


def test_no_step_reaches_a_secret() -> None:
    """Why this scanner can run where prguard (#911) cannot: it holds nothing.

    A job that fires on a stranger's pull request and holds a credential is the credential a fork's code
    reaches. `packages: write` is the other half — this is a scan, not a publish.
    """
    text = code_lines(SCAN.read_text(encoding="utf-8"))
    assert "secrets." not in text
    assert "packages:" not in text
    assert "GITHUB_TOKEN" not in text


def test_every_action_is_a_known_owner_pinned_to_a_commit() -> None:
    """`uses:` runs before any `run:` step, on whatever the triggering commit says."""
    for step in steps(SCAN_DOC, "analyze"):
        ref = str(step.get("uses") or "")
        if not ref:
            continue
        owner = ref.split("@")[0]
        assert any(owner.startswith(prefix) for prefix in ACTION_OWNERS), f"{ref!r} is an owner this job does not allow"
        assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", ref.split(" # ")[0]), f"{ref!r} is not pinned to a commit"


# --------------------------------------------------------------------------- the two easy lies

def test_a_fork_pull_request_does_not_attempt_the_upload() -> None:
    """A fork's pull request gets a read-only token: the upload is a 403 that reads as a broken scanner.

    `upload` is not a boolean. `analyze` takes `always` | `failure-only` | `never`, and its own
    `getUploadValue` reads the string `"false"` — what a GitHub expression returning boolean `false`
    arrives as — as `failure-only`, which still posts a debugging SARIF when the run fails. So the
    expression has to yield the literals, and this asserts the literals are there rather than merely that
    the condition mentions a pull request.
    """
    analyze = step_with(SCAN_DOC, "analyze", "github/codeql-action/analyze")
    upload = str(analyze.get("with", {}).get("upload") or "")
    assert upload, "the analyze step uploads unconditionally, so every fork pull request goes red"
    assert "pull_request" in upload and "head.repo.full_name" in upload, (
        f"the upload condition {upload!r} does not turn the upload off for a fork's pull request"
    )
    assert "'always'" in upload and "'never'" in upload, (
        f"the upload input {upload!r} yields a boolean: 'false' reaches getUploadValue as failure-only, "
        "so a fork's failed run still attempts the upload it was supposed to skip"
    )


def test_the_scan_declares_that_this_repository_builds_nothing() -> None:
    init = step_with(SCAN_DOC, "analyze", "github/codeql-action/init")
    assert init.get("with", {}).get("build-mode") == "none", (
        "the analyzer is left to guess a build mode; this repository has no build step, and a Python "
        "database that silently stops seeing generated code still reports 0 alerts"
    )


def test_the_results_are_written_where_the_job_can_reach_them() -> None:
    """`output` is the input; `sarif-output` is the action's output, and a wrong key is ignored.

    GitHub silently accepts an unknown `with:` key, so naming the output instead of the input leaves the
    SARIF in the action's default `../results` — outside the checkout. On a fork's run, where nothing is
    uploaded, that directory is the only copy of the analysis, and a run that analyzes into a place nobody
    can read reports 0 findings exactly like a run that found none.
    """
    given = step_with(SCAN_DOC, "analyze", "github/codeql-action/analyze").get("with") or {}
    assert "sarif-output" not in given, (
        "`sarif-output` is an output of analyze, not an input: as a key here GitHub ignores it and the "
        "results go to the default ../results, outside the workspace"
    )
    assert str(given.get("output") or ""), "the analyze step leaves the SARIF path at the action's default"
    assert "github.workspace" in str(given["output"]), (
        f"{given['output']!r} is not inside the checkout, so the fork-run copy is unreachable"
    )


def test_the_scan_does_not_share_the_gate_s_concurrency_group_or_its_clock() -> None:
    """A scan that cancels the test run, or the reverse, is the failure a shared group creates."""
    scan_group = str(SCAN_DOC.get("concurrency", {}).get("group") or "")
    gate_group = str(GATES_DOC.get("concurrency", {}).get("group") or "")
    assert scan_group and gate_group and scan_group != gate_group

    gate_crons = crons(GATES_DOC)
    assert gate_crons
    assert set(crons(SCAN_DOC)).isdisjoint(gate_crons), "the scan and the gate fire on the same minute"
