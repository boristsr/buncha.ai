"""The Settings page shows the build identity the admin API already answers (#908).

The gap: every deploy change request quotes `git_commit_short`, `image_version`, `built_at`, `dirty`
and `db_revision` from a token curl, because the panel — the tab the deploy checker already has open
— said nothing about which build is serving. `GET /admin/api/v1/build` has had all of it behind
`require_admin` since #464; this test holds the page to the same five values, in the same session,
and holds the anonymous surface to silence: the block lives outside the settings form on an
admin-gated page, **not** in `base.html`'s footer, which renders on `/login`.

The positive case runs against a stub stamp written by the test (`BUNCHA_AI_BUILD_INFO`), so it
passes on a checkout as well as in a stamped image — the same three-source rule `buildinfo.py`
rules, exercised through the one source a test can write.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from buncha_ai import buildinfo
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

STUB = {
    "git_commit": "908abc1def2345678901234567890123456789ab",
    "git_branch": "908-settings-build",
    "image_version": "dev-908abc1",
    "image_ref": "ghcr.io/boristsr/buncha-ai:dev-908abc1",
    "image_digest": None,
    "build_url": "https://github.com/boristsr/buncha.ai/actions/runs/1",
    "built_at": "2026-12-20T09:00:00Z",
    "dirty": False,
}


@pytest.fixture(autouse=True)
def _stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the build identity at a stamp this test writes, and forget any cached one."""
    def _write(stamp: dict) -> None:
        path = tmp_path / "build-info.json"
        path.write_text(json.dumps(stamp), encoding="utf-8")
        monkeypatch.setenv(buildinfo.BUILD_INFO_ENV, str(path))
        buildinfo.build_identity.cache_clear()

    _write(dict(STUB))
    yield _write
    buildinfo.build_identity.cache_clear()


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303


def test_the_page_shows_what_the_api_reports_in_the_same_session():
    """Accepts 1: the five values, matching `GET /admin/api/v1/build` in one session."""
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
        assert page.status_code == 200
        api = c.get("/admin/api/v1/build")
        assert api.status_code == 200
        build = api.json()

        assert 'id="build-identity"' in page.text, "the build block is not on the page"
        assert build["commit_display"] in page.text
        assert build["image_version"] in page.text
        assert build["built_at"] in page.text
        assert "no — the tree was clean at build time" in page.text
        if build["db_revision"]:
            assert build["db_revision"] in page.text
        # The block is read-only: no control inside it posts a setting back.
        block = page.text.split('id="build-identity"', 1)[1].split("</section>", 1)[0]
        assert "<input" not in block and "<select" not in block and "<button" not in block


def test_a_dirty_build_is_loud_not_a_bare_true(_stamp):
    """Accepts 4: `dirty true` renders as a warning, in the row and above the table."""
    with TestClient(app) as c:
        _stamp({**STUB, "dirty": True})
        _login(c)
        page = c.get("/settings").text
        block = page.split('id="build-identity"', 1)[1].split("</section>", 1)[0]
        assert 'class="flash flash-warn"' in block, "a dirty build renders without a warning"
        assert "yes — the checkout carried uncommitted changes" in block
        assert "uncommitted changes" in block


def test_an_unstamped_build_says_so_rather_than_inventing(_stamp):
    """The em dash and `unknown git` are the honest gap: a source run has no image tag."""
    with TestClient(app) as c:
        _stamp({**STUB, "image_version": None, "built_at": None, "dirty": None})
        _login(c)
        page = c.get("/settings").text
        block = page.split('id="build-identity"', 1)[1].split("</section>", 1)[0]
        assert "not checked" in block, "dirty=None renders the ruled 'not checked', not a bare dash"
        assert "—" in block, "a field the builder did not know renders as an em dash, not blank"


def test_an_anonymous_page_hands_no_build_string():
    """Accepts 2: `/login` renders no build information — the footer rule #464 and #908 share."""
    with TestClient(app) as c:
        page = c.get("/login")
        assert page.status_code == 200
        assert STUB["git_commit"][:7] not in page.text
        assert "build-identity" not in page.text
        assert "This router's build" not in page.text
        assert STUB["image_version"] not in page.text