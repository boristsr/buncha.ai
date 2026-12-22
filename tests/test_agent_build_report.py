"""#626: what the tunnel hosts are running — reported by them, shown to their owners, used by nothing.

The measurement behind the ticket was an fleet audit nobody could perform. A router can see that a tunnel is
connected and can see its engine's model list; nothing it knew about a server said which build the agent
container was. So an operator who pushed a new agent image could not tell the twelve hosts that restarted
onto it from the four that had been running the same container for a week, and the only machine that could
answer — the host itself — was the one they had no shell on.

The maintainer's ruling on 2026-12-13 drew the line this suite exists to hold. The agent **reports** its
build in the `hello` frame and the router shows it on the server card: telemetry. It is not **attestation**
— the host writes that value about itself — so nothing that decides anything may read it, which is the
opposite of the router's own stamp from #464, written by the builder and therefore allowed to settle a
question. Unknown is the literal `unknown`, never a guess from the package version.

Four things are checked here, and the third is the one that outlives the feature:

* the agent reads the stamp its image was baked with, and an image nobody stamped says so — a file that
  does not parse, or that parses with no commit in it, is discarded rather than half-read, because a
  partial stamp is a fabricated one;
* the read is optional in both directions: the field arrives on an unversioned frame, so a stale agent that
  sends no `agent_build`, a frame whose payload is a string, and an over-long value are all handled without
  failing the tunnel — a self-reported string is also a rendering input, so it is bounded in length;
* **no routing or admission code reads the value.** Enforced by listing every file in the router package
  that may name it, so a future eligibility check that "just" prefers a newer agent fails the suite rather
  than shipping;
* the report is a property of the live connection: while no tunnel is up there is nothing to show, and the
  card shows nothing rather than the build that was connected last hour.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from buncha_ai.tunnel import protocol
from buncha_ai.tunnel.registry import TunnelConnection, registry
from buncha_ai_tunnel import buildinfo as agent_build

REPO = Path(__file__).resolve().parents[1]
ROUTER_SRC = REPO / "packages" / "router" / "src" / "buncha_ai"
ROUTER_DOCKERFILE = REPO / "Dockerfile.router"
AGENT_DOCKERFILE = REPO / "Dockerfile.tunnel"
WORKFLOW = REPO / ".github" / "workflows" / "images.yml"
DEPLOYMENT = REPO / "docs" / "deployment.md"
TUNNEL_GUIDE = REPO / "docs" / "tunnel-agent.md"
ROUTING_GUIDE = REPO / "docs" / "routing.md"

A_COMMIT = "0c9c4ea1f2b3c4d5e6f708192a3b4c5d6e7f8091"

#: Every file in the router package allowed to name the reported build at all. The three tunnel modules
#: receive and carry it, and the admin view is the only reader — which is the ruling expressed as a set:
#: the value exists so a person can see it, and seeing is the only permitted use.
REPORT_READERS = {
    "tunnel/protocol.py",    # the frame's shape and the tolerant read
    "tunnel/registry.py",    # stored on the live connection
    "tunnel/endpoint.py",    # captured from `hello`, once, at connect
    "admin/web.py",          # the server card
}


@pytest.fixture(autouse=True)
def stamp(monkeypatch, tmp_path):
    """Point the agent at a stamp file of the test's own, read cold, and hand back a writer.

    Two hazards this removes. `agent_build()` is `lru_cache`d — a container is not recompiled underneath a
    running process — so a test that wrote a stamp would otherwise read its predecessor's answer and pass
    for the wrong reason. And the env var has to move off the default, because a `/app/build-info.json`
    baked into whatever container runs this suite would otherwise answer every "unknown" assertion with a
    real commit. A test that writes nothing is testing the no-stamp agent, which is the common case: the
    file simply is not there.
    """
    path = tmp_path / "build-info.json"
    monkeypatch.setenv(agent_build.BUILD_INFO_ENV, str(path))
    agent_build.agent_build.cache_clear()

    def write(payload: Any) -> None:
        """The stamp as JSON, or as raw text: "what if it is not JSON" is a question about bytes."""
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")

    yield write
    agent_build.agent_build.cache_clear()


# --------------------------------------------------------------------------- what the agent claims
def test_an_image_that_was_baked_reports_what_the_bake_wrote(stamp) -> None:
    stamp({"git_commit": A_COMMIT, "image_version": "dev-0c9c4ea", "dirty": False})
    build = agent_build.agent_build()
    assert build.source == "baked"
    assert build.commit == A_COMMIT[:7], "the card gets the short commit; the full sha stays in the file"
    assert build.display == "dev-0c9c4ea", "the published tag is more useful on a card than a sha is"
    assert build.as_log() == "baked:dev-0c9c4ea"


def test_a_commit_only_stamp_still_identifies_the_build(stamp) -> None:
    """A build with no published tag is not an unknown build — the commit is the answer."""
    stamp({"git_commit": A_COMMIT})
    build = agent_build.agent_build()
    assert build.source == "baked" and build.image_version is None
    assert build.display == A_COMMIT[:7]


def test_an_agent_with_no_stamp_says_so_rather_than_guessing() -> None:
    """`unknown` is the required answer, not an empty string and not `__version__`.

    The package version is a claim about the wheel, and every dev build since the last release carries the
    same one — which is exactly the field that made the router's own builds indistinguishable (#605).
    """
    build = agent_build.agent_build()
    assert build.source == "unknown" and build.display == "unknown"
    assert build.as_frame() == {"source": "unknown", "commit": None, "image_version": None}
    assert agent_build.UNKNOWN not in ("", None) and agent_build.UNKNOWN != "0.1.0"


@pytest.mark.parametrize(
    "payload",
    [
        "not json at all",
        json.dumps([{"git_commit": A_COMMIT}]),          # a list, not an object
        json.dumps({"git_branch": "devnext", "built_at": "2026-12-13T00:00:00Z"}),  # no commit
        json.dumps({"git_commit": "   "}),               # a commit that is only whitespace
        json.dumps({"git_commit": None}),
    ],
    ids=["unparseable", "not-an-object", "no-commit", "blank-commit", "null-commit"],
)
def test_a_stamp_that_is_not_an_identity_is_discarded(stamp, payload: str) -> None:
    """Half-reading a stamp would put a build identity on a card that no build was made from.

    Same rule, same shape as the router's own reader (#464): no commit means no identity, whatever else
    the file asserts.
    """
    stamp(payload)
    assert agent_build.agent_build().source == "unknown"


def test_the_two_builders_bake_the_path_the_two_readers_read() -> None:
    """`Dockerfile.tunnel` writes where `buncha_ai_tunnel/buildinfo.py` looks, and stops when it has no commit.

    Two constants in two languages with nothing else checking they agree. The per-file half matters:
    `tests/test_build_identity.py` compares the publish job's build args against the *union* of both
    Dockerfiles, so a name missing from the agent image alone is invisible there — which is how the agent
    image ended up declaring none of them while still being handed all seven.
    """
    dockerfile = AGENT_DOCKERFILE.read_text(encoding="utf-8")
    assert agent_build.DEFAULT_BUILD_INFO_PATH in dockerfile, (
        f"Dockerfile.tunnel no longer writes {agent_build.DEFAULT_BUILD_INFO_PATH}"
    )
    assert "if not commit" in dockerfile, (
        "the bake step no longer treats a missing commit as 'bake nothing'"
    )


def test_the_tunnel_image_declares_every_build_arg_the_publish_job_passes() -> None:
    """Both image legs get one set of `--build-arg`s, so each Dockerfile has to declare them itself.

    An `ARG` a Dockerfile does not declare is dropped without a word in the Actions log, and an empty
    `GIT_COMMIT` makes the bake step write nothing — so the failure this catches is silent twice over and
    shows up as a fleet of hosts reporting `unknown`.
    """
    block = WORKFLOW.read_text(encoding="utf-8").split("build-args: |", 1)[1].splitlines()
    passed = {m.group(1) for line in block if (m := re.match(r"^ {12}([A-Z][A-Z0-9_]*)=", line))}
    declared = set(re.findall(r"^ARG\s+([A-Z][A-Z0-9_]*)\s*=?", AGENT_DOCKERFILE.read_text("utf-8"), re.M))
    assert passed, "the publish job passes no build args at all"
    assert not passed - declared, f"build args {AGENT_DOCKERFILE.name} does not declare: {sorted(passed - declared)}"


def test_the_agents_stamp_path_is_a_name_the_environment_guide_owns() -> None:
    """An environment name an operator can set is a name `docs/deployment.md` has to declare."""
    section = DEPLOYMENT.read_text(encoding="utf-8").split(
        "### Names that look like settings but are not", 1
    )[1].split("\n### ", 1)[0]
    assert f"`{agent_build.BUILD_INFO_ENV}`" in section, (
        "the agent reads its stamp path from the environment, and the environment guide does not name it"
    )


# --------------------------------------------------------------------------- the frame the router reads
def test_a_report_is_kept_as_the_fields_a_card_shows() -> None:
    hello = {
        "type": "hello",
        "agent_version": "0.2.0",
        "agent_build": {"source": "baked", "commit": "0c9c4ea", "image_version": "dev-0c9c4ea"},
    }
    build = protocol.parse_agent_build(hello)
    assert (build.source, build.commit, build.image_version) == ("baked", "0c9c4ea", "dev-0c9c4ea")
    assert build.version == "0.2.0", "the agent's package version arrived in the frame and is not lost"
    assert build.display == "dev-0c9c4ea" and build.as_log() == "baked:dev-0c9c4ea"


def test_an_absent_field_is_unknown_and_costs_nothing() -> None:
    """An agent older than the field connects exactly as well as one that has it.

    The hello frame has no version negotiation, so optionality on read is the only compatible choice in
    both directions (#626). The `agent_version` a stale agent does send is kept, because it is the only
    thing that host can tell anyone.
    """
    build = protocol.parse_agent_build({"type": "hello", "v": 1, "engine_url": "http://127.0.0.1:1"})
    assert build.source == "unknown" and build.version is None and build.display == "unknown"
    assert protocol.parse_agent_build({"agent_version": "0.1.0"}).version == "0.1.0"


@pytest.mark.parametrize(
    "payload",
    [None, "baked", 7, ["0c9c4ea"], {"source": 5, "commit": ["0c9c4ea"]}, {"commit": "   "}],
    ids=["null", "string", "number", "list", "non-string-fields", "blank"],
)
def test_a_frame_cannot_break_the_read_by_being_shaped_wrong(payload: Any) -> None:
    """A peer decides what arrives (#265's rule for every frame), and this one is not even versioned.

    Each payload has to produce *something displayable* — never an exception that would take the tunnel
    down over a string the card was going to print.
    """
    build = protocol.parse_agent_build({"type": "hello", "agent_build": payload})
    assert build.source == "unknown"
    assert None in (build.commit, build.image_version) or isinstance(build.commit, str)


def test_a_report_cannot_widen_its_own_card() -> None:
    """A 16 MB frame carrying a megabyte of `commit` is a rendering attack on the operator's own page.

    Truncating is the whole response: the value is worth showing and is not worth validating as a git
    object, so the only honest bound is a length.
    """
    huge = "a" * (protocol.AGENT_BUILD_FIELD_MAX * 5)
    build = protocol.parse_agent_build({"agent_build": {"source": "baked", "commit": huge}})
    assert build.commit == "a" * protocol.AGENT_BUILD_FIELD_MAX
    assert len(build.display) <= protocol.AGENT_BUILD_FIELD_MAX


def test_an_unrecognised_source_is_kept_not_folded_into_unknown() -> None:
    """A newer agent naming a source this router has not met is reporting something true about itself.

    "Not a source this router knows" and "nothing knows" are different claims, and flattening them would
    make a forward-compatible agent look like a broken one.
    """
    build = protocol.parse_agent_build({"agent_build": {"source": "signed-oci", "commit": "0c9c4ea"}})
    assert build.source == "signed-oci"


# --------------------------------------------------------------------------- the connection, and only it
class _Ws:
    """Just enough websocket for `TunnelConnection.__init__`; nothing here sends."""


def _connection(server_id: int, build: protocol.AgentBuild | None) -> TunnelConnection:
    conn = TunnelConnection(_Ws(), server_id)
    conn.agent_build = build
    return conn


def test_a_connection_has_no_report_until_a_hello_has_been_read() -> None:
    """`None` is the state between `accept()` and the hello — and the state forever for a stale agent.

    The card's rule (show nothing rather than something stale) starts here: there is no moment in a
    connection's life where a build could be displayed that has not been reported on *this* connection.
    """
    assert TunnelConnection(_Ws(), 1).agent_build is None


def test_the_report_lives_and_dies_with_the_connection() -> None:
    """Ask while the tunnel is down and the answer is nothing, not the last build that was connected."""
    build = protocol.AgentBuild(source="baked", commit="0c9c4ea", image_version="dev-0c9c4ea")
    conn = _connection(4242, build)

    async def _register() -> None:
        await registry.register(conn)

    asyncio.run(_register())
    try:
        assert registry.agent_build(4242) is build
        assert registry.agent_build(4243) is None, "a server with no tunnel is not an unknown build"
        conn.closed = True
        assert registry.agent_build(4242) is None
    finally:
        conn.closed = False
        registry.unregister(4242, conn)


# --------------------------------------------------------------------------- the ruling: nothing decides with it
def _names_the_report(path: Path) -> bool:
    return re.search(r"\bagent_build\b|\bAgentBuild\b", path.read_text(encoding="utf-8")) is not None


def test_only_the_surfaces_that_show_it_may_name_it() -> None:
    """No routing, admission, refusal, or gate code reads what an agent claims about itself (#626).

    An allowlist rather than a scan for misuse, because misuse here is *reading the right field in the
    wrong place*: an eligibility step that prefers a newer agent looks reasonable, is undetectable from
    behaviour, and turns a self-reported string into an attack surface — a host that wants its traffic
    would learn which value to send. Anything new that wants this value has to be added to
    `REPORT_READERS` deliberately, which is the point at which it becomes a decision worth a ticket.
    """
    readers = {
        str(p.relative_to(ROUTER_SRC))
        for p in sorted(ROUTER_SRC.rglob("*.py"))
        if _names_the_report(p)
    }
    unexpected = readers - REPORT_READERS
    assert not unexpected, (
        f"these router modules read the agent's self-reported build and may not: {sorted(unexpected)}"
    )


def test_the_routing_package_names_it_nowhere() -> None:
    """The narrowest form of the rule above, so a broken allowlist still reports the specific violation."""
    offenders = [str(p.relative_to(ROUTER_SRC)) for p in sorted((ROUTER_SRC / "routing").rglob("*.py"))
                 if _names_the_report(p)]
    assert offenders == [], f"routing code reads a self-reported build: {offenders}"


def test_the_capture_happens_after_the_frame_is_identified_and_before_any_decision() -> None:
    """Where the read sits in `endpoint.py` is part of the ruling, not an implementation detail.

    The connection is accepted on its token before the hello is parsed, so a build string cannot influence
    admission; capturing it after `registry.register` and logging it is all the handling allowed. Asserted
    as text order because both halves of that ordering are load-bearing and neither is typed.
    """
    text = (ROUTER_SRC / "tunnel" / "endpoint.py").read_text(encoding="utf-8")
    assert text.index("await registry.register(conn)") < text.index("parse_agent_build(hello)"), (
        "the reported build is now read before the tunnel is accepted — which makes a self-report an "
        "admission input, the thing #626's ruling forbids"
    )


# --------------------------------------------------------------------------- what the guides promise
def test_the_report_is_documented_as_telemetry_rather_than_evidence() -> None:
    """Both guides that mention the value have to say it is the host's own claim.

    A card that shows a build string will be read as a check. The sentence that says it is not one is what
    stops someone filing "the router should have refused the old agent" as a bug, so it is pinned in the
    two places a reader meets the tag.
    """
    deployment = DEPLOYMENT.read_text(encoding="utf-8")
    assert "telemetry, not" in deployment, "deployment.md lost the word that settles what the value is"
    agent_guide = TUNNEL_GUIDE.read_text(encoding="utf-8")
    assert "reported, not verified" in agent_guide
    routing = ROUTING_GUIDE.read_text(encoding="utf-8")
    assert "tests/test_agent_build_report.py" in routing, (
        "routing.md's eligibility step now names this rule; it has to name the guard that holds it too"
    )
