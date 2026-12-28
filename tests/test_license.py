"""#1148: the project is AGPL-3.0-only, and the four copies of the text cannot drift.

Before this ticket the repository had no `LICENSE` file and no `license` field in any
`pyproject.toml`, so nothing stated permission to copy, distribute or modify it — legally all rights
reserved. The licence is now stated in the metadata as well as in a file, because a wheel that only
says "AGPL" in a README is a wheel that does not carry its terms: conveying object code has to
convey the licence with it (§4, §6).

The text is therefore in four places, which is exactly the shape that goes stale: the workspace root
and each of the three packages, the last because uv refuses to unpack an sdist whose `LICENSE`
symlink points outside the package. So the check here is byte-identity rather than "a file exists",
and the expression is pinned against the README as well — a licence change that updates the metadata
but not the prose is the drift a reader would actually act on.

The notice is stated on the pages too, in `base.html`'s footer and in the landing page's own footer,
because the metadata is invisible to someone reading a running router: AGPL §13 makes whoever offers a
modified version over a network owe those users its source, and that obligation is not much use if
nothing on the page says who holds the copyright or what the terms are. The tests below hold the three
shapes that can go wrong there — the wording written twice, the notice rendered twice, and the notice
reaching a reader in a language they cannot read.
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

from babel.messages.pofile import read_po
from fastapi.testclient import TestClient

from buncha_ai import i18n
from buncha_ai.main import app

REPO = Path(__file__).resolve().parents[1]
ROOT_LICENSE = REPO / "LICENSE"
PACKAGES = ("router", "tunnel", "mcp", "cli")
SPDX = "AGPL-3.0-only"


def test_the_license_text_is_agpl_v3():
    """The root file is the licence itself, not a stub pointing somewhere else."""
    text = ROOT_LICENSE.read_text(encoding="utf-8")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in text
    assert "Version 3, 19 November 2007" in text
    assert "END OF TERMS AND CONDITIONS" in text
    # §13 is the clause that separates AGPL from GPL, and the one that decides what an operator of a
    # modified router owes the people using it over a network. Its absence would mean GPL was committed.
    assert "Remote Network Interaction" in text


def test_every_package_ships_the_root_license_byte_for_byte():
    expected = ROOT_LICENSE.read_bytes()
    for name in PACKAGES:
        copy = REPO / "packages" / name / "LICENSE"
        assert copy.is_file(), f"packages/{name}/LICENSE is missing, so its wheel ships without terms"
        assert copy.read_bytes() == expected, f"packages/{name}/LICENSE has drifted from the root LICENSE"


def test_every_project_declares_the_spdx_expression():
    """`license` is the SPDX expression PyPI and every scanner reads; a classifier is the old shape."""
    manifests = [REPO / "pyproject.toml", *(REPO / "packages" / name / "pyproject.toml" for name in PACKAGES)]
    for manifest in manifests:
        with manifest.open("rb") as handle:
            project = tomllib.load(handle)["project"]
        where = manifest.relative_to(REPO)
        assert project.get("license") == SPDX, f"{where} does not declare {SPDX}"
        assert project.get("license-files") == ["LICENSE"], f"{where} does not ship its licence file"
        assert not [c for c in project.get("classifiers", []) if c.startswith("License ::")], (
            f"{where} carries a License :: classifier as well; PEP 639 makes that an error, not a duplicate"
        )


def test_the_readme_says_what_the_metadata_says():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "GNU Affero General Public License" in readme
    assert SPDX in readme


# --- the notice on the pages ----------------------------------------------------------------------

NOTICE_IDS = (
    "Copyright © 2026 Philip Edwards.",
    "buncha.ai is free software, available under the AGPL-3.0-only license.",
)
NOTICE_MARKUP = 'class="license-notice"'
TEMPLATES = REPO / "packages/router/src/buncha_ai/templates"


def _login(client: TestClient) -> None:
    """The signed-in shape of `/` and every admin page: the same session the panel uses."""
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"],
                                    "password": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"],
                                    "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303


def test_the_notice_is_written_once_and_every_footer_calls_it():
    """One macro holds the wording, so the landing footer and the shared one cannot state two terms.

    The landing page keeps its own footer and overrides `base.html`'s block, which is the shape where
    a second sentence would be typed out beside the first. Asserting on the files rather than on a
    render is what catches the copy that has not been rendered yet: no other template may carry a
    copyright line of its own.
    """
    macro = (TEMPLATES / "_license_notice.html").read_text(encoding="utf-8")
    for msgid in NOTICE_IDS:
        assert msgid in macro, f"{msgid!r} is not in the shared notice"
    assert SPDX in macro

    for name in ("base.html", "landing.html"):
        markup = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "license_notice()" in markup, f"{name} does not render the shared notice"

    copies = [one.name for one in sorted(TEMPLATES.glob("*.html"))
              if "Copyright" in one.read_text(encoding="utf-8") and one.name != "_license_notice.html"]
    assert copies == [], f"{copies} write their own copyright line instead of calling the macro"


def test_the_notice_is_on_every_page_once():
    """Anonymous and signed-in pages both carry it, and neither carries it twice.

    `/` is two pages — the landing pitch to a stranger, the dashboard to a signed-in reader — and the
    stranger is the one this notice exists for: they have not signed in, and whether they may read and
    fork this is a question they ask before they do. The count is the other half: `base.html` and the
    landing page's override both render the macro, so a footer that forgot to override the block would
    print the terms twice on the page where they matter most.
    """
    with TestClient(app) as client:
        for path in ("/", "/login", "/signup"):
            page = client.get(path)
            assert page.status_code == 200, path
            for msgid in NOTICE_IDS:
                assert msgid in page.text, f"{path} does not state {msgid!r}"
            assert page.text.count(NOTICE_MARKUP) == 1, f"{path} states the notice twice"

        _login(client)
        page = client.get("/")
        assert page.status_code == 200
        assert page.text.count(NOTICE_MARKUP) == 1, "the dashboard states the notice twice"
        assert SPDX in page.text


def test_every_shipped_locale_answers_the_notice():
    """The notice has to reach a reader in the language they are reading, which coverage cannot promise.

    `zh-Hans` ships partly translated on purpose (#558), so a coverage number says nothing about this
    line. A copyright notice only one language can read has not been given to the others.
    """
    for locale in i18n.SUPPORTED_LOCALES:
        with i18n.catalog_path(locale).open("rb") as handle:
            catalog = read_po(handle, locale=i18n.babel_tag(locale))
        for msgid in NOTICE_IDS:
            answer = catalog.get(msgid)
            assert answer is not None, f"{locale}: the notice id is not in its catalog at all"
            assert answer.string, f"{locale} renders {msgid!r} in English"
