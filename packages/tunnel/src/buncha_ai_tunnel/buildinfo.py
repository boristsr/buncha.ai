"""What this agent was built from, as its image knows it (#626).

The fleet problem this answers: an operator with twelve tunnel hosts has no shell on any of them, and
nothing the router knew about a server said which build was running there. #626 measured the audit that
could not be done — machines had been fixed, and no read distinguished the ones that had restarted onto
the new image from the ones that had not.

This is the agent's smaller copy of the router's `buncha_ai/buildinfo.py`, and the two agree on exactly
the points that have to agree: the same stamp file, the same default path (each image has its own
filesystem, so one name is not an ambiguity), and the same rule that a stamp nobody wrote is reported as
**unknown** rather than guessed. It is deliberately smaller, because the agent does nothing with the
fact but report it once at connect.

**Telemetry, not attestation** — the maintainer's ruling on 2026-12-13, and the reason this module is
allowed to be this simple. The value is written by the host the tunnel connects from, so it says what
that host *claims* to be running. That is worth showing an operator on their own server card and is
worth nothing as a gate, which is the difference between this and the router's own build identity: the
router's stamp was written by the builder, so it may decide something; this one may not decide anything,
and `tests/test_agent_build_report.py` holds that line by checking no routing or admission module reads
it.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from structlog import get_logger

log = get_logger("agent.buildinfo")

#: Same *default path* as the router's stamp — the publish job passes one set of build args to both image
#: legs and a container cannot see the other's `/app` — but a deliberately **separate name**, because a
#: compose file can hand one environment to both services, and an operator repointing the router's stamp
#: must not silently repoint an agent's at a file with the router's commit in it. `docs/deployment.md`
#: § *Build identity* owns both names.
BUILD_INFO_ENV = "BUNCHA_AI_TUNNEL_BUILD_INFO"
DEFAULT_BUILD_INFO_PATH = "/app/build-info.json"

#: What the card says when the image carries no stamp — a plain `docker build .`, or a wheel install
#: nobody stamped. An honest gap, never an empty string that a reader could mistake for a value.
UNKNOWN = "unknown"


@dataclass(frozen=True)
class AgentBuild:
    """What this process knows of its own build, as it is reported to the router.

    `source` is part of the report and not decoration: `baked` means the image build wrote this from its
    own checkout, `unknown` means nothing knew. A reader who cannot see the difference cannot weigh the
    answer.
    """

    source: str = "unknown"
    commit: str | None = None
    image_version: str | None = None

    def as_frame(self) -> dict[str, str | None]:
        """The `hello` frame's payload for this build — plain JSON, `null` for what is not known."""
        return {"source": self.source, "commit": self.commit, "image_version": self.image_version}

    @property
    def display(self) -> str:
        """The one string a card prints: the most specific thing known, or `unknown`."""
        return self.image_version or self.commit or UNKNOWN

    def as_log(self) -> str:
        """Compact form for a log line, so an operator can grep a deploy by its build."""
        return f"{self.source}:{self.display}"


def _text(value: object) -> str | None:
    """A stamp field as trimmed text, or None for blank — a builder that passed `--build-arg X=` meant it."""
    return value.strip() if isinstance(value, str) and value.strip() else None


@lru_cache(maxsize=1)
def agent_build() -> AgentBuild:
    """Read the stamp once: a container is not recompiled underneath a running process."""
    path = Path(os.environ.get(BUILD_INFO_ENV, "").strip() or DEFAULT_BUILD_INFO_PATH)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # Missing is the normal case for an image built outside the publish job, so it is not a warning.
        log.debug("agent_build_info_unreadable", path=str(path), error=str(exc))
        return AgentBuild()
    try:
        data = json.loads(raw)
    except ValueError as exc:
        # A stamp that does not parse is not an identity. Half-reading one would put a commit in the
        # operator's UI that no build was made from.
        log.warning("agent_build_info_malformed", path=str(path), error=str(exc))
        return AgentBuild()
    if not isinstance(data, dict):
        log.warning("agent_build_info_without_commit", path=str(path))
        return AgentBuild()
    # A stamp with no commit is not a build identity, whatever else is in it — the router's own rule,
    # same shape: reporting `baked` over it would be the invention this function exists to avoid.
    commit = _text(data.get("git_commit"))
    if not commit:
        log.warning("agent_build_info_without_commit", path=str(path))
        return AgentBuild()
    return AgentBuild(
        source="baked",
        # The short form: the card has a few characters to spare, and the full sha is on the router's
        # own build route for anyone who needs the whole thing.
        commit=commit[:7] if len(commit) >= 7 else commit,
        image_version=_text(data.get("image_version")),
    )
