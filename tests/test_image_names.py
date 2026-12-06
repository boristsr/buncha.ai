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
last test therefore pins the *remaining* occurrences of the retired spelling to an explicit list of
historical records with counts, so a new one anywhere in the tree is a red test naming the line, and an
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


def tracked_texts() -> list[tuple[Path, str]]:
    """`(path, text)` for every file the tree holds outside the skip list, read once.

    `os.walk` with the directories pruned rather than `rglob`: the guard reads the whole tree, and a
    glob that stats every file under `.git/` before discarding it is what put this test over the
    slow-test line.
    """
    here = Path(__file__).resolve()
    out: list[tuple[Path, str]] = []
    for root, dirs, files in os.walk(REPO):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in files:
            path = Path(root) / name
            if path == here:
                continue  # this file names the retired spelling in order to test for it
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
                                 ("buncha-ai-agent", "Dockerfile.agent")]


def test_the_provenance_label_carries_the_product_name():
    """`docker image inspect` is how a host with no shell reaches the build log, so the label key is a
    name someone types — it carries the rename with the package it describes."""
    text = (REPO / ".github/workflows/images.yml").read_text(encoding="utf-8")
    keys = set(re.findall(r"^\s+(io\.github\.boristsr\.[\w.-]+)=", text, re.M))
    assert keys == {"io.github.boristsr.buncha-ai.actions-run"}, keys


def test_the_generated_agent_command_names_a_published_package():
    """`agent_image` and `agent_container_name` are what the panel pastes onto somebody else's host.

    The container base is checked *against the image name* rather than against a literal: the pair is the
    thing a server owner reads, and a command that runs image `buncha-ai-agent` while naming the container
    something else is the drift this guard exists to catch.
    """
    settings = Settings()
    image_package = settings.agent_image.rsplit("/", 1)[-1].split(":")[0]
    assert settings.agent_container_name == image_package == "buncha-ai-agent"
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
