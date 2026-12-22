"""#464: which build is answering — a specific answer for an administrator, silence for everyone else.

The measurement that produced the ticket: answering "is the fix I deployed serving yet?" took two hours of
reading the request ledger sideways, because nothing the router serves over HTTP named its own revision —
`/openapi.json` said `0.1.1` (a release number, not a commit) and `/healthz` said `{"status":"ok"}`. The
identity existed all along, in an OCI label readable by `docker image inspect` **on the host**, which the
Coolify deployment has no shell for.

The maintainer's ruling on 2026-12-13 decided the audience as well as the surface: an **admin-only**
endpoint, because "I don't want it too obvious to an attack what version is running". Both halves are under
test here, and the second one matters as much as the first — a future change that puts a version string on
the anonymous probe to solve an identification problem has to delete an assertion that says why not:

* the builder's stamp is the identity, and `source` names which of the three sources answered (`baked`,
  `runtime-git`, `unknown`) so a reader can weigh it;
* nothing known is invented: a build nobody stamped answers `unknown git` with `None` in every typed field,
  a stamp that does not parse is discarded rather than half-read, and a checkout cannot claim its tree is
  clean, so `dirty` stays `None` there;
* `GET /admin/api/v1/build` requires an administrator — an anonymous caller and an ordinary account are
  both refused and both learn nothing — while `/healthz`, `/readyz` and `/openapi.json` carry no commit and
  no image tag;
* the two ends of a bake nothing here can execute are still tied together: the build args the publish job
  passes are the `ARG` names the Dockerfiles declare (an arg the workflow forgets and an arg the Dockerfile
  forgets are both silent), the Dockerfile writes the path the module reads, and the stamp path is the name
  `docs/deployment.md` owns.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from buncha_ai import __version__, buildinfo
from buncha_ai.auth.tokens import generate_admin_token, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, User
from buncha_ai.schema_gate import head_revision
from buncha_ai.schemas.admin import BuildInfo
from buncha_ai.security import hash_password

ADMIN_USER = "admin"  # conftest's deterministic bootstrap admin

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "images.yml"
ROUTER_DOCKERFILE = REPO / "Dockerfile.router"
AGENT_DOCKERFILE = REPO / "Dockerfile.tunnel"
DEPLOYMENT = REPO / "docs" / "deployment.md"
ADMIN_GUIDE = REPO / "docs" / "admin-api.md"

A_COMMIT = "0c9c4ea1f2b3c4d5e6f708192a3b4c5d6e7f8091"
TYPED_FIELDS = ("git_commit", "git_commit_short", "git_branch", "image_version", "image_ref",
                "image_digest", "build_url", "built_at", "dirty")


@pytest.fixture(autouse=True)
def _uncached_identity(monkeypatch, tmp_path):
    """Each test reads the identity cold, and leaves nothing cached for the next one.

    `build_identity()` is `lru_cache`d on purpose — a container is not recompiled underneath a running
    process — so a test that repoints the stamp would otherwise read its predecessor's answer and pass for
    the wrong reason. The env var is also pinned to a path inside `tmp_path` that holds nothing, so a
    `/app/build-info.json` baked in *this* container cannot make a test's expected source wrong.
    """
    monkeypatch.setenv(buildinfo.BUILD_INFO_ENV, str(tmp_path / "absent-build-info.json"))
    buildinfo.build_identity.cache_clear()
    yield
    buildinfo.build_identity.cache_clear()


@pytest.fixture
def no_checkout(monkeypatch):
    """Pretend the code came from a wheel: no checkout above it, so nothing can be inferred from one."""
    monkeypatch.setattr(buildinfo, "_git_dir", lambda start: None)


def _stamp(tmp_path: Path, payload: dict[str, Any]) -> Path:
    """Write a stamp where the fixture says to look, and force the next read to see it."""
    path = Path(os.environ[buildinfo.BUILD_INFO_ENV])
    path.write_text(json.dumps(payload), encoding="utf-8")
    buildinfo.build_identity.cache_clear()
    return path


# --------------------------------------------------------------------------- the three sources
def test_a_stamp_the_builder_wrote_is_the_identity(tmp_path):
    """`source: baked`, and every field the builder knew carried through untouched."""
    _stamp(tmp_path, {
        "git_commit": A_COMMIT, "git_branch": "devnext", "image_version": "dev-0c9c4ea",
        "image_ref": "ghcr.io/owner/buncha-ai:dev-0c9c4ea", "build_url": "https://run/1",
        "built_at": "2026-12-13T21:04:11Z", "dirty": False, "something_future": "ignored",
    })

    identity = buildinfo.build_identity()
    assert identity["source"] == "baked"
    assert identity["git_commit"] == A_COMMIT
    assert identity["git_commit_short"] == A_COMMIT[:7]
    assert identity["commit_display"] == A_COMMIT[:7]
    assert identity["image_version"] == "dev-0c9c4ea"
    assert identity["build_url"] == "https://run/1"
    assert identity["built_at"] == "2026-12-13T21:04:11Z"
    assert identity["dirty"] is False  # the builder checked: a fact, not a default
    assert "something_future" not in identity  # an unknown key is a missing field, not a 500


def test_a_stamp_is_read_once_because_a_process_is_not_recompiled_under_itself(tmp_path):
    """The cache is the documented behaviour, and it is what keeps the route cheap enough to poll."""
    path = _stamp(tmp_path, {"git_commit": A_COMMIT})
    first = buildinfo.build_identity()
    path.write_text(json.dumps({"git_commit": "1" * 40}), encoding="utf-8")
    assert buildinfo.build_identity() is first, (
        "the identity was re-read: a stamp is meant to be read once per process"
    )


def test_nothing_known_is_the_literal_unknown_git(tmp_path, no_checkout):
    """The default the ruling names: an honest gap, and no typed field that could be mistaken for one."""
    identity = buildinfo.build_identity()
    assert identity["source"] == "unknown"
    assert identity["commit_display"] == buildinfo.UNKNOWN_GIT == "unknown git"
    for field in TYPED_FIELDS:
        assert identity[field] is None, f"{field} invented a value for a build nobody stamped"


def test_a_stamp_that_does_not_parse_is_discarded_not_half_read(tmp_path, no_checkout):
    """A truncated or hand-broken stamp is not an identity.

    This is the difference between a wrong answer and no answer. A shell that substituted nothing leaves
    `NaN` or a truncated object in the file, and either would otherwise become a stamp whose commit is not
    a commit.
    """
    path = Path(os.environ[buildinfo.BUILD_INFO_ENV])
    path.write_text('{"git_commit": "' + A_COMMIT + '", "built_at": ', encoding="utf-8")
    buildinfo.build_identity.cache_clear()
    assert buildinfo.build_identity()["source"] == "unknown"

    path.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
    buildinfo.build_identity.cache_clear()
    assert buildinfo.build_identity()["source"] == "unknown"

    # An object with no commit is the same case: a file that exists and still does not know anything.
    path.write_text(json.dumps({"built_at": "2026-12-13T21:04:11Z", "dirty": False}), encoding="utf-8")
    buildinfo.build_identity.cache_clear()
    assert buildinfo.build_identity()["source"] == "unknown"


def test_blank_build_args_read_as_unknown_rather_than_as_empty_values(tmp_path):
    """`--build-arg GIT_BRANCH=` meant "unknown", and the answer says unknown rather than "".

    Empty strings are what a shell passes for a variable nobody set, so they are normalised away: a caller
    reading `git_branch: ""` could not tell a detached checkout from a workflow that forgot the argument.
    A hand-written `"dirty": "no"` is the same class of thing, and a string there would fail the response
    model's validation — an operator's typo in a stamp file must not become a 500 on the route whose job
    is to explain the build.
    """
    _stamp(tmp_path, {"git_commit": A_COMMIT, "git_branch": "  ", "image_version": "",
                      "build_url": None})
    identity = buildinfo.build_identity()
    assert identity["source"] == "baked"
    assert identity["git_branch"] is None and identity["image_version"] is None
    assert identity["build_url"] is None

    for not_a_flag in ("no", "true-ish", 1, ["false"]):
        _stamp(tmp_path, {"git_commit": A_COMMIT, "dirty": not_a_flag})
        assert buildinfo.build_identity()["dirty"] is None, not_a_flag
    # And the answer still satisfies the response model, which is what "no 500" means here.
    BuildInfo(**buildinfo.build_identity(), db_revision=None)


# --------------------------------------------------------------------------- reading a checkout
def _fake_git(tmp_path: Path, monkeypatch, *, head: str, refs: dict[str, str] | None = None,
              packed: list[str] | None = None) -> Path:
    """A directory that reads as a git `HEAD`, built by hand.

    Hand-built rather than driven through real git, because what is under test is precisely which read
    answered: a loose ref, a `packed-refs` line, or a detached `HEAD` that is already a sha.
    """
    git_dir = tmp_path / "git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "HEAD").write_text(head, encoding="utf-8")
    for ref, sha in (refs or {}).items():
        loose = git_dir / ref
        loose.parent.mkdir(parents=True, exist_ok=True)
        loose.write_text(sha + "\n", encoding="utf-8")
    if packed is not None:
        (git_dir / "packed-refs").write_text("\n".join(packed) + "\n", encoding="utf-8")
    monkeypatch.setattr(buildinfo, "_git_dir", lambda start: git_dir)
    return git_dir


def test_a_checkout_reports_the_branch_it_is_on(tmp_path, no_checkout, monkeypatch):
    _fake_git(tmp_path, monkeypatch, head="ref: refs/heads/devnext\n",
              refs={"refs/heads/devnext": A_COMMIT})
    stamp = buildinfo._stamp_from_checkout()
    assert stamp is not None
    assert stamp["git_commit"] == A_COMMIT
    assert stamp["git_branch"] == "devnext"
    # A checkout cannot tell at runtime whether it carries uncommitted edits. `False` there would be an
    # invention, and not inventing is what this module is for.
    assert stamp["dirty"] is None


def test_a_detached_checkout_reports_a_commit_with_no_branch(tmp_path, no_checkout, monkeypatch):
    _fake_git(tmp_path, monkeypatch, head=A_COMMIT + "\n")
    stamp = buildinfo._stamp_from_checkout()
    assert stamp is not None
    assert stamp["git_commit"] == A_COMMIT and stamp["git_branch"] is None


def test_a_ref_only_in_packed_refs_still_resolves(tmp_path, no_checkout, monkeypatch):
    _fake_git(tmp_path, monkeypatch, head="ref: refs/heads/main\n",
              packed=[f"{A_COMMIT} refs/heads/main"])
    stamp = buildinfo._stamp_from_checkout()
    assert stamp is not None and stamp["git_commit"] == A_COMMIT


def test_a_linked_worktree_reads_its_own_head_through_the_common_dir(tmp_path):
    """A `git worktree` stores a one-line pointer where `.git` would be.

    Agent work happens in worktrees, so an agent asking which build it is running asks through this path:
    the worktree has its own `HEAD`, while refs live in the main checkout that its `commondir` names. Not
    following the pointer finds no git directory at all; reading refs inside the worktree misses every
    branch that exists.
    """
    main = tmp_path / "main"
    (main / "refs" / "heads").mkdir(parents=True)
    (main / "refs" / "heads" / "feature").write_text(A_COMMIT + "\n", encoding="utf-8")
    wt_git = tmp_path / "wt-git"
    wt_git.mkdir()
    (wt_git / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    (wt_git / "commondir").write_text("../main\n", encoding="utf-8")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")

    assert buildinfo._git_dir(checkout) == wt_git, "the `gitdir:` pointer was not followed"
    git_dir = buildinfo._git_dir(checkout)
    assert git_dir is not None
    assert buildinfo._common_dir(git_dir) == main, "refs were read from the worktree, not the common dir"
    assert buildinfo._resolve_ref(main, "refs/heads/feature") == A_COMMIT


def test_a_directory_that_is_not_a_checkout_is_not_an_identity(tmp_path):
    empty = tmp_path / "installed-elsewhere"
    empty.mkdir()
    assert buildinfo._git_dir(empty) is None


# --------------------------------------------------------------------------- the route and its audience
async def _seed_users() -> tuple[str, str]:
    """A normal account's token and an administrator's, both bearer credentials."""

    async def _one(is_admin: bool) -> str:
        async with get_session_factory()() as session:
            user = User(username=f"b464-{uuid.uuid4().hex[:8]}",
                        password_hash=hash_password("b464pass123"),
                        is_admin=is_admin, is_active=True)
            session.add(user)
            await session.commit()
            await session.refresh(user)
            raw = generate_admin_token()
            session.add(AdminApiToken(user_id=user.id, name="b464", token_hash=hash_token(raw)))
            await session.commit()
        return raw

    return await _one(is_admin=False), await _one(is_admin=True)


def test_the_three_audiences_and_what_each_is_told(tmp_path):
    """Anonymous 401, ordinary account 403, administrator 200 with the identity in it.

    The two refusals are the ruling, so each is asserted to carry no build string rather than merely to
    have the right status. The 200 is checked against the response model field by field, because a field
    that quietly leaves the model is a field the guide documents and the route no longer sends.
    """
    _stamp(tmp_path, {"git_commit": A_COMMIT, "git_branch": "devnext", "image_version": "dev-0c9c4ea",
                      "built_at": "2026-12-13T21:04:11Z", "dirty": False})
    normal_token, admin_token = asyncio.run(_seed_users())

    with TestClient(app) as client:
        anonymous = client.get("/admin/api/v1/build")
        assert anonymous.status_code == 401
        assert A_COMMIT not in anonymous.text

        stranger = client.get("/admin/api/v1/build", headers={"Authorization": f"Bearer {normal_token}"})
        assert stranger.status_code == 403
        assert A_COMMIT not in stranger.text, "a refusal handed the build identity to a non-admin"

        answer = client.get("/admin/api/v1/build", headers={"Authorization": f"Bearer {admin_token}"})
        assert answer.status_code == 200, answer.text
        body = answer.json()
        assert set(body) == set(BuildInfo.model_fields), "the route and its model disagree on the fields"
        assert body["source"] == "baked"
        assert body["git_commit"] == A_COMMIT
        assert body["git_commit_short"] == A_COMMIT[:7]
        assert body["commit_display"] == A_COMMIT[:7]
        assert body["product_version"] == __version__
        assert body["image_version"] == "dev-0c9c4ea"
        # The test database is created from the models rather than migrated, so it usually carries no
        # revision row: `None` is the honest answer, and the field is present either way.
        assert body["db_revision"] is None or re.fullmatch(r"[0-9a-f]{4,32}", body["db_revision"]), \
            body["db_revision"]


def test_the_route_answers_for_a_signed_in_administrator_too(tmp_path):
    """The browser is an administrator as well: same credential as every other admin route."""
    _stamp(tmp_path, {"git_commit": A_COMMIT, "image_version": "dev-0c9c4ea"})
    with TestClient(app) as client:
        client.get("/login")
        csrf = client.cookies.get("lr_csrf")
        login = client.post("/login", data={"username": ADMIN_USER, "password": "admin-pass-123",
                                            "csrf_token": csrf}, follow_redirects=False)
        assert login.status_code == 303
        answer = client.get("/admin/api/v1/build")
        assert answer.status_code == 200, answer.text
        assert answer.json()["git_commit"] == A_COMMIT


def test_the_route_names_the_revision_the_database_is_stamped_at(tmp_path):
    """`db_revision` is the schema half of the answer, and it is the one field read per request.

    Worth its own case because the two halves can disagree: an image is one build and the database it was
    pointed at is another revision, and that difference is what an operator is chasing when a deploy
    "succeeded" and a page still 500s. Created here by hand — the suite's database is built from the
    models rather than migrated, so it carries no revision row until a test puts one there.

    The stamp is read from the chain rather than written out as a literal: #257's boot gate refuses a
    database stamped behind this build, so a pinned revision id would make every new migration break this
    test for a reason that has nothing to do with the build route. What is under test is that the field
    names the row the database holds, whatever that row says.
    """
    _stamp(tmp_path, {"git_commit": A_COMMIT})
    stamped = head_revision()
    assert stamped is not None, "the revision chain has no head to stamp"
    _create_revision_row(stamped)
    _normal_token, admin_token = asyncio.run(_seed_users())
    with TestClient(app) as client:
        body = client.get("/admin/api/v1/build",
                          headers={"Authorization": f"Bearer {admin_token}"}).json()
    assert body["db_revision"] == stamped
    assert body["git_commit"] == A_COMMIT, "the build half and the schema half must both be answerable"


def _create_revision_row(revision: str) -> None:
    """Stamp the test database with `revision`, the same one-row state `alembic stamp head` writes."""
    from sqlalchemy import text

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: sync_conn.execute(text(
                "CREATE TABLE IF NOT EXISTS alembic_version ("
                "version_num VARCHAR(32) NOT NULL, CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
            )))
            await conn.execute(text("DELETE FROM alembic_version"))
            await conn.execute(text("INSERT INTO alembic_version (version_num) VALUES (:r)"), {"r": revision})

    asyncio.run(_go())


# --------------------------------------------------------------------------- the anonymous surface
def test_the_anonymous_surface_still_says_nothing_about_the_build():
    """The amendment the ruling is made of: `/healthz` reports a status word and nothing else.

    Three surfaces because three different callers reach them: the platform's liveness probe, its
    readiness probe, and anyone who reads `/openapi.json`. A 40-hex commit or a `dev-<sha>` tag appearing
    in any of them is this assertion failing on purpose.
    """
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}, "the liveness probe grew a field"

        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert set(ready.json()) == {"status"}

        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        document = schema.text
        assert re.search(r"\b[0-9a-f]{40}\b", document) is None, "a commit sha reached the public schema"
        assert re.search(r"\bdev-[0-9a-f]{7}\b", document) is None, "an image tag reached the public schema"
        assert schema.json()["info"]["version"] == __version__, (
            "`info.version` is the product version: #464 ruled it stays coarse rather than becoming a "
            "revision read, and the revision lives on the admin-only route"
        )
        build_path = schema.json()["paths"]["/admin/api/v1/build"]["get"]
        assert build_path.get("security"), "the build route advertises no credential"
        assert "example" not in json.dumps(build_path), "a schema example would publish a build identity"


# --------------------------------------------------------------------------- the bake, tied at both ends
def workflow_build_args() -> set[str]:
    """The `--build-arg` names the publish job passes, read out of the workflow's build step."""
    text = WORKFLOW.read_text(encoding="utf-8")
    block = text.split("build-args: |", 1)[1].splitlines()
    names = {match.group(1) for line in block if (match := re.match(r"^ {12}([A-Z][A-Z0-9_]*)=", line))}
    assert names, "the publish job passes no build args at all"
    return names


def dockerfile_args(*paths: Path) -> set[str]:
    return {name for path in paths for name in
            re.findall(r"^ARG\s+([A-Z][A-Z0-9_]*)\s*=?", path.read_text(encoding="utf-8"), re.M)}


def test_every_build_arg_the_workflow_passes_is_an_arg_something_declares():
    """A `--build-arg` no Dockerfile declares is dropped in silence, and the image says `unknown git`.

    The failure this exists for is the one this repository keeps meeting: an argument that never arrives,
    invisible in the Actions log and visible weeks later as an identification problem. Both directions are
    checked — an `ARG` the workflow never fills bakes an empty stamp, which the Dockerfile deliberately
    treats as "bake nothing", so an unused `ARG` is the same class of drift.
    """
    passed = workflow_build_args()
    declared = dockerfile_args(ROUTER_DOCKERFILE, AGENT_DOCKERFILE)
    assert "GIT_COMMIT" in passed, "the publish job stopped passing its own checkout SHA"
    assert not passed - declared, f"build args no Dockerfile declares: {sorted(passed - declared)}"
    assert not declared - passed, f"ARGs the publish job never fills: {sorted(declared - passed)}"


def test_the_router_image_bakes_the_stamp_the_router_reads():
    """The Dockerfile writes the file at the path the module reads by default.

    Two constants in two languages with nothing else checking they agree, so the check lives here.
    """
    dockerfile = ROUTER_DOCKERFILE.read_text(encoding="utf-8")
    assert buildinfo.DEFAULT_BUILD_INFO_PATH in dockerfile, (
        f"Dockerfile.router no longer writes {buildinfo.DEFAULT_BUILD_INFO_PATH}"
    )
    assert "if not commit" in dockerfile, (
        "the bake step no longer treats a missing commit as 'bake nothing'"
    )


def test_the_stamp_path_is_documented_as_a_name_that_is_not_a_setting():
    """`BUNCHA_AI_BUILD_INFO` is an environment name an operator may set, so the guide has to own it."""
    deployment = DEPLOYMENT.read_text(encoding="utf-8")
    section = deployment.split("### Names that look like settings but are not", 1)[1].split("\n### ", 1)[0]
    assert f"`{buildinfo.BUILD_INFO_ENV}`" in section, (
        "the stamp path is read from the environment but the environment guide does not name it"
    )
    assert buildinfo.DEFAULT_BUILD_INFO_PATH in deployment, (
        "the baked default path is not in the guide, so nobody can point their own build at it"
    )


def test_the_guide_documents_the_fields_and_the_default_answer():
    """The route's own contract, in the guide an operator or an agent reads before calling it.

    `unknown git` is in the assertion because the literal string *is* the interface: a panel renders it,
    and the ruling names it as required wording rather than a placeholder to improve later.
    """
    guide = ADMIN_GUIDE.read_text(encoding="utf-8")
    section = guide.split("### Build identity (`/build`)", 1)[1].split("\n### ", 1)[0]
    for field in BuildInfo.model_fields:
        assert f"`{field}`" in section or f'"{field}"' in section, f"{field} is not documented"
    assert "unknown git" in section
    assert "/healthz" in section, "the guide does not say what stays silent, which is half the ruling"
