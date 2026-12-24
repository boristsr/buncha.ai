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
"""
from __future__ import annotations

import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOT_LICENSE = REPO / "LICENSE"
PACKAGES = ("router", "tunnel", "mcp")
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
