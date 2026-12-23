"""#971: the public tree must not name a live host or internal machine again.

The scrub replaced real hostnames and machine labels with `router.example` and anonymous `box-*`
labels. This guard keeps the public source, docs, scripts and CI from drifting back: a new comment
quoting a live router, a fixture copied from a real fleet id, or a hard-coded endpoint fails here
before release.
"""
from __future__ import annotations

import re
from pathlib import Path

from buncha_ai.config import REPO_URL

ROOT = Path(__file__).resolve().parents[1]

# Live hostnames, maintainer identities and real fleet/container names. `boristsr` is the public GitHub
# account and is deliberately absent; `router.example` and the `box-*` labels are the chosen placeholders.
FORBIDDEN = re.compile(
    r"(?:elena|gdcorner|apocalypse|gatesy|lindevvm|voicelab|bigmac|w10-|samz-|linux-2015|"
    r"inwin|server-vk|strada|philipedwards|edwardsp)",
    re.IGNORECASE,
)

SCAN_ROOTS = ("packages", "scripts", "docs", ".github")
SCAN_FILES = ("README.md", "AGENTS.md", "ProjectRequirements.md", "TechnicalPlan.md", ".env.example")


def _public_files() -> list[Path]:
    files: list[Path] = []
    for name in SCAN_ROOTS:
        root = ROOT / name
        if root.is_dir():
            files.extend(
                p for p in root.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts
                and p.suffix in (".py", ".md", ".html", ".yml", ".yaml", ".toml", ".css", ".js", ".sh")
            )
    for name in SCAN_FILES:
        path = ROOT / name
        if path.is_file():
            files.append(path)
    return files


def test_no_live_host_or_internal_machine_name_in_the_public_tree():
    offenders: list[str] = []
    for path in _public_files():
        if path.resolve() == Path(__file__).resolve():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            match = FORBIDDEN.search(line)
            if match:
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}: {match.group(0)}")
    assert not offenders, "live host/internal name in public tree:\n" + "\n".join(offenders[:40])


def test_repo_url_points_at_the_public_repository():
    assert REPO_URL == "https://github.com/boristsr/buncha.ai"
