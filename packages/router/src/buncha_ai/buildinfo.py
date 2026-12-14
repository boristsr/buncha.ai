"""Which build of this router is answering (#464).

The complaint this module answers was measured, not hypothetical: on 2026-12-04 the only way to tell
whether a fix was serving was to read the request ledger sideways — find a field only one build can
write, then date the build swap from the last row above its ceiling. Two hours for a question the
builder already knew the answer to. `/openapi.json` says `0.1.1` for every build since that release,
because the product version is not the revision, and `/healthz` says nothing at all.

So the build identity is captured at build time and served **to an administrator only**. The maintainer
ruled the audience on 2026-12-13: *I want the router version on admin only endpoint. I don't want it too
obvious to an attack what version is running.* That is the reason a version string sits behind
`require_admin` rather than next to `/healthz`, and it is why the anonymous surface stays silent — a
public build string names the exact known-vulnerable build an unauthenticated attacker is talking to.
`docs/admin-api.md` § *Build identity* is the operator-facing statement of the same rule.

Three sources, tried in order, and the answer always names the one it used (`source`):

* **`baked`** — a JSON file the image build wrote from its own checkout SHA, tag, and Actions run URL.
  Build-time truth: the builder wrote it, so it is sound enough to gate an admin-only check against.
  The path is `BUNCHA_AI_BUILD_INFO`, defaulting to `/app/build-info.json`, which is what both
  published images use. A file that does not parse is *not* treated as a build identity: a half-read
  stamp would be a fabricated one, so it is logged and the next source is tried.
* **`runtime-git`** — someone running the repository directly, with no build step. The commit is read
  out of the checkout's own `HEAD`, worktrees included, because that is the state the tree is in. What
  a checkout cannot say at runtime is whether it is dirty, so `dirty` is `None` here rather than
  `False`; guessing clean would be the invention this module exists to avoid.
* **`unknown`** — nothing baked, no checkout. The answer is the literal string **`unknown git`**, which
  is an honest "we do not know" in the one place a display reads, and `None` in every typed field so a
  machine caller cannot mistake it for a sha. Same rule #255 and #296 apply to `single_model_inferred`
  and `nested_router`: unknown is a state, never a guess.

`db_revision` is read per request rather than cached: it is one row, and the schema gate can bring a
database forward while the process is starting, so a cached value could be briefly untrue.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from .logging_config import get_logger

log = get_logger(__name__)

#: What the identity says when nothing knows it (#464's stated default).
UNKNOWN_GIT = "unknown git"

#: Where a build writes its stamp. An image sets nothing: `/app/build-info.json` is the baked default,
#: and this name is for a deployment that builds its own package (a wheel install, a Nix profile, a
#: test) and so has to say where the stamp it wrote lives. `docs/deployment.md` §
#: *Names that look like settings but are not* owns the name; it is not a `Settings` key.
BUILD_INFO_ENV = "BUNCHA_AI_BUILD_INFO"
DEFAULT_BUILD_INFO_PATH = "/app/build-info.json"

#: The keys a builder may write. Anything else in the file is ignored, so a future field the router
#: does not know about is a missing field rather than a 500.
_STAMP_KEYS = ("git_commit", "git_branch", "image_version", "image_ref", "image_digest",
               "build_url", "built_at", "dirty")


def _clean(value: Any) -> str | None:
    """A stamp field as text, or None for blank — a builder that passed `--build-arg GIT_BRANCH=` meant it.

    Only strings are accepted: a stamp naming a list or an object is a hand-edited file, and `str()`ing
    it would put `['a']` where an operator expects a branch name.
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _read_stamp(path: Path) -> dict[str, Any] | None:
    """The baked stamp at `path`, or None when there is none or it is not the shape this expects.

    Every failure here is a silent one by design — an unreadable stamp must not take the admin API
    down, and must not become an identity either. It is logged, because "why does the panel say
    unknown git" is a question with a log line as its answer.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("build_info_unreadable", path=str(path), error=str(exc))
        return None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        log.warning("build_info_malformed", path=str(path), error=str(exc))
        return None
    if not isinstance(data, dict):
        log.warning("build_info_malformed", path=str(path), error="not a JSON object")
        return None
    # `dirty` is a bool or nothing: a hand-edited `"dirty": "no"` would otherwise reach the response
    # model as a string and fail validation there, turning an operator's typo in a stamp file into a
    # 500 on the route that is supposed to explain the build. Blank and non-bool both mean "unchecked".
    dirty = data.get("dirty")
    stamp: dict[str, Any] = {key: _clean(data.get(key)) for key in _STAMP_KEYS if key != "dirty"}
    stamp["dirty"] = dirty if isinstance(dirty, bool) else None
    if not stamp["git_commit"]:
        # A file with no commit is not a build identity. Saying `baked` over it would be the
        # fabrication this module rules out, so the next source gets its turn.
        log.warning("build_info_without_commit", path=str(path))
        return None
    return stamp


def _git_dir(start: Path) -> Path | None:
    """The `git` directory governing `start`, walking up the tree, or None if it is not a checkout.

    A *linked worktree* stores a one-line `gitdir:` file where the `.git` directory would be, so this
    follows that pointer too — an agent working in a worktree is asking about the same repository.
    """
    for parent in (start, *start.parents):
        dot = parent / ".git"
        if dot.is_dir():
            return dot
        if dot.is_file():
            try:
                text = dot.read_text(encoding="utf-8").strip()
            except OSError:
                return None
            target = text.removeprefix("gitdir:").strip()
            if not target:
                return None
            path = Path(target)
            return path if path.is_absolute() else (parent / path).resolve()
    return None


def _common_dir(git_dir: Path) -> Path:
    """Where refs and packed-refs live for `git_dir`.

    A linked worktree has its own `HEAD` but shares the main checkout's refs, named by a `commondir`
    file relative to the worktree's git dir. Reading refs from the worktree dir alone would miss every
    branch that exists.
    """
    try:
        text = (git_dir / "commondir").read_text(encoding="utf-8").strip()
    except OSError:
        return git_dir
    if not text:
        return git_dir
    path = Path(text)
    return path if path.is_absolute() else (git_dir / path).resolve()


def _resolve_ref(common: Path, ref: str) -> str | None:
    """The sha `ref` points at: a loose ref file, then `packed-refs`."""
    loose = common / ref
    try:
        if loose.is_file():
            text = loose.read_text(encoding="utf-8").strip()
            if len(text) == 40:
                return text
    except OSError:
        pass
    try:
        packed = (common / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in packed.splitlines():
        if line.startswith(("#", "^")) or not line.strip():
            continue
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and len(parts[0]) == 40:
            return parts[0]
    return None


def _stamp_from_checkout() -> dict[str, Any] | None:
    """What the source tree this code is loaded from says about itself, or None."""
    git_dir = _git_dir(Path(__file__).resolve().parent)
    if git_dir is None:
        return None
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    common = _common_dir(git_dir)
    commit: str | None = None
    branch: str | None = None
    if head.startswith("ref:"):
        ref = head.split(" ", 1)[1].strip()
        commit = _resolve_ref(common, ref)
        branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref
    elif len(head) == 40:  # a detached checkout: HEAD *is* the commit
        commit = head
    if commit is None:
        return None
    return {"git_commit": commit, "git_branch": branch, "image_version": None, "image_ref": None,
            "image_digest": None, "build_url": None, "built_at": None, "dirty": None}


@lru_cache(maxsize=1)
def build_identity() -> dict[str, Any]:
    """Everything this process knows about its own build, minus `db_revision`.

    Cached because it cannot change while the process runs: a container is not recompiled under itself,
    and neither is a checkout a running server was started from. Callers that display it should use
    this through :func:`as_dict`, which adds the one field that can move.
    """
    path = Path(os.environ.get(BUILD_INFO_ENV, "").strip() or DEFAULT_BUILD_INFO_PATH)
    stamp = _read_stamp(path)
    source = "baked"
    if stamp is None:
        stamp = _stamp_from_checkout()
        source = "runtime-git"
    if stamp is None:
        stamp = dict.fromkeys(_STAMP_KEYS)
        source = "unknown"
    commit = stamp["git_commit"]
    short = commit[:7] if isinstance(commit, str) and len(commit) >= 7 else commit
    return {
        "product_version": _product_version(),
        "source": source,
        "git_commit": commit,
        "git_commit_short": short,
        "git_branch": stamp["git_branch"],
        "image_version": stamp["image_version"],
        "image_ref": stamp["image_ref"],
        "image_digest": stamp["image_digest"],
        "build_url": stamp["build_url"],
        "built_at": stamp["built_at"],
        "dirty": stamp["dirty"],
        # The one field that is a *display* string rather than a fact: `unknown git` where a sha is
        # not known, so a card or a Change Request line can render this without inventing anything.
        "commit_display": short or UNKNOWN_GIT,
    }


def _product_version() -> str:
    from . import __version__

    return __version__


async def db_revision(session: Any) -> str | None:
    """The Alembic revision the database is stamped at, or None when it carries none.

    Read per request rather than cached: the schema gate runs during startup, so a value cached at import
    could outlive the state it described. Several rows means a forked chain, which #257's gate refuses to
    boot on — reported joined rather than narrowed to one, because a caller should see the oddity.
    """
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    try:
        rows = (await session.exec(text("SELECT version_num FROM alembic_version"))).all()
    except SQLAlchemyError as exc:  # no such table, or a database this build cannot read yet
        log.debug("build_info_no_db_revision", error=str(exc))
        return None
    return ", ".join(str(row[0]) for row in rows) if rows else None


async def as_dict(session: Any) -> dict[str, Any]:
    """The full answer an administrator is owed: the baked identity plus where the schema is."""
    identity = dict(build_identity())
    identity["db_revision"] = await db_revision(session)
    return identity
