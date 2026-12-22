"""The published image, container and volume names (#582): the old product name is a record now.

Renaming a GHCR package creates a new package and stops writing to the old one — there is no rename
operation — so the cost of this rename lands on *other people's machines*: a host left pointing at
`llm-router` does not error, it quietly stops receiving builds. Two kinds of mistake follow from that,
and this file is one guard for each.

The first is a **drift**: the name appears in four places that have to agree — the workflow's matrix,
the two `Settings` defaults the panel writes into a generated command, the compose file a deployment is
pasted from, and the prose that tells a host what to pull. Nothing at runtime compares them, so a
half-finished rename ships a panel that tells you to run an image the workflow no longer builds.

The second is a **regression**: an old name creeping back into a pull command. `git grep` and the audit
in #582 catch that today, but an audit is a document, and the suite is what runs on every change. The
last two tests therefore pin the *remaining* occurrences of the retired spelling to explicit lists of
historical records with counts — one ledger for the hyphenated image name, one for each other brand spelling
the rename produced (#596) — so a new occurrence anywhere in the tree is a red test naming the line, and an
exception that legitimately goes away (the env shim #584 deletes, the legacy database file) goes red
until the list is edited down.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from buncha_ai.config import Settings

REPO = Path(__file__).resolve().parents[1]

# Directories that are not part of what this project publishes or documents. `secure_content/` is the
# repo's git-ignored working directory (AGENTS.md): it holds the live upgrade's notes, which name the old
# image on purpose while that upgrade is in progress. `data/` is a deployment's SQLite dir.
SKIP_DIRS = {
    ".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__", "node_modules",
    "dist", "build", "data", "secure_content",
}

# Where the retired spelling is allowed to remain, and what each one is. The counts are part of the guard:
# an occurrence added to one of these files is as much a regression as one added to a new file.
HISTORY: dict[str, int] = {
    # #586 ruling 5: a measurement record kept verbatim, with a dated header saying its spellings are
    # 2026-10-23's. Changing it would falsify the record it is.
    "throughput test.md": 2,
    # §5's paragraph about the rename itself (both old names, named as frozen-not-deleted), and #418's
    # record of the Docker Hub default that never existed.
    "docs/deployment.md": 5,
    # §5's warning that a pre-rename instance cannot move by editing the compose name alone.
    "docs/deploy-coolify.md": 1,
    # Someone's existing `model_provider = "llm-router"` in their own config keeps working: a statement
    # about *their* file, not a name this project writes.
    "docs/admin-api.md": 1,
    # The same fact on the code side (`admin/snippets.py`), and the salt rename record in
    # `auth/serializers.py`, and #418's old default in `config.py` — one line each, all past tense.
    "packages/router/src/buncha_ai/admin/snippets.py": 1,
    "packages/router/src/buncha_ai/auth/serializers.py": 1,
    "packages/router/src/buncha_ai/config.py": 1,
    # The measured `GET /v2/boristsr/llm-router/tags/list` from the run that published 0.1.1, and the
    # matrix comment that says which names stopped being written.
    ".github/workflows/images.yml": 2,
    # The volume warning that tells an existing instance its old name is not movable by editing this file.
    "deploy/compose.ghcr.yml": 1,
}


def tracked_texts(root: Path = REPO) -> list[tuple[Path, str]]:
    """`(path, text)` for every file the tree holds outside the skip list, read once.

    `os.walk` with the directories pruned rather than `rglob`: the guard reads the whole tree, and a
    glob that stats every file under `.git/` before discarding it is what put this test over the
    slow-test line.
    """
    here = Path(__file__).resolve()
    out: list[tuple[Path, str]] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in files:
            path = Path(current) / name
            if path == here:
                continue  # this file names the retired spelling in order to test for it
            # The file form of `.git`, which the directory prune above cannot reach. In a *linked*
            # worktree (`git worktree add`) `.git` is a one-line `gitdir:` pointer to the main checkout,
            # so it walks as an ordinary text file — and its content is a path inside this repository,
            # which carries the retired repository name. One hit, and the guard reports the retired
            # spelling is back in live text, in every worktree of this repo, when nothing happened.
            # A worktree is a view of the same tracked tree, so the pointer is pruned too (#612).
            if name == ".git":
                continue
            try:
                out.append((path, path.read_text(encoding="utf-8")))
            except (UnicodeDecodeError, OSError):
                continue  # binary: not a place a documented name lives
    return out


# ------------------------------------------------------------------ the names that must agree ---------

def workflow_matrix() -> list[tuple[str, str]]:
    """The `(package name, Dockerfile)` pairs the publish job builds, read off its matrix."""
    text = (REPO / ".github/workflows/images.yml").read_text(encoding="utf-8")
    return re.findall(r"^\s+- name: (\S+)\n\s+file: (\S+)$", text, re.M)


def test_the_publish_job_names_the_product_and_builds_the_right_dockerfiles():
    """A matrix entry whose name and Dockerfile are swapped publishes an agent under the router's name."""
    assert workflow_matrix() == [("buncha-ai", "Dockerfile.router"),
                                 ("buncha-ai-tunnel", "Dockerfile.tunnel")]


def test_the_provenance_label_carries_the_product_name():
    """`docker image inspect` is how a host with no shell reaches the build log, so the label key is a
    name someone types — it carries the rename with the package it describes."""
    text = (REPO / ".github/workflows/images.yml").read_text(encoding="utf-8")
    keys = set(re.findall(r"^\s+(io\.github\.boristsr\.[\w.-]+)=", text, re.M))
    assert keys == {"io.github.boristsr.buncha-ai.actions-run"}, keys


def test_the_generated_agent_command_names_a_published_package():
    """`tunnel_image` and `tunnel_container_name` are what the panel pastes onto somebody else's host.

    The container base is checked *against the image name* rather than against a literal: the pair is the
    thing a server owner reads, and a command that runs image `buncha-ai-tunnel` while naming the container
    something else is the drift this guard exists to catch.
    """
    settings = Settings()
    image_package = settings.tunnel_image.rsplit("/", 1)[-1].split(":")[0]
    assert settings.tunnel_container_name == image_package == "buncha-ai-tunnel"
    assert image_package in {name for name, _ in workflow_matrix()}, (
        f"the generated command points at {image_package}, which this workflow does not build"
    )


def test_the_compose_path_pulls_the_renamed_image_and_volume():
    """`deploy/compose.ghcr.yml` is the file the Coolify path is pasted from, verbatim."""
    text = (REPO / "deploy/compose.ghcr.yml").read_text(encoding="utf-8")
    assert re.search(r"^\s+image: ghcr\.io/OWNER/buncha-ai:\S+$", text, re.M), text
    assert re.search(r"^\s+- buncha-ai-data:/data$", text, re.M), text
    assert re.search(r"^  buncha-ai-data:\n    name: buncha-ai-data$", text, re.M), text


# ---------------------------------------------------------------------------- the retired spelling --

def test_the_retired_image_name_remains_only_where_it_is_a_record():
    """Every surviving `llm-router` in the tree is on the list below, with the count it has.

    This is the mechanical form of #582's audit. The spelling cannot be searched away by a word boundary
    either — `_llm-router-data` matches neither `-w llm-router` nor `-w llm_router` — which is how the
    Coolify volume name survived the sweep that found everything else.
    """
    found: dict[str, int] = {}
    for path, text in tracked_texts():
        hits = sum(1 for line in text.splitlines() if "llm-router" in line)
        if hits:
            found[str(path.relative_to(REPO))] = hits
    missing = {name: count for name, count in HISTORY.items() if found.get(name) != count}
    extra = {name: count for name, count in found.items() if name not in HISTORY}
    assert not missing, f"historical exception changed or vanished: {missing}"
    assert not extra, f"the retired image name is back in live text: {extra}"


# -------------------------------------- the tunnel rename: the retired spellings (#941) --

# #941 retired `buncha-ai-agent` as a **name** — image, distribution, module, console script,
# `packages/agent`, `Dockerfile.agent`, the two settings keys, and the agent's build-stamp variable — while
# keeping `agent` as the word for the process. That distinction is what this ledger enforces, because the
# two halves fail differently. A leftover *name* is the silent half: a document that still tells a host to
# pull `buncha-ai-agent` points at a package that has stopped receiving builds, which is #582's quiet
# failure again. Deleting every *role* word is the wrong fix: `docs/terminology.md` rules the reading
# (`agent` → 代理, with 客户端 ruled out precisely so a tunnel agent does not read as the caller), so the
# prose keeps the word and only the identifiers move.
#
# Each shape is pinned to the files allowed to contain it, with a count, exactly as the `llm-router` ledger
# above does. A new occurrence — in a document, a script, or a renamed-back identifier — is a red test
# naming the file and the shape.
TUNNEL_RENAME_SHAPES: dict[str, str] = {
    "retired image, package and script name": "buncha-ai-agent",
    "retired module name": "buncha_ai_agent",
    "retired package directory": "packages/agent",
    "retired Dockerfile": "Dockerfile.agent",
    "retired setting key": "agent_image",
    "retired setting key (container)": "agent_container_name",
    "retired environment variable": "BUNCHA_AI_AGENT_",
}

#: Where each retired spelling may still appear, and how often. Every entry is a record, not an instruction:
#: the workflow's matrix comment says which package stopped being written, `deployment.md` and
#: `tunnel-agent.md` name the old image while explaining that pulling it now gets a frozen build, and
#: `config.py`/`settings.md`/`deployment.md` name the old settings keys while saying nothing reads them.
TUNNEL_RENAME_HISTORY: dict[str, dict[str, int]] = {
    "retired image, package and script name": {
        ".github/workflows/images.yml": 1,
        "docs/deployment.md": 2,
        "docs/tunnel-agent.md": 1,
    },
    "retired module name": {},
    "retired package directory": {"docs/development.md": 1},
    "retired Dockerfile": {},
    "retired setting key": {
        "docs/deployment.md": 3,
        "docs/settings.md": 1,
        "packages/router/src/buncha_ai/config.py": 1,
    },
    "retired setting key (container)": {
        "docs/deployment.md": 2,
        "docs/settings.md": 1,
        "packages/router/src/buncha_ai/config.py": 1,
    },
    "retired environment variable": {
        "docs/deployment.md": 1,
        "docs/settings.md": 1,
    },
}


def test_the_retired_tunnel_names_survive_only_as_records() -> None:
    """Every spelling #941 retired is either gone or on the ledger above, per shape.

    Checked shape by shape on the same tree walk the `llm-router` guard uses, so a red run names the shape
    that came back rather than the whole rename.
    """
    texts = tracked_texts()
    for shape, needle in TUNNEL_RENAME_SHAPES.items():
        found: dict[str, int] = {}
        for path, text in texts:
            hits = sum(1 for line in text.splitlines() if needle in line)
            if hits:
                found[str(path.relative_to(REPO))] = hits
        allowed = TUNNEL_RENAME_HISTORY.get(shape, {})
        missing = {name: count for name, count in allowed.items() if found.get(name) != count}
        extra = {name: count for name, count in found.items() if name not in allowed}
        assert not missing, f"{shape}: recorded exception changed or vanished: {missing}"
        assert not extra, f"{shape}: a name #941 retired is back in live text: {extra}"


def test_the_tunnel_settings_are_renamed_without_a_shim() -> None:
    """#941's ruling was a hard cutover, so neither old key may be read anywhere.

    A fold would need a name in `RETIRED_SETTING_NAMES`; the maintainer ruled the opposite (one instance,
    unlaunched software), and `_read_rows()` is what makes that safe rather than destructive. Asserted
    against the code that decides it, because the doc claim and the behaviour diverge silently otherwise:
    the old keys read as unknown settings, and an unknown stored row is skipped at boot, not applied.
    """
    from buncha_ai.settings_runtime import RETIRED_SETTING_NAMES, RUNTIME_SETTINGS

    for retired in ("agent_image", "agent_container_name"):
        assert retired not in RUNTIME_SETTINGS, f"{retired} is still a writable setting"
        assert retired not in RETIRED_SETTING_NAMES, f"{retired} was folded after #941 ruled no shim"
    live = Settings()
    assert live.tunnel_image.endswith("buncha-ai-tunnel:latest"), live.tunnel_image

    # The filter itself: a stored row is applied only for a live key or a named retirement. This is the
    # sentence in `docs/deployment.md` §2 that promises an old row is inert rather than fatal, so it is
    # checked rather than asserted about.
    source = (REPO / "packages/router/src/buncha_ai/settings_runtime.py").read_text(encoding="utf-8")
    assert "if row.key in RUNTIME_SETTINGS or row.key in RETIRED_SETTING_NAMES:" in source, (
        "`_read_rows()` no longer filters unknown keys, so a stale `agent_image` row would reach "
        "`_coerce` and raise KeyError at boot — the safety the hard cutover depends on"
    )


# ------------------------------------- the retired product name, in its brand shapes --

# The list above covers the hyphenated *image* name. #596 found that the other spellings the old name
# produced were on no ledger at all — three internal identifiers (`/tmp/opencode/llm_router_tests`,
# the locale context var, one test's name) carried the product name and nothing looked for them, which is
# exactly how a cosmetic leftover survives a sweep that only greps for the brand's title-case form.
#
# `llm_router` on its own is deliberately **not** a shape here. It is the stored engine-type value (#139)
# naming an upstream engine that is itself a router — a fact about somebody else's software — and renaming
# it was ruled out with the #586 literals, which named `EngineType.llm_router`'s stored value as a kept
# historical artifact. Likewise the lowercase `llm router` in `packages/router/pyproject.toml`'s description
# and in the nested-router comments describes what this software does: #574's spelling map changes "only the
# noun that *names* the product" and tells the sweep not to rename descriptive prose, so a guard that matched
# this would be matching the wrong thing.
#
# What is matched is each identifier the old product name produced. A shape with no entry below must be
# absent from the tree: those are the ones #596 renamed, and the guard is what keeps them renamed. The
# `repo name` counts are the last live use of the old name (`config.REPO_URL` and the paths the docs tell
# someone to clone) — #583 open, so that ledger is the list of what has to change, and it drops to zero
# when the repository rename lands.
BRAND_SHAPES: dict[str, re.Pattern[str]] = {
    "title-case brand": re.compile(r"(?<![A-Za-z])LLM Router(?![A-Za-z])"),
    "repo name": re.compile(r"llm_router_next"),
    "retired database file": re.compile(r"llm_router\.db"),
    "retired Gotify extras key": re.compile(r"llm_router_event"),
    "retired test-data directory": re.compile(r"llm_router_tests"),
    "retired locale context var": re.compile(r"llm_router_ui_locale"),
}

BRAND_HISTORY: dict[str, dict[str, int]] = {
    "title-case brand": {
        # The rename notice in the README: it exists precisely to tell a reader that older text says the old
        # name and means this product.
        "README.md": 2,
        # An obsolete (`#~`) catalog entry — the record of a string that no longer renders, which the catalog
        # parser skips the way `msgfmt` skips it.
        "packages/router/src/buncha_ai/locale/zh-Hans/messages.po": 1,
    },
    "repo name": {
        # `config.REPO_URL`, and the clone/issue URLs the docs and the bundled skill print. #583.
        "packages/router/src/buncha_ai/config.py": 1,
        "docs/mcp.md": 2,
        "docs/routing-spec.md": 2,
        "docs/routing-principles.md": 1,
        "docs/development.md": 1,
        ".opencode/skills/buncha-ai-configure/SKILL.md": 1,
        # #586 ruling 5 again: the measurement record, verbatim.
        "throughput test.md": 1,
        # #908's build block shows the Actions run that produced the image, and this is its fixture's
        # URL: a path on this repository's forge page, which is still spelled the pre-rename way until
        # #583 lands. The real stamp the release job writes carries the same path, so a fixture that
        # invented a different one would stop resembling what the page renders. Joins the ledger for the
        # same reason as the two above, and leaves with them when #583 renames the repository.
        "tests/test_settings_build_block.py": 1,
    },
    "retired database file": {
        # §5 and §8 of the deployment guide, and `config.py`'s DB_NAME comment, all name the old file to say
        # what an operator must `mv` by hand now that #584 deleted the automatic move.
        "docs/deployment.md": 4,
        "packages/router/src/buncha_ai/config.py": 1,
        # The flipped guard itself: it writes the old filename in order to prove it is left untouched.
        "tests/test_database_file_move.py": 3,
        "throughput test.md": 2,
    },
    "retired Gotify extras key": {
        # Each one tells a Gotify user that a filter matching the older `extras` key has to be retyped.
        "docs/deployment.md": 1,
        "docs/settings.md": 1,
        "packages/router/src/buncha_ai/settings_catalog.py": 1,
    },
    "retired test-data directory": {},   # #596: `conftest.BASE_TEST_DIR` is `/tmp/opencode/buncha_ai_tests`
    "retired locale context var": {},    # #596: `i18n.current_locale` is named `buncha_ai_ui_locale`
}


def test_the_retired_product_name_survives_only_where_it_is_recorded():
    """Every brand spelling of the old product name is pinned to a file and a count, per shape.

    The shape-per-shape form matters: a single regex over the whole tree would either match the engine-type
    value (correct, thousands of lines) or be narrowed until it matched nothing. Each shape here is one
    identifier the rename produced, so a red test names the identifier that came back.
    """
    texts = tracked_texts()
    for shape, pattern in BRAND_SHAPES.items():
        found: dict[str, int] = {}
        for path, text in texts:
            hits = sum(1 for line in text.splitlines() if pattern.search(line))
            if hits:
                found[str(path.relative_to(REPO))] = hits
        allowed = BRAND_HISTORY.get(shape, {})
        missing = {name: count for name, count in allowed.items() if found.get(name) != count}
        extra = {name: count for name, count in found.items() if name not in allowed}
        assert not missing, f"{shape}: recorded exception changed or vanished: {missing}"
        assert not extra, f"{shape}: the retired product name is back in live text: {extra}"


def test_a_worktrees_gitdir_pointer_is_not_read_as_live_text(tmp_path: Path) -> None:
    """#612: the guard went red in every linked worktree of this repository, over a `.git` *file*.

    `SKIP_DIRS` prunes directories named `.git`. In a linked worktree `.git` is not a directory — it is a
    one-line `gitdir:` pointer to the main checkout, whose content is a path inside this repository and so
    carries `llm_router_next`, one of `BRAND_SHAPES`. The tree walk read it as tracked text and reported
    `the retired product name is back in live text: {'.git': 1}`: a red test naming the guard's own subject,
    in a checkout where nothing of the sort happened.

    Asserted in both directions, because "skip it" is only correct if the skip is scoped to that file: the
    same spelling planted in an ordinary file must still be read, or the fix would be a hole in the guard.
    """
    # What git actually writes, and why it is the problem: the pointer names the *main* checkout's
    # registration directory, and that path contains this repository's directory name — the retired
    # spelling. Spelled out here rather than read off `REPO`, because in a linked worktree `REPO` is the
    # worktree's own name and carries nothing, which is exactly why the fixture has to plant the hit.
    main_checkout = tmp_path / "llm_router_next"
    pointer = tmp_path / ".git"
    pointer.write_text(f"gitdir: {main_checkout}/.git/worktrees/deploycheck\n", encoding="utf-8")
    # A nested one too — a submodule or a second-level worktree produces the same file form.
    nested = tmp_path / "sub" / ".git"
    nested.parent.mkdir()
    nested.write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")
    decoy = tmp_path / "notes.md"
    decoy.write_text("the retired spelling, in a file the guard is meant to read: llm_router_next\n", encoding="utf-8")

    shape = BRAND_SHAPES["repo name"]
    assert shape.search(pointer.read_text(encoding="utf-8")), "the fixture no longer reproduces the hit"

    read = dict(tracked_texts(tmp_path))
    assert pointer not in read, "the gitdir pointer was read as live text — #612 is still red in worktrees"
    assert nested not in read, "the nested gitdir pointer was read as live text"
    assert decoy in read, "the skip is not scoped to the gitdir case, so the guard has a hole in it"
    assert shape.search(read[decoy]), "the guard stopped seeing the spelling it exists to catch"


# ------------------------------------- the references themselves are well-formed ---------

REGISTRY_REF_RE = re.compile(r"ghcr\.io/\S+")


def test_no_documented_image_reference_repeats_the_registry_host() -> None:
    """A rename substitution that pasted a whole image name where only the package name belonged (#598).

    "Change two things" in the Coolify guide and the pull sentence in the deployment guide both read
    `ghcr.io/OWNER/ghcr.io/OWNER/buncha-ai:v0.2.0` after #582 renamed the package: the sweep replaced the
    package name with the full reference, so the host and the owner appear twice. The guides disagree with
    the file the Coolify walkthrough tells you to paste, which is correct — the failure is invisible until
    somebody deploys it, and what they then see is `manifest unknown` on a package they can log in to, which
    #594 shows reads as a permissions problem.

    Malformed rather than retired: this is not the historical-name ledger above, so it has no allowlist. A
    doubled host, an empty segment, or a leading slash is a broken reference wherever it appears.
    """
    bad = []
    for path, text in tracked_texts():
        for n, line in enumerate(text.splitlines(), 1):
            for ref in REGISTRY_REF_RE.findall(line):
                body = ref[len("ghcr.io/"):]
                if "ghcr.io/" in body or body.startswith("/") or not body.split("/")[0]:
                    bad.append(f"{path.relative_to(REPO)}:{n} {ref}")
    assert bad == [], f"image references with a doubled or empty registry path: {bad}"
