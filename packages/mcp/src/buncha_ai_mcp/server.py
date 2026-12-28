"""MCP server exposing the buncha.ai admin API as agent tools (#62).

Runs over **stdio** (Claude Desktop / local agent harnesses) or **streamable HTTP** (remote
agent harnesses). Two credentials, two directions: ``BUNCHA_AI_ADMIN_TOKEN`` is what this server
presents **to the router** (``BUNCHA_AI_BASE_URL``, default ``http://localhost:8000``), and
``BUNCHA_AI_MCP_AUTH_TOKEN`` is what a client must present **to this server** on the HTTP
transports (#272) — stdio trusts the local harness that spawned it, an HTTP endpoint refuses to
start without its own credential. Every tool is a thin wrapper over the documented admin REST
API, so ownership, SSRF guards, and the shown-once secret rules all apply unchanged.

Typical agent flow to bring a server online:
  create_server → (run the returned docker_command on the host) → poll get_server until
  ``routable`` is true → list_models to see the exact ids to call ``/v1`` with.
"""
from __future__ import annotations

import argparse
import functools
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .client import LocalRefusal, ModelRowNotFound, RouterAPIError, RouterClient
from .http_guard import (
    LOOPBACK_HOSTS,
    allowed_hosts_from_env,
    build_http_app,
    caller_token,
)

INSTRUCTIONS = (
    "Configure and operate a buncha.ai instance. A server is either 'tunnel' (an agent "
    "container on the inference host dials back) or 'direct' (the router reaches engine_url "
    "itself). create_server returns a shown-once tunnel_token and docker_command for tunnel "
    "mode; run that command on the host, then poll get_server until 'routable' is true "
    "(enabled + live + at least one discovered model). list_models returns the exact "
    "<server>/<model_id> ids inference clients send to /v1. Shown-once secrets come back from exactly "
    "six tools — create_server, regenerate_token, create_client_key, create_admin_token, create_peer, "
    "and rotate_peer_code (#431, #1201) — "
    "and none of them can be re-read afterwards: list_client_keys gives a key_prefix, "
    "client_key_snippets describes a key without printing it, list_admin_tokens gives metadata, "
    "and list_peers answers only peering_code_present with an expiry. "
    "Per-(server, model) prices (#243), per-model generation defaults (#150) and "
    "virtual pools (#363) each have their own tools (#430): a price, a default or a pool is one narrow "
    "call, not a whole-document apply, and each one is live on the next request. Mint what you need and "
    "revoke_client_key it when the job is done — #338 measured what a live throwaway key costs an hour. "
    "Admin API tokens (#431) follow the same discipline in three tools of their own: list_admin_tokens "
    "(metadata, no secret), create_admin_token, and revoke_admin_token. The mint is for this "
    "credential's own account — no parameter exists to mint as somebody else — and it must name "
    "expires_in_days, never more than 30: an agent's credential is time-boxed by the project's own "
    "operator rule, and a refusal there mints nothing. "
    "Peering (#1177 stage 1) is nine tools about another router: create_peer invites and shows the "
    "peering code once, rotate_peer_code replaces it, store_peer_code keeps the code their router minted "
    "for us, handshake_peer dials them and records the identity they proved, list_peers and get_peer read "
    "the relationship, update_peer relabels, re-points or pauses it, delete_peer revokes it, and "
    "get_peering_identity answers this box's own instance id, key and fingerprint — the half of the "
    "§8 cross-check a peer row cannot carry. Their "
    "models arrive namespaced as <handle>/…, and #1186 rules that "
    "full id as the only spelling that reaches another organisation's machines. The peering code "
    "invites and nothing more: our /v1 refuses it, because a peer has no client key here (#1198), so "
    "stage 1 pulls a peer's models and does not yet serve it ours. "
    "Any tool whose rights do not cover the call "
    "answers an error result carrying the router's refusal, rule sentence included after the tool "
    "name (#1163), so read the sentence and act on it rather than retrying. "
    "export_config and import_config "
    "round-trip the whole declarative config — settings, servers, profiles, per-server model prices "
    "and capability "
    "overlays — and import_config answers per-section counters, including posture_skipped: a "
    "security-posture loosening in the document is refused unless the call itself carries "
    "acknowledge_posture (#279). import_config can also declare restore, which lifts the rule "
    "against rewriting a server the caller does not own (#243's reduce-only gate, #286): the answer's "
    "restore_applied and restore_rows name every foreign row that moved, and those are what an agent "
    "reports back rather than a bare 'config applied'. Both tools pick their route from the "
    "credential (#336): an admin token is answered with the whole fleet and the runtime settings, "
    "any other account with only its own rows — flagged scoped, with settings refused outright. "
    "Check 'scoped' before treating a document as a whole-fleet export."
)


def _carries_refusal_text(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Make a refusal an *anticipated* tool failure, so its text reaches the caller (#1163).

    The SDK's tool runner takes one of two branches. A `ToolError` is the author's own anticipated
    failure: the call returns `is_error` with its message for the model to read. Anything else is a
    crash — the client reads only `Error executing tool <name>` and the exception's own text stays on
    the server (`mcp/server/mcpserver/tools/base.py`, the `except Exception` branch). `RouterAPIError`
    is a crash to that runner, so #431's Q2 ruling — *the refusal must arrive verbatim, rule sentence
    included* — held in process and not over the wire: an agent refused on ownership (#141), the
    token floor (#822), or the private-engine guard (#277) got a tool name and nothing it could act
    on. `ModelRowNotFound` is carried for the same reason: it exists to say which list to look in,
    and `LocalRefusal` because this surface writes its own refusals before calling a route (#1167) —
    a mint naming no expiry, a price call naming no price — and their sentences are the whole point
    of them.

    This chooses the branch and decides nothing else. The route still decides the permission, and the
    client still raises its own types, so a caller using `RouterClient` as a library keeps writing
    `except RouterAPIError`.
    """

    @functools.wraps(fn)
    async def wrapped(**kwargs: Any) -> Any:
        try:
            return await fn(**kwargs)
        except (RouterAPIError, ModelRowNotFound, LocalRefusal) as exc:
            raise ToolError(str(exc)) from exc

    return wrapped


def build_server(client: RouterClient) -> MCPServer:
    """Create an MCP server whose tools call ``client`` (injectable for tests)."""
    mcp = MCPServer(name="buncha-ai-admin", instructions=INSTRUCTIONS)

    def tool() -> Callable[[Callable[..., Any]], Any]:
        """`mcp.tool()`, with #1163's boundary put around the function before it is registered.

        The signature, the docstring and the name come from the wrapped function through
        `functools.wraps`, so the published schema and description are unchanged; only failures
        leaving the body are reframed.
        """

        def decorator(fn: Callable[..., Any]) -> Any:
            return mcp.tool()(_carries_refusal_text(fn))

        return decorator

    @tool()
    async def list_servers(deleted: str = "active") -> list[dict[str, Any]]:
        """List inference servers this token can manage. deleted: active | all | deleted."""
        return await client.list_servers(deleted)

    @tool()
    async def get_server(server_id: int) -> dict[str, Any]:
        """Fetch one server, including online / model_count / routable status.

        `disabled_by_guard` says why an `enabled: false` row is out of rotation when a policy, not a
        person, turned it off: `private_engine_urls` means the private-engine URL switch did (#277),
        so it comes back on its own when that switch is lifted and `enable_server` cannot force it.

        `nested_router` states #139's outcome in one word — `refused`, `allowed`, or `null` when the
        endpoint has never been fingerprinted, which is unknown rather than a pass (#296).

        `route_matrix` reports which of the router's other routed surfaces the engine mounts —
        `supported` / `unsupported` / `unmeasured` per surface, with `route_matrix_evidence`,
        `route_matrix_probed_at` and `route_matrix_authenticated` beside it. An empty map means the
        probe has never run here, which is unknown rather than "mounts nothing" (#197).
        `route_matrix_sources` says who decided each of those verdicts (#329): `origin-answer` is the
        engine's own reply, `known-by-version` is what this router ships about the engine's family and
        version without asking it — same keys as `route_matrix`, and only the first is something a
        routing decision may rest on today.

        **Rights: owner-or-admin.** An id you cannot see and an id that does not exist both answer `404`,
        without saying which. A tombstoned server answers `200` here, badged `deleted: true`, because the
        row is what its owner reads afterwards — the mutation routes are the ones that refuse it, with
        `410`.
        """
        return await client.get_server(server_id)

    @tool()
    async def create_server(
        name: str | None = None,
        display_name: str | None = None,
        connect_mode: str = "tunnel",
        engine_url: str = "http://127.0.0.1:8000",
        max_concurrent: int = 1,
        node_type: str = "auto",
        share_scope: str = "owner",
        # #693: the weekly schedule that decides WHEN share_scope is in force. Omit it for no
        # schedule — shared whenever the scope allows, which is what every server written before
        # the field existed answers. Each window is {"days": [0-6], "start": "HH:MM",
        # "end": "HH:MM"} in UTC, Monday = 0, start inclusive and end exclusive; end <= start
        # wraps past midnight and start == end is twenty-four hours.
        share_windows: list[dict[str, Any]] | None = None,
        enabled: bool = True,
        # #255: None means "let the router decide" — the field is left out of the create payload
        # so discovery infers it once at the first fingerprint. Passing either value is a human
        # statement and no later fingerprint touches it.
        single_model_mode: bool | None = None,
        # #439: residency enforcement for this machine. Omitting it leaves the server off, and —
        # unlike `single_model_mode` — nothing is ever inferred here, so omitting is not "let the
        # router decide"; it is "do not hold anything here".
        residency_enabled: bool = False,
        # #434: the stream-and-reassemble lever, spelled as three words because it has three positions
        # and an omitted boolean cannot say "hand it back". `default` (the default) asks the engine
        # family's statement, which today is off for every family until a probe earns it.
        stream_to_upstream: str = "default",
        allow_nested_router: bool = False,
    ) -> dict[str, Any]:
        """Register a server. Tunnel mode returns a shown-once tunnel_token + docker_command.

        name must be a slug [A-Za-z0-9_.-]; omit it to register with a generated
        `<Verb>-<Creature>` name like Galloping-Goliath (#207), which is unique among live
        servers and usernames. The name is the server's public-id prefix — every model it
        serves is advertised as `<name>/<model>` — so pass a deliberate one when a client
        config must stay stable across restarts.
        display_name is an optional human-readable label ("Studio Mac") (#207). It is free text,
        not unique, and never used for addressing: clients keep sending `<name>/<model>`, so a
        label changes only what the UI and analytics show. Omit it for no label.
        Pass enabled=false to stage a server before its agent connects. engine_url is the
        inference engine's OpenAI-compatible base URL.
        single_model_mode=true restricts concurrent requests on this server to one model at
        a time (#98) — use it for engines that keep only one model resident. Omit it to let
        the router infer the flag once, at the server's first fingerprint (#255): it only
        ever turns the flag on, and naming it here makes the value yours forever.
        allow_nested_router=true accepts an engine_url that is another buncha.ai; by default
        discovery detects the nesting and refuses the server (#139).
        residency_enabled=true lets a long conversation keep this machine's model pair for its
        protection horizon, so a request from another conversation waits for it (#439). It acts only
        while the fleet-wide `conv_residency_enabled` is on too. Worth it on an engine that keeps a
        warm prefix and loses it under contention; on one that retains no prefix it only adds
        waiting, which is why the switch is per-server.
        share_windows (#693) is the weekly schedule that decides WHEN share_scope is in force: a list
        of {"days": [0–6], "start": "HH:MM", "end": "HH:MM"}, days being weekdays with 0 = Monday,
        start inclusive and end exclusive, both whole minutes of a UTC day; end <= start wraps past
        UTC midnight, and start == end is twenty-four hours, which is how "all day" is written
        (00:00–00:00). Omit it for no schedule — shared whenever the scope allows — and get_server
        reads the schedule back, with share_windows_now answering "shared this instant" so the window
        arithmetic stays in one place.
        stream_to_upstream (#434) decides what this engine is asked when a caller wants one complete
        answer: "off" (the behaviour today) asks for one body, "on" asks for a stream the router puts
        back together, and "default" — the default — leaves it to the engine family's statement, which
        is off for a family nobody has probed. A caller cannot tell which happened; what changes is its
        wait, which stops depending on whether the engine sends its headers before the answer exists.
        There is no wire-protocol parameter (#239): what an engine speaks is what its probe
        answers, nobody pins it, and a new server reports its protocols as unknown until the
        first fingerprint cycle runs. get_server reports the probed set.

        **Rights and refusals:** any **active** account may register a server, and it owns what it
        creates — an administrator's mint lands on the administrator, not on somebody else. A name no
        active server and no live username claims is required, and a collision is `409` (#677: matching
        folds case, so `GPU1` and `gpu1` are one name). A malformed field, or a direct `engine_url` the
        SSRF guard forbids, is `422` (§11). A detected nested router is **not** a refusal: the create
        answers 201 and `nested_router: refused` (#139), which is why the response is read, not assumed.
        """
        fields: dict[str, Any] = {
            "name": name, "display_name": display_name, "connect_mode": connect_mode,
            "engine_url": engine_url,
            "max_concurrent": max_concurrent, "node_type": node_type, "share_scope": share_scope,
            "enabled": enabled, "allow_nested_router": allow_nested_router,
            "residency_enabled": residency_enabled,
        }
        # #434: `default` is left out of the payload so the column stays NULL — the state that means the
        # engine family decides. `on`/`off` become the boolean override the API takes; any other word is
        # passed through untouched, because refusing a bad enum value is the API's job, as it is for
        # `node_type` and `connect_mode` above, and the 422 is what the agent should see.
        if stream_to_upstream in ("on", "off"):
            fields["stream_to_upstream"] = stream_to_upstream == "on"
        elif stream_to_upstream != "default":
            fields["stream_to_upstream"] = stream_to_upstream
        # #255: an omitted flag is left out of the payload entirely — sending `null` would be a
        # validation error, and sending `false` would be an answer. Only a payload that never
        # names the field tells the router "you may decide this once".
        if single_model_mode is not None:
            fields["single_model_mode"] = single_model_mode
        # #693: same omission rule. A create that names no windows carries no `share_windows` key,
        # and the route stores no schedule — shared whenever the scope allows.
        if share_windows is not None:
            fields["share_windows"] = share_windows
        return await client.create_server(**fields)

    @tool()
    async def update_server(
        server_id: int,
        name: str | None = None,
        display_name: str | None = None,
        engine_url: str | None = None,
        max_concurrent: int | None = None,
        node_type: str | None = None,
        share_scope: str | None = None,
        # #693: replaces the weekly schedule that decides WHEN share_scope is in force. Omit it to
        # leave the schedule alone; [] is the statement "no schedule" and a real write. On a server
        # you do not own the #141 gate judges the new schedule at minute level and answers a
        # widening with 403 — the same rule `share_scope` follows, one step finer.
        share_windows: list[dict[str, Any]] | None = None,
        enabled: bool | None = None,
        model_access_mode: str | None = None,
        model_selection: list[str] | None = None,
        single_model_mode: bool | None = None,
        # #439: None leaves the machine's residency setting untouched; True/False sets it. Turning
        # it on for a server you do not own is refused — the holds spend that owner's other callers.
        residency_enabled: bool | None = None,
        # #434: omit it and the lever is not touched; "on"/"off" are the operator's override; "default"
        # hands the decision back to the engine family's statement, which is the third position the
        # column holds and the only spelling that reaches it.
        stream_to_upstream: str | None = None,
        allow_nested_router: bool | None = None,
    ) -> dict[str, Any]:
        """Edit a server's settings. Only the fields you pass are changed.

        Enabled (#33, #194): `enabled=false` takes any server out of rotation, including one you
        do not own. Switching a foreign server back on is the owner's call — a `true` that would
        flip a disabled foreign server answers 403; echoing `true` for a server that is already
        enabled is a no-op and still applies your other fields. A `true` on a `direct` server whose
        `engine_url` is private or loopback is refused 409 while `allow_private_engine_urls` is off
        (#277): that switch put the row out of rotation and it returns when the switch returns.

        Model availability (#99): model_access_mode = blocklist (all discovered except the
        selected), allowlist (only the selected), or disabled (none). model_selection replaces
        the selected ids — BARE engine ids as the server advertises them (the list_models tool
        shows each model's model_id and its server); pass [] to clear the selection.

        Single-model mode (#98): true = the server only runs concurrent requests targeting
        the same model; requests for other models queue until the served model drains.
        Passing a value here is a decision and makes the flag yours forever — discovery's
        inference (#255) never touches a field a human has changed, and it only ever turns
        a flag on, never off. get_server reports whether the current value is inferred
        (`single_model_inferred`) and the sentence naming its evidence.

        Nested router (#139): allow_nested_router=true lets the server route even though its
        engine_url is another buncha.ai; false (the default) makes discovery refuse it.
        A flip takes effect on the next discovery pass.

        Sharing hours (#693): share_windows replaces the weekly schedule that decides WHEN share_scope
        is in force, in the same {"days": [0–6], "start": "HH:MM", "end": "HH:MM"} UTC shape create_server
        takes — Monday = 0, start inclusive, end exclusive, end <= start wraps past midnight, and
        start == end is twenty-four hours ("all day" is 00:00–00:00). [] writes "no schedule": shared
        whenever the scope allows. Omit the field to leave the schedule alone. On a server you do not
        own the #141 gate judges it at minute level: an administrator may cut minutes out of a foreign
        schedule and may not add any, so clearing it — which shares every minute the deleted windows
        held shut — is a widening and answers 403 "Admins may not widen sharing on a server they do
        not own (they may narrow it)."

        Conversation residency (#439): residency_enabled=true lets a long conversation keep this
        machine's model pair for its protection horizon, so a request from another conversation
        waits out the rest of that horizon before it may take a slot. Nothing is inferred here and
        nothing is stamped — the value is the whole story — and it acts only while the fleet-wide
        `conv_residency_enabled` is on as well, so setting it on a server changes nothing until the
        operator turns the global switch on in Settings. On a server you do not own, false is
        accepted and true answers 403: the waiting is spent on the owner's other traffic.

        Wire protocols (#192) are not editable (#239): they are what the engine's own probe
        answered, so there is no parameter to pin them and a PATCH naming `protocols` answers 422
        rather than silently doing nothing. get_server reports the probed set, and an empty list
        means nobody has asked this engine yet — it is unknown, not "OpenAI-only". The one way to
        change the answer is to ask the engine again: POST /admin/api/v1/servers/{id}/refresh,
        which has no MCP tool and also re-fingerprints the engine family and re-reads every
        model's context length and capabilities. Routing still sends an unprobed server OpenAI /v1
        traffic, since that is the surface discovery validated.

        Stream upstream (#434): stream_to_upstream="on" asks this engine to stream an answer the
        caller did not ask to stream, and the router reassembles that stream into the one body the
        caller expects; "off" asks for the body directly, as before; "default" leaves the decision to
        the engine family's statement, which is off for a family no probe has measured. The caller
        cannot tell which happened — `#159`'s rule — and the row's answer reports the verdict in
        effect and the sentence naming whose it was (`stream_to_upstream_effective`,
        `stream_to_upstream_reason`). On a server you do not own, "off" is accepted and anything that
        would turn the lever on answers 403: it changes how that owner's engine is asked.

        Display name (#207): display_name sets a free-text label shown in the UI and analytics
        ("Studio Mac"). It is never an id, never unique, and never slug-checked — clients keep
        addressing this server as `<name>/<model>`, so relabelling breaks nothing. Pass "" to
        clear it back to no label; omit it to leave the label alone.
        """
        # #434: the three positions arrive as words, because a boolean cannot say "hand it back". An
        # omitted one is filtered out by the client's None rule, which is the REST meaning of "unchanged".
        stream_value: bool | str | None = None
        if stream_to_upstream == "on":
            stream_value = True
        elif stream_to_upstream == "off":
            stream_value = False
        elif stream_to_upstream is not None:
            stream_value = stream_to_upstream
        return await client.update_server(
            server_id, name=name, display_name=display_name, engine_url=engine_url,
            max_concurrent=max_concurrent,
            node_type=node_type, share_scope=share_scope, enabled=enabled,
            model_access_mode=model_access_mode, model_selection=model_selection,
            single_model_mode=single_model_mode, allow_nested_router=allow_nested_router,
            residency_enabled=residency_enabled, stream_to_upstream=stream_value,
            share_windows=share_windows,
        )

    @tool()
    async def enable_server(server_id: int) -> dict[str, Any]:
        """Re-enable a disabled server so it becomes routable again.

        Only the server's owner may call this (#194). An admin running the fleet may disable,
        un-share, revoke or delete someone else's server, but enabling it spends that owner's
        resources on a decision they were not part of, so it answers 403.

        Also refused 409 while `allow_private_engine_urls` is off and the server is `direct` with an
        `engine_url` that resolves to a private or loopback address (#277): that switch stopped the
        row, so it returns when the switch returns and this call cannot bring it back meanwhile.
        Lift the switch in Settings, or re-point `engine_url` outside the private tier.
        """
        return await client.enable_server(server_id)

    @tool()
    async def disable_server(server_id: int) -> dict[str, Any]:
        """Take a server out of rotation without deleting it (queued callers are released).

        Allowed on a server you do not own (#194): stopping a foreign server protects the
        cluster. The owner is the only one who can put it back.

        Reaching the row is owner-or-admin: another account's server answers `404` to a normal account,
        as an unknown id does, and a tombstone `410`. A disable that lands on a foreign machine is
        recorded as a server edit so its owner can read who did it and when (#243 D).
        """
        return await client.disable_server(server_id)

    @tool()
    async def revoke_server(server_id: int) -> dict[str, Any]:
        """Invalidate a tunnel server's current token and drop its agent connection.

        **Owner-or-admin, and deliberately an administrator's lever** (#243 A): this creates nothing — it
        clears the stored hash and closes the live socket now rather than at the next handshake — so
        cutting off a misbehaving machine needs no negotiation with its owner, and the act is recorded and
        announced to them. The mirror tool, `regenerate_token`, is owner-only for the opposite reason.
        A row you cannot see is `404`, a tombstone `410`, and a direct server has no token to revoke.
        """
        return await client.revoke_server(server_id)

    @tool()
    async def regenerate_token(server_id: int) -> dict[str, Any]:
        """Mint a fresh tunnel token + docker_command (shown once); invalidates the old one.

        The old token stops authenticating and the live agent socket is closed immediately, so the
        inference host must be re-run with the returned command: this is the repair path when a secret is
        lost, not a read.

        **Owner only — not an administrator's lever** (#243 A). Minting invalidates the credential the
        owner's agent holds, drops their running connection, and hands a command for *their* machine to
        whoever called, which is why `revoke_server` stays open to an admin and this does not. Refusals:
        `403` for a non-owner, `400` for a direct server (it has no token), `404` for a row the caller
        cannot see, `410` for a tombstone, and `403` for the owner while their own account is deactivated
        (#292: a suspended account may not issue a new way to run work).
        """
        return await client.regenerate_token(server_id)

    @tool()
    async def delete_server(server_id: int) -> dict[str, Any]:
        """Soft-delete (tombstone) a server; metrics and request attribution are preserved.

        Owner-or-admin, and a foreign id answers `404` as an unknown one does. Re-deleting an
        already-deleted server is `204` again, so a retry is harmless, while `update_server` and the
        action routes answer `410` against the same id. Deleting somebody else's machine is the one
        foreign action its owner cannot see coming and cannot undo — the tunnel token and engine key are
        wiped, its models, share grants and pins dropped, and its agent socket closed at once — so it is
        recorded and announced (#243 D).
        """
        await client.delete_server(server_id)
        return {"deleted": True, "server_id": server_id}

    @tool()
    async def connect_instructions(server_id: int) -> dict[str, Any]:
        """How to connect this server's agent, without rotating its token (non-destructive).

        The read an agent reaches for when the original secret is gone: the command comes back with
        `<PASTE_TUNNEL_TOKEN_FROM_CREATE>` in place of the token rather than silently minting a new one.
        **Owner-or-admin** (`404` for a row you cannot see, `410` for a tombstone); a direct server
        reports `needs_agent: false` and a null command, because the router dials it.
        """
        return await client.connect_instructions(server_id)

    @tool()
    async def list_models(
        capabilities: str | None = None,
        protocol: str | None = None,
        window: str | None = None,
    ) -> list[dict[str, Any]]:
        """Concrete models routable from the servers this token manages, with exact ids.

        Each row reports what the engine said (`capabilities`), what the operator declared
        (`declared_capabilities`), what one wire was observed to do (`protocol_capabilities`), and
        the map routing would act on (`effective_capabilities`) — plus its context window and speed.

        Capabilities (#64): pass `capabilities` as a comma-separated list of flags (tools, vision,
        audio, embedding, reasoning, structured_output) to keep only models that *say* they can do
        all of them. A capability nobody reported is not a `false`, but it is not `true` either, so a
        silent engine's models (oMLX publishes none) only appear once their owner declares the tag —
        which is why an empty result means "nobody has said", not "impossible". Routing is looser:
        it still tries an unknown candidate, last.

        Protocol (#192): `protocol` = "openai" or "anthropic" evaluates the search on that door and
        returns only servers speaking it. The Messages door always answers `embedding: false`, since
        that API has no embeddings endpoint, so searching embeddings on it finds nothing whatever an
        engine claims.

        `window` is the speed look-back: 1h / 24h / 7d / 30d, or a number of hours.
        """
        return await client.list_models(capabilities=capabilities, protocol=protocol, window=window)

    @tool()
    async def model_capacity(model: str | None = None) -> Any:
        """How much concurrency a model can back: live servers offering it x their max_concurrent.

        Omit `model` for every model at once; pass a bare engine model id for one model's total
        capacity and the servers contributing it. Disabled/offline servers and tombstoned models are
        excluded, so the number reflects what is actually serveable right now. `capacity` is `null`
        when any contributing server runs with no limit (`max_concurrent: 0`, #697) — the sum has no
        answer then, and `servers` names the machine whose 0 caused it.

        **Scoping matches the model catalog:** an administrator is answered every server, a normal
        account only its own — so a capacity figure that looks too small may simply be a machine somebody
        else runs, and `servers` is what tells you whether you are being scoped or genuinely full. A model
        no live server offers answers `404`.
        """
        return await client.model_capacity(model)

    @tool()
    async def list_model_costs(include_tombstoned: bool = False) -> list[dict[str, Any]]:
        """Every priceable (server, model) row and the price on it, in USD per million tokens.

        One row per pair (#243): the same engine-reported id on two machines is two rows and they are
        priced separately, which is why a price set on a cheap quantisation does not follow the full
        weights next door. `id` is what the write routes address; the `set_model_cost` and
        `clear_model_cost` tools here take `server_id` + `model` instead, so you never need the integer.

        **What a price does.** `cost_in_per_mtok` and `cost_out_per_mtok` are what a virtual strategy's
        cost tie-breaker sums when several candidates could serve the request, so an unpriced row
        contributes zero and never loses on cost. `cost_cached_in_per_mtok` (#162) is the discounted
        price of *cached* prompt tokens: the base in-price bills the whole prompt, cached tokens bill at
        this instead, so the uncached premium is `in − cached`. It feeds cost metadata on the served
        request rather than the tie-breaker, because a discount is not a summand.

        **What you see depends on who you are** (#243, #206). An administrator lists every row in the
        fleet — knowing which models are unpriced is fleet cost reporting — while the right to *write*
        one stays the server's owner alone. A normal account is answered its own servers' rows. A server
        merely shared with you contributes no rows at all: sharing is routing, not administration, so a
        model you were told to price may simply not be in this list, and that is the answer, not a
        search failure. Unpriced rows report `null`, not `0` — the two mean different things. Each row
        also says whose it is in `owned_by_caller` (#435), which is false exactly on the rows an
        administrator is reading but may not price.

        `include_tombstoned=true` is the audit query: it adds rows whose model stopped being advertised
        (#88) or whose server was deleted, naming which half is gone in `deleted_at` /
        `server_deleted_at`. Those rows cannot be priced — the writes refuse them `410` (#229).
        """
        return await client.list_model_costs(include_tombstoned)

    @tool()
    async def set_model_cost(
        server_id: int,
        model: str,
        cost_in_per_mtok: float | None = None,
        cost_out_per_mtok: float | None = None,
        cost_cached_in_per_mtok: float | None = None,
    ) -> dict[str, Any]:
        """Price one (server, model) row per million tokens — **the server's owner only** (#243).

        `model` is the **bare engine id** as the engine reports it (the `model_id` field of
        `list_models`), not `<server>/<model>`; the pair is resolved to the row id for you. Pass
        `server_id` from `list_servers`.

        Partial like the REST route: only the fields you name change, and an omitted field keeps its
        stored value. Two traps worth naming:

        * **`0.0` is a price, not "unset".** It means free, and it is stored. Clearing prices takes
          `clear_model_cost` — that DELETE route is the only way to unprice anything, because a null on
          a partial update would mean "leave it alone" and could not mean both.
        * **An administrator has no pricing rights on a machine they do not own.** The refusal is `403`
          carrying the rule — *only the server's owner may price a model on it* — and it is not a
          permission to be worked around: a price decides what a routed request is charged and how that
          row is ranked, so it spends the owner's money. Ask the owner. Anyone who is neither the owner
          nor an admin gets `404` ("not yours, not here"), which is how this API hides an object that is
          not theirs. A row that exists but can no longer route answers `410` (#229).

        Prices survive health checks and forced re-probes: discovery never touches the columns.
        """
        return await client.set_model_cost(
            server_id, model,
            cost_in_per_mtok=cost_in_per_mtok, cost_out_per_mtok=cost_out_per_mtok,
            cost_cached_in_per_mtok=cost_cached_in_per_mtok,
        )

    @tool()
    async def clear_model_cost(server_id: int, model: str) -> dict[str, Any]:
        """Unprice one (server, model) row: in, cached-in and out all back to null.

        The API's only way to remove a price (#229), which is why it is a tool and not a value on
        `set_model_cost`. Idempotent — an already unpriced row answers with three nulls rather than an
        error. Same rights and refusals as pricing: the server's owner writes, an administrator writing
        a foreign row gets `403` with the rule, anyone else `404`, and a dead row `410` (#243, #229).

        Unpriced means "no opinion", not "free": such a row contributes zero to the cost tie-breaker and
        therefore never loses on cost, so unpricing a model is a routing change, not a bookkeeping one.
        """
        return await client.clear_model_cost(server_id, model)

    @tool()
    async def list_param_fields() -> list[dict[str, Any]]:
        """The knobs `set_model_params` may carry, with their kinds and guard ranges (#152).

        One entry per known sampling knob: `key`, `label`, `kind` (`int` / `float` / `text`), `min`,
        `max` and the page form's `hint`. Nine today — `max_tokens`, `temperature`, `top_p`, `top_k`,
        `min_p`, `repetition_penalty`, `presence_penalty`, `frequency_penalty`, `reasoning_effort` — in
        form order, and `min`/`max` serialize as floats, so `max_tokens`' minimum reads as `1.0`.

        Read this before building a blob, because the two failure shapes are different and both arrive as
        `400`: a **key** nobody knows is not a rejection at all (unknown keys pass through as free-form
        engine fields), while a known key outside its range is. The ranges are typo guards, not
        engine-strict limits — an engine may reject a value this contract accepted. The route does not
        advertise the blob-wide rules: a stored blob may not name a request field, and is capped at 8192
        characters of serialized JSON.
        """
        return await client.list_param_fields()

    @tool()
    async def list_model_params() -> list[dict[str, Any]]:
        """Every model row this token may edit, and the generation defaults stored on it (#150).

        Rows are `id`, `server_id`, `model` (the bare engine id), `params`, and `owned_by_caller` (#435),
        ordered by server name then model. **Scope is ownership** (#141, #206): a normal account is
        answered its own servers' rows, an administrator every server's, and a server merely *shared* with
        you contributes nothing. That flag is where the two halves of the admin listing differ: true is a
        row you own, false is somebody else's machine you may edit because you are an admin, and a write
        landing on a false row is recorded on it and announced to its owner (#243 D). Rows on a disabled
        or currently unreachable server are included — this is an editing surface, so only deletion hides a
        row, unlike `model_capacity`, which counts live servers only. Tombstoned models and deleted servers
        are excluded.

        A row with no defaults reports `params: {}`, which is the same shape a row you just cleared
        reports: "never set" and "cleared" are indistinguishable here, and routing treats them alike.
        """
        return await client.list_model_params()

    @tool()
    async def get_model_params(server_id: int, model: str) -> dict[str, Any]:
        """One model row's stored generation defaults — read before you write.

        `set_model_params` **replaces** the whole blob, so this is the call that makes "add one knob" a
        correct operation rather than a silent deletion of the others.

        `model` is the bare engine id, not `<server>/<model>`. There is no REST route that addresses one
        params row, so this reads the documented listing and selects your row from it; a row you cannot
        see fails with the sentence naming why (deleted model, deleted server, or a server merely shared
        with you, #206) rather than a code you have to interpret.
        """
        return await client.get_model_params(server_id, model)

    @tool()
    async def set_model_params(server_id: int, model: str, params: dict[str, Any]) -> dict[str, Any]:
        """Set a model's generation defaults — **owner-or-admin** (#150).

        These are the values the proxy injects into a chat / completions / responses body only where the
        **request left the field unset** — a caller who names `temperature` keeps their own, always. The
        blob is free-form, so an engine extra the router has never heard of is accepted, and discovery
        never touches the column: a default survives health checks and forced re-probes.

        Five things to get right, because the route is strict in places and permissive in others:

        * **`model` is a concrete model, not a virtual model's name (#150).** These defaults live on
          the model's row. A virtual model may carry its own defaults set through
          `create_virtual_profile` / `update_virtual_profile`; when a request goes through a virtual model,
          values merge field by field as **request > profile > answering model row** (#992), so a
          profile default overrides this row for the fields it names.

        * **The blob replaces; it does not merge.** Call `get_model_params` first and send the whole set
          you want. `params: {}` clears every default (it stores an empty object, which is what the
          route's own null clears to) — which is why `params` here is required with no default: an
          argument you forgot to fill in must be a schema error, never a silent clear.
        * **A request field may never be a stored default.** `model`, `messages`, `input`, `prompt`,
          `stream`, `previous_response_id` define *what* a request asks for; naming one is refused.
        * **A rejected blob is `400`, not `422`**, with the reason in `detail`, and it writes nothing.
          The serialized blob is capped at 8192 characters.
        * **Rights:** you own the server, or you are an admin. A row you may not touch answers `404`
          ("not yours, not here"), which is how this API hides objects that are not theirs — the same
          answer you get for a deleted model, a deleted server, or a model on a server merely *shared*
          with you (#206: sharing is routing, not administration, so a grantee edits none of its rows).

        **Read `owned_by_caller` on the row before you write it** (#435). It is false exactly when the
        server hosting that model belongs to another account and you are reaching it as an administrator.
        An accepted write by a non-owner is recorded in that server's edit history and announced to its
        owner (#243 D), naming the model and every value that moved — so a row flagged false is one to
        mention to your operator **before** the write, not to apologise for afterwards. A row you own
        answers true and notifies nobody.
        """
        return await client.set_model_params(server_id, model, params)

    @tool()
    async def copy_model_params(server_id: int, model: str,
                               source_server_id: int, source_model: str) -> dict[str, Any]:
        """Copy one model's generation defaults onto another — both rows must be yours to edit (#150).

        Cross-server copies are fine, which is what makes this the "same defaults as the working model"
        tool. The stored text is copied **verbatim without re-validation**, so a legacy blob crosses as
        its source holds it, and copying from a row that stores nothing clears the target's defaults —
        the source is a state, not a set of fields.

        Both addresses are resolved here, so the call names two models rather than two row ids. Copying
        a row onto itself is `400`; a source you cannot see is `404` rather than `403`, for the same
        reason a target you cannot touch is. The same rule as `set_model_params` applies to the answer's
        `owned_by_caller`: false means the target is somebody else's model and the write is announced to
        its owner (#243 D), whichever machine the defaults came from.
        """
        return await client.copy_model_params(server_id, model, source_server_id, source_model)

    @tool()
    async def apply_model_params_to_server(server_id: int, model: str) -> dict[str, Any]:
        """Write one row's defaults into **every other model row on that server** — one call, whole machine.

        The fleet-wide "same engine, same defaults" shortcut, and the widest thing a generation-default
        tool does: one call overwrites the defaults of every model a machine hosts, including ones the
        server's availability mode currently blocks (only tombstoned rows are skipped). Because the text
        is written as it stands, applying from a row that **stores nothing clears the defaults of every
        other model on the server** — which is a real outage for tuned fleets, not a no-op.

        So check the source first (`get_model_params`) and read the answer rather than trusting the call:
        it reports `{model, server_id, updated}`, and `updated: 0` means this was the server's only row.
        The row you resolved carries `owned_by_caller` (#435): false means this is somebody else's machine
        and you are acting on it as an administrator, which overwrites every model's defaults on it at
        once, records one line naming the models that actually moved, and is announced to its owner (#243
        D). Say that to your operator before making the call.

        **Rights: owner-or-admin.** A row on a machine you do not own answers `404` to a normal account —
        the same "not yours, not here" the servers surface gives — so a `404` here means either the row is
        gone or it is not yours, and this read is not the place to find out which.
        """
        return await client.apply_model_params_to_server(server_id, model)

    @tool()
    async def list_client_keys(deleted: str = "active") -> list[dict[str, Any]]:
        """The client keys (`sk-lr-…`) this token's account owns — all of them for an admin.

        **No secret is here, and none can be added.** `key_prefix` is the only fragment the API ever
        exposes: enough to recognise a key a client is holding, never enough to use one. So this is the
        call that answers "is that key still live?" without a re-mint, and the answer to "what keys are
        out there?" is a list of prefixes and dates, not credentials.

        Each row carries `id`, `name`, `key_prefix`, `priority`, `privacy_mode`, `created_at`,
        `revoked_at` and `last_used_at`. Two of those are worth reading deliberately:

        * **`last_used_at: null` means the key has never authenticated a `/v1` request.** It is derived
          from the newest request-log row rather than a stored column, so nothing is written on the hot
          request path, and a null is how an orphaned credential announces itself.
        * **Revoked keys stay listed** with `revoked_at` stamped rather than disappearing: the point of
          this list is auditing what is still live, and request history keeps its attribution.

        `deleted` is `active` | `deleted` | `all`. The tool defaults to `active`; the REST route it
        calls defaults to `all`, so `curl` on the same URL returns a superset — pass `deleted="all"` to
        compare like for like. Scope: a normal account is answered its **own** keys, an administrator
        every account's.
        """
        return await client.list_client_keys(deleted)

    @tool()
    async def create_client_key(name: str, priority: str = "medium",
                                privacy_mode: bool = False) -> dict[str, Any]:
        """Mint a client key for the OpenAI-compatible `/v1` proxy — **`key` is shown once, ever**.

        Capture the `key` field from this response and put it where the client needs it. It is stored as
        SHA-256, so **it cannot be re-read**: `list_client_keys` gives you a prefix, `client_key_snippets`
        references the key without printing it, and a lost key is revoked and replaced, never recovered.
        That is the whole contract, and it is why the response says "re-mint to replace" rather than
        offering a lookup.

        The key belongs to the account this credential belongs to — a normal account mints a key for
        itself, and an admin's mint lands on the admin's own account, not somebody else's. Which servers
        and virtual models it may reach is decided per request, from what that account owns or has been
        shared (#206). A deactivated account is refused `403` (#292): its existing keys already refuse
        inference, so minting one would only hand out a credential that cannot work.

        **`priority` is a queue tier, not a politeness setting** (`low` | `medium` | `high`). A request's
        `x-priority` header orders it **inside** the tier its credential carries and can never lift it
        above that tier (#402), which is why the two halves make nine dispatch levels; the lower tier
        goes first when a server's slots are saturated, and a higher tier never preempts a request
        already running. `anonymous` — the fourth member of the enum — is refused here with `422`: it is
        the tier a request with **no** credential queues on (#208), so minting it onto a key would buy
        that key the keyless queue position its credential exists to avoid.

        **`privacy_mode=true`** confines the key to servers its own owner runs, so a prompt sent on it
        never crosses to somebody else's hardware. Both values are chosen at creation: there is no
        update route for either, so a mistake is a new key.

        **Revoke what you mint.** A throwaway key for a load test or a repro is finished when the run is,
        and leaving it alive is how a runaway client loop spends somebody's fleet: #338's 140,742 ledger
        rows in one hour were minted by a throwaway key and left answering refusals for an hour. Call
        `revoke_client_key` when you are done, and say so in your report.
        """
        return await client.create_client_key(name, priority=priority, privacy_mode=privacy_mode)

    @tool()
    async def client_key_snippets(key_id: int, base_url: str | None = None,
                                  model: str | None = None, include_params: bool = False,
                                  include_models: bool = False) -> dict[str, Any]:
        """Ready-to-paste client configs for one key (#123) — OpenCode, Codex CLI, Claude Code,
        Open WebUI, and a generic OpenAI-compatible block.

        Read-only, and safe to call after the reveal: every snippet references the key only through
        `BUNCHA_AI_API_KEY`, so this works whenever you can see the key's `id`, and it never prints a
        secret. A **revoked** key still renders its snippets with `revoked: true` — they will not
        authenticate, and the flag is how you tell an old config from a working one. The answer is
        `{key_id, key_name, key_prefix, revoked, base_url, tools}`, where `tools` is
        `[{id, label, note, snippet}]`.

        Four query knobs, sent to the route only when you name them:

        * `base_url` replaces the base clients call `/v1` on, within the host pin #450 puts on it: the
          host it names has to be the one this router would print anyway — its `public_url` setting,
          then this request's own host, then a localhost fallback. Changing the scheme or the path is
          accepted (that is a TLS-terminating proxy or a mounted subpath); naming a *different*
          machine is `422`, because these snippets are pasted with a key in them and this route does
          not vouch for a host it does not serve. Point clients elsewhere by setting `public_url`.
          A value that is not an absolute http(s) URL is `422` as well, never used as typed, and its
          path carries no whitespace, quote or shell character (#952): Claude Code prints this base as
          `export ANTHROPIC_BASE_URL=<base>` with no quotes, so `$(…)` in a path is an argument the
          reader executes rather than a URL.
        * `model` bakes a concrete `<server>/<model>` id in instead of the `MODEL_ID` placeholder, held
          to a plain-id grammar — letters, digits and `. _ : / @ + -`, spaces allowed, at most 256
          characters (`422` otherwise). The cards put the model inside a double-quoted line, so a quote
          in it ends the quoting context and the paste runs whatever follows (#952). An id merely
          unknown to the catalog is still baked, which is #123's contract.
        * `include_params` embeds that model's pinned generation defaults (#150) in the three renderings
          that carry per-model options: OpenCode's `models.<id>.options`, Codex's two keys it
          understands (the rest as a comment), and the generic curl body.
        * `include_models` writes **every id this key can address** into OpenCode's `models` block
          (#350). This is the one that saves an agent the hand-written provider block: OpenCode
          discovers nothing for a custom OpenAI-compatible provider, so that block is the only thing its
          picker can offer, and the flags in it are the router's own capability verdict (#64).

        `model` and `include_params` need a **qualified, live id this key may route to**. A bare model
        id or a virtual model id renders plain snippets with no note that nothing was injected, so
        check the output rather than assuming your pins landed. The catalog and pins resolve from the
        **key's** row, not the caller's, so an admin looking at somebody else's key sees what *that key*
        can route to (#350). A key that is not yours is `404` to a normal account.
        """
        return await client.client_key_snippets(
            key_id, base_url=base_url, model=model,
            include_params=include_params, include_models=include_models,
        )

    @tool()
    async def revoke_client_key(key_id: int) -> None:
        """Revoke a client key so it stops authenticating against `/v1` — and mean it in the same turn.

        Takes effect on the next call: the route flushes the router's key cache, so this is not "will
        expire out of the lookup cache shortly". **This is the only way to retire a key**, which is why
        it sits beside `create_client_key` rather than behind a human's reminder — #338 measured what a
        live throwaway key costs (140,742 refusal rows in one hour), and the whole load-test discipline
        of "revoke it when the run is over" was unreachable from the tool surface until #430.

        A revocation, not a deletion: the row survives with `revoked_at` stamped, so the request history
        attributed to that key keeps its attribution and the key stays visible in `list_client_keys`.
        Re-running the revoke is a no-op (`204` again, no body).

        Rights: owner-or-admin. Someone else's key answers `404` to a normal account, exactly as an
        unknown id does — this API hides objects that are not yours rather than telling you they exist.
        An administrator revoking another account's key is a legitimate act (cutting off a runaway
        client is the point) and should be reported, because the account notices when its credential
        stops working.
        """
        return await client.revoke_client_key(key_id)

    @tool()
    async def list_admin_tokens() -> list[dict[str, Any]]:
        """The admin API tokens (`Authorization: Bearer …`) this credential can see — **metadata, never a secret**.

        Rows carry `id`, `name`, `owner_id` / `owner_username`, `created_at`, `last_used_at`,
        `created_by` / `created_by_username`, `expires_at` and `expired`. Nothing in the set can be
        replayed, because the router stores only a SHA-256 hash and the plaintext exists for one response
        after the mint. `last_used_at: null` means the token has never authenticated a call — the tell of
        an orphaned credential, and the reason to read this list before revoking anything from it.

        **Scope (#822, so you know what a missing row means):** an ordinary account is answered its
        **own** tokens; an administrator is answered **every account's**, each row naming its owner, which
        is what makes somebody else's leaked credential visible and stoppable. Expired rows stay listed
        with `expired: true` rather than vanishing, because a stale credential somebody is still trying to
        use is the interesting one. A token that is not yours is not hidden from an administrator here —
        `404` is the answer on the *revoke* route, where ownership is what is being asserted.

        A deactivated account may still read its own list (#356: the levers that *reduce* exposure stay
        open). Only a missing or expired credential is refused, with `401`.
        """
        return await client.list_admin_tokens()

    @tool()
    async def create_admin_token(name: str, expires_in_days: int) -> dict[str, Any]:
        """Mint an admin API token for **this credential's own account** — `token` is shown once, ever.

        Capture the `token` field the moment it arrives: it is stored as SHA-256, so it can never be read
        back, `list_admin_tokens` gives metadata from here on, and a lost token is revoked and replaced
        rather than recovered. This is the credential an agent or script calls the admin API with, so it
        is the one mint with the widest reach — a client key (`create_client_key`) is the narrower tool and
        usually the one you actually want.

        **Two rules are enforced here, not left to you (#431's ruling):**

        * **`expires_in_days` is required, and 30 is the maximum.** The floor lives in this tool rather
          than in the route on purpose: REST lets a human mint a token with no expiry, because that
          behaviour is somebody's script's contract, but an agent-facing credential is scoped and
          time-boxed by this project's own operator rule, and nothing minted through MCP may outlive its
          job indefinitely. Asking for more than 30 days, or omitting the figure, **refuses and mints
          nothing** — re-mint later rather than carrying a permanent credential, or have a human mint the
          long-lived one over REST.
        * **There is no way to mint for another account.** No `user_id` parameter exists, and none is
          sent. REST still accepts the field and answers `403` with the rule's sentence
          ("Tokens are minted for the caller only … an admin never holds a credential that speaks as
          another account", #822); here the question cannot be phrased. The operator pattern is the
          replacement shape: the operator account mints its own time-boxed token and hands it over out of
          band.

        What the route still decides reaches you **verbatim, rule sentence included**: a deactivated
        account is refused `403` (#292 — a suspended account may not issue a new way to run work), and an
        empty or 80-character-exceeding `name` is `422`.

        **Revoke what you mint.** `revoke_admin_token` takes the id from the response or from
        `list_admin_tokens`, and the cut is immediate. A minted-and-forgotten admin token is a live
        operator credential on somebody's router.
        """
        return await client.create_admin_token(name, expires_in_days=expires_in_days)

    @tool()
    async def revoke_admin_token(token_id: int) -> None:
        """Delete an admin API token so it stops authenticating immediately (204, no body).

        The router looks the hash up per request — there is no credential cache on this path — so the cut
        lands on the token's very next call, not after a TTL. **This includes the token you are calling
        with**: revoking your own credential locks you out mid-task, so revoke what you minted for a job
        and read `list_admin_tokens` first if you are not certain which id that was.

        **Rights: owner-or-admin.** Someone else's token answers `404` to a normal account, exactly as an
        unknown id does — this API hides objects that are not yours rather than confirming they exist —
        while an administrator sees every account's ids in the list and may cut any of them, which is the
        containment half of #822: visibility without a credential that speaks as another account.
        Re-running the revoke is a harmless `204`. A revocation is not an undo: request history keeps its
        attribution to the retired token.
        """
        return await client.revoke_admin_token(token_id)

    @tool()
    async def list_virtual_profiles() -> list[dict[str, Any]]:
        """The virtual-model pools this token's account may use — its own first, then shared ones.

        A profile is an **ordered pool of concrete model ids plus a strategy**, addressed by clients as
        `<owner>/<name>` (the `public_id` field). Routing reads these rows on every request, so an edit is
        live on the next call rather than after a restart — which also means a bad edit is live on the next
        call.

        Read the two identifiers together: `id` is what `get_virtual_profile`,
        `update_virtual_profile` and `delete_virtual_profile` take; `public_id` is what a client sends to
        `/v1`. They are not interchangeable, and the public one is the only thing visible in someone's
        client config.

        **This read has no admin branch, and that asymmetry is the thing most likely to confuse you.** An
        administrator is answered its own profiles and those shared to it, exactly like any other account:
        another account's unshared pool is **not in this list**, and `get_virtual_profile` on its id answers
        `404` — yet `update_virtual_profile` / `delete_virtual_profile` on that same id are legitimate
        administrator acts and go through. So a pool you were told about may be genuinely un-listable here;
        if you hold the id, write to it, and say what you changed.

        Each row is `id`, `name`, `public_id`, `strategy`, `entries` (in pool order), `params`,
        `owner`, `share_scope`. Tombstoned pools are listed to nobody. `params` are the profile's
        generation defaults, merged field by field as request > profile > answering model row (#992).
        """
        return await client.list_virtual_profiles()

    @tool()
    async def get_virtual_profile(profile_id: int) -> dict[str, Any]:
        """One pool by id, for a caller who may **use** it — owner, named grantee, or anyone when shared.

        The check is the same accessibility test routing applies, so this read covers exactly the accounts
        that could send `<owner>/<name>` to `/v1`: `share_scope: all` makes a pool visible to every account,
        `specific` only to its grantees, `owner` to its owner alone. Unknown id, no claim, or a tombstoned
        pool: `404`.

        That 404 is not the whole truth and is worth naming: an administrator who cannot *read* a pool may
        still edit or delete it by id (the write routes answer `403` to a non-admin stranger rather than
        `404`). So `404` here means "you may not use this", not "this does not exist" and not "you cannot
        change it".
        """
        return await client.get_virtual_profile(profile_id)

    @tool()
    async def create_virtual_profile(
        name: str,
        entries: list[str],
        strategy: str = "any",
        share_scope: str = "owner",
        share_user_ids: list[int] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a virtual pool — owned by the account holding this credential, and nobody else's.

        Clients will address it as `<your-username>/<name>`, so pick `name` as a slug `[A-Za-z0-9_.-]`
        you intend to keep: it is unique only inside your own **active** pools (another account may have
        the same name, and a deleted pool releases its name for reuse), and `update_virtual_profile`
        cannot rename it. A name you already hold answers `409`.

        **`strategy` decides how the pool is served**, and it is a routing decision, not a label:

        * `any` — least-loaded candidate first, warm ones ahead of cold.
        * `preferred_order` — pool order *is* the ranking: your order is the fleet's preference
          order. (The legacy spelling `best` is accepted on write as a temporary alias.)
        * `fastest` — highest observed tokens-per-second, warm first.
        * `custom` — pool order.

        Pool order matters under `preferred_order` and `custom`, and prices break ties on `any` and `fastest`
        (#243), so `set_model_cost` on the members changes which one a pool picks. One override to expect
        rather than debug: when a server has a fresh last-used-model signal for that pool, that model is
        offered **ahead of** the pool's first entry, because it is known resident (#82).

        **`entries` are not checked against anything.** They may be bare engine ids or
        `<server>/<model>`; an id nothing hosts, or one the owning account cannot route, is accepted and
        simply never wins a request. A typo creates a live pool that quietly does not serve, so read the
        answer's `entries` back and treat "the pool's first entry answers nothing" as your typo rather
        than as the router's problem.

        `share_scope` mirrors servers: `owner` (nobody else), `all` (every account), or `specific` with
        `share_user_ids` — a grant list naming an unknown, deactivated or deleted account is refused `422`
        **before the row is written**, so a rejected create leaves nothing behind. A deactivated account is
        refused `403` (#292): a pool is something routing reads on every request.

        **`params` are optional generation defaults for requests through this profile** (#992), using the
        same rules as `set_model_params`: a JSON object of top-level fields, known sampling knobs typed
        and range-guarded, no request-defining keys (`model`, `messages`, `input`, `prompt`, `stream`,
        `previous_response_id`), finite numbers, at most 8192 serialized characters. A request merges
        **request > profile > answering model row**, field by field, on the OpenAI-shaped doors only
        (chat/completions/responses/compact — not Anthropic `/v1/messages`, embeddings, images, audio,
        moderation or realtime). A rejected blob answers `400` with the reason.
        """
        return await client.create_virtual_profile(
            name, entries, strategy=strategy, share_scope=share_scope,
            share_user_ids=share_user_ids, params=params,
        )

    @tool()
    async def update_virtual_profile(
        profile_id: int,
        strategy: str | None = None,
        entries: list[str] | None = None,
        share_scope: str | None = None,
        share_user_ids: list[int] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Edit a pool's strategy, members, or sharing — **owner or administrator**, partial.

        **There is no rename.** `name` is not on this route, so renaming means create-new-then-delete, and
        every client still sending the old `<owner>/<name>` breaks at that moment. Say so before you do it.

        **`entries` replaces the whole pool**, keeping the order you send — the pool *is* the candidate
        list, so adding one model is `get_virtual_profile` first, then the full list you want. The same
        applies to `share_user_ids`: it replaces the grant set, and `params` replaces the whole defaults
        blob (`params={}` clears it; omitted leaves it alone). Omitted fields stay exactly as they are, and
        a call naming nothing is refused locally rather than answered with a 200 that changed nothing.
        `params` follows the same validation as `set_model_params`, and a request through the profile
        merges **request > profile > answering model row**, field by field (#992).

        The refusals differ by who you are, which is the opposite of how the reads behave:

        * unknown id → `404`;
        * somebody else's pool, you are not an admin → **`403`** ("not your profile"), not a `404`;
        * a deleted pool → `410`: a tombstone is immutable (#168), and only `delete_virtual_profile` is
          idempotent against one.

        Unlike a foreign **server**, a profile carries no reduce-only rule for an administrator (#141 and
        #243 govern servers): whoever may edit may set any scope, including widening sharing to every
        account. If you are an admin doing that on somebody else's pool, tell its owner — you are changing
        whose prompts land on whose hardware. Grant lists are validated against live accounts before
        anything is written, so a `422` leaves both the fields and the previous grants untouched.
        """
        return await client.update_virtual_profile(
            profile_id, strategy=strategy, entries=entries,
            share_scope=share_scope, share_user_ids=share_user_ids, params=params,
        )

    @tool()
    async def delete_virtual_profile(profile_id: int) -> None:
        """Tombstone a pool: it stops routing at once, and the row, the name and the history survive.

        **The effect is immediate for other people.** `<owner>/<name>` stops resolving on the next request
        — for its grantees and for accounts it was shared to under `share_scope: all`, not just for you —
        so deleting a pool you shared is a change somebody else's client config stops working on. Owner or
        administrator; a stranger's pool is `403`.

        A tombstone rather than a deletion: `deleted_at` is stamped, the grant rows are wiped, the entries
        are kept so the pool reads recognisably in the history, and the `(owner, name)` slot is released so
        the name can be created again (#168). Idempotent — re-deleting answers `204` again, where an edit
        of the same id answers `410`. If the intent was "stop using this pool" rather than "destroy it",
        an empty `entries` list via `update_virtual_profile` does that reversibly.
        """
        return await client.delete_virtual_profile(profile_id)

    # ---- peer federation (#1177 stage 1, through MCP by #1201) ---------------------------

    @tool()
    async def list_peers() -> list[dict[str, Any]]:
        """The routers this account has federated with: `invited`, `pending`, `active`, `paused`.

        Each row answers what you asked for (`handle`, `base_url`, `display_name`, `state`) and what
        the other side **proved** (`remote_instance_id`, `remote_public_key`,
        `remote_key_fingerprint`, `verified_at`), plus `peering_code_present`,
        `peering_code_expires_at`, `remote_code_present`, `challenge_pending` and `last_error`.

        **No peering code appears here and none can be added.** Ours is kept as a SHA-256 and theirs
        encrypted-but-never-echoed, so this is the call that answers "is a code live, and until when?"
        while the value itself exists only in `create_peer`'s and `rotate_peer_code`'s responses. A lost
        code is rotated, never recovered.

        `remote_key_fingerprint` is derived from the stored key on every read, so it cannot drift from
        it; `verified_at` is what separates a proved identity from an asserted one. A peer still in
        `invited` routes nothing — the server row its catalog lives in is created by the handshake
        (#1177 part 3), not by the invite. Tombstoned peers are listed to nobody.
        """
        return await client.list_peers()

    @tool()
    async def get_peer(peer_id: int) -> dict[str, Any]:
        """One peer, with the identity its router has proved so far.

        Read `verified_at` before trusting `remote_instance_id`: an instance id without a verified
        signature is an assertion the other side made about itself (§2.1 of `docs/peering.md` — the
        handshake is what turns it into a proof). `challenge_pending` says a challenge is outstanding,
        which is how "did their router call our door yet?" is answered without reading a log.

        **Rights: owner-or-admin.** Another account's peer and an id that does not exist answer the same
        `404` (#141), so a failed read never tells you which. A peer you may read is not necessarily a
        peer you may change: resuming and re-pointing are the owner's alone (#822).
        """
        return await client.get_peer(peer_id)

    @tool()
    async def create_peer(handle: str, base_url: str,
                          display_name: str | None = None) -> dict[str, Any]:
        """Invite another router — **`peering_code` is shown once, ever**.

        Send `peering_code` to the peer's operator out of band. It is stored as a SHA-256, so no call can
        print it again; `rotate_peer_code` replaces it and the window is 7 days. The row lands in
        `state: invited` and routes nothing until a handshake verifies the other side.

        **The code is an invite secret, not a wire credential** (#1198): this router's `/v1` answers
        `401 invalid_api_key` for it, because a peer has no client key here. Federation today pulls their
        models and does not serve them ours; #1199 rules the credential that changes that.

        `handle` is the namespace root of every federated id (`<handle>/<their-id>`), so it is refused if
        a live server name, a live username or another live peer holds that spelling — `409`, checked in
        both directions, and folded so `GPU1` and `gpu1` are one name (#207, #677). A handle that is not a
        slug answers `400`.

        `base_url` must be `https` and passes the same guard a direct engine URL faces: no credentials in
        the URL, and the host is judged rather than trusted (#284, #275). Anything else answers `400`. A
        peer behind NAT is #1178's problem, not this route's.
        """
        return await client.create_peer(handle, base_url, display_name=display_name)

    @tool()
    async def update_peer(peer_id: int, display_name: str | None = None,
                          base_url: str | None = None,
                          state: str | None = None) -> dict[str, Any]:
        """Rename the label, re-point the address, or pause and resume — partial, owner-or-admin.

        **The rights are asymmetric, and that is the rule rather than a quirk** (#141, #822): pausing is
        narrowing, so an administrator may pause a foreign peer; resuming and re-pointing decide where this
        router's traffic and trust go, so they are the owner's alone and a foreign call answers `403`. A
        peer that is not yours answers `404` before either question is asked.

        `state` takes `paused` or `active`; anything else is `400`. Writing `active` onto a peer that has
        not proved its identity is `400` too — verification is the handshake's act, and `handshake_peer`
        is the route that earns that state. A pause switches the peer's catalog row out of rotation and
        cuts the callers parked on it with `503 server_offline` where nothing else can take them (#406);
        a resume puts it back and repairs a verified peer whose row is somehow missing.

        `base_url` is re-checked against the address guard on the write (`400` if it now fails) and its
        trailing slash is dropped. An echoed value is not an edit (#243), and naming no field at all is
        refused here, locally, rather than stamping `updated_at` for nothing.
        """
        return await client.update_peer(peer_id, display_name=display_name,
                                        base_url=base_url, state=state)

    @tool()
    async def rotate_peer_code(peer_id: int) -> dict[str, Any]:
        """Replace the peering code and re-open its 7-day window — **shown once, owner only**.

        The old code stops working the moment this answers: its hash is overwritten, so a paste of a
        superseded code cannot finish a handshake later. Say which code is now live when you send the new
        one, because the old one is usually still sitting in whoever's chat window you pasted it into.

        **Rights.** Another account's peer is `404`; an administrator's rotation of a peer it does not own
        is `403` (#822) — minting a code decides who may prove into this relationship, which is widening,
        and an administrator may not do that on somebody else's behalf. A tombstoned peer is `404`.
        """
        return await client.rotate_peer_code(peer_id)

    @tool()
    async def store_peer_code(peer_id: int, code: str) -> dict[str, Any]:
        """Store the peering code **their** router minted for us. Never echoed back.

        Our dial of them presents this value, so it is kept encrypted (#247) rather than hashed — the
        mirror of our own code, which exists only as a hash because nothing here ever sends it. The answer
        is the ordinary peer row with `remote_code_present: true` and no secret in it.

        An empty value is refused **before any call** — storing nothing would leave the handshake to fail
        later with a sentence about a missing code. Rights are owner-or-admin, with a foreign peer `404`
        and an administrator's write to a foreign peer `403` (#141). A `paused` peer accepts the paste and
        answers `200`: storing their code does not resume anything, and the pause is what makes the *next*
        call of `handshake_peer` answer `409`.
        """
        return await client.store_peer_code(peer_id, code)

    @tool()
    async def handshake_peer(peer_id: int) -> dict[str, Any]:
        """Dial the peer's router, prove this instance, and record what it proved back. Owner only.

        One call runs both legs: their `challenge` door gives a nonce and its identity, this router signs
        that nonce with its own ed25519 key, and their `handshake` door checks it and does the same back.
        On success the peer is `active` and the server row its catalog lives in is created switched on, in
        the same commit as the proof — there is no window in which a verified peer has nothing to route.
        Their models arrive namespaced as `<handle>/…`, and #1186 rules that full id as the only spelling
        that reaches them.

        **A failed dial changes nothing.** The peer keeps its state, `last_error` holds the sentence their
        router used, and this answers `502`. `400` means the address is what the engine guard refused
        (#284) or that no code from them is stored yet — run `store_peer_code` first. `409` means the peer
        is paused and must be resumed by its owner. `403` means the peer is not yours: starting a handshake
        spends this router's trust, so it is not an act an administrator takes for somebody else (#822).
        """
        return await client.handshake_peer(peer_id)

    @tool()
    async def delete_peer(peer_id: int) -> None:
        """Tombstone a federation: `204`, both codes destroyed, the handle released.

        This is the revocation path, and it is thorough by design. Our invite code, the code their router
        minted for us, and any outstanding nonce are dropped, so a tombstoned relationship is not still
        dialable in either direction. The peer's catalog row goes through the ordinary server tombstone:
        request history keeps its attribution while the federated ids leave the wire, because a dead
        federation must not route under a handle that is free for reuse again.

        **Rights:** owner or administrator (`404` for a foreign peer, which hides rather than confirms,
        #141). Deleting is narrowing, so an administrator may do it on a peer it does not own (#141's
        rule). **Not idempotent:** a second delete answers `404`, because the tombstone is hidden exactly
        as another account's row is — reading and editing the id afterwards answer `404` as well. If the
        intent was "stop federating for now", `update_peer(state="paused")` is the reversible half.
        """
        return await client.delete_peer(peer_id)

    @tool()
    async def get_peering_identity() -> dict[str, Any]:
        """What this router *is* to the peers it talks to: instance id, public key, fingerprint (#1193).

        These are the three values a peer receives from `POST /peering/v1/challenge`, so they are the
        half of `docs/peering.md` §8 that only this side can read. §8's trust-on-first-use step is two
        operators comparing **one** fingerprint on two screens — before this tool, one of those screens
        was a shell. Call it first, and give the other operator the fingerprint beside your address; then
        read `remote_key_fingerprint` on the peer row and confirm the two strings match.

        **The private half is not a field on this answer.** It cannot be read here, over MCP, on the
        page or through any route — it is left out of the response model rather than withheld, so a
        caller cannot be talked into asking for it.

        One identity per box, minted at first boot, **not rotatable yet** (#1195): a peer that was told
        this fingerprint once refuses this router if the key ever changes, so a re-minted box is a new
        federation rather than a repair of an old one.

        **Rights:** any signed-in account may read it, because these values already leave this machine to
        every router that completes a handshake — reading it grants nothing new. A token with no account
        behind it is `401`, and a box with no identity row is `404` telling you to restart it, which is a
        broken box rather than a broken peer.
        """
        return await client.get_peering_identity()

    @tool()
    async def export_config(format: str = "json") -> Any:
        """Read the whole declarative config of this router as one document.

        It carries the runtime settings the router runs with, `servers`, `virtual_profiles`,
        `model_costs` (per server+model, #253) and `model_capabilities` — the sections that a
        capability overlay or a price can only be written through, since no other tool exposes them.
        `format="yaml"` returns the same document as text.

        It is configuration, not a backup: it never contains tunnel tokens, engine keys, client keys,
        admin tokens, passwords, request history or discovered-model rows, and it cannot restore them
        — that is a database file restore with its own procedure (#287). Tombstoned servers and
        profiles are excluded, so exporting and re-importing cannot bring back something deleted.

        **What the credential covers** (#336): an admin token is answered with the whole fleet and the
        runtime settings; any other account is routed to `GET /config/account` and receives only its
        own rows, flagged `scoped: true`, with no `settings` key at all. Read `scoped` before calling
        the result a whole-fleet export, and say which scope you got.
        """
        return await client.export_config(format)

    @tool()
    async def import_config(document: Any, format: str = "json",
                            acknowledge_posture: bool = False,
                            restore: bool = False) -> dict[str, Any]:
        """Apply a config document: additive, idempotent, and it never deletes anything.

        Send the `export_config` object as `document`, or YAML text with `format="yaml"`. Entries that
        match existing rows are updated on the fields the document names and everything else is left
        alone, so re-importing the same document is a no-op. Read the per-section counters in the
        answer rather than assuming the document applied: `servers_skipped`, `costs_skipped` and
        `capabilities_skipped` say what was refused and why a re-import of the same text changes
        nothing. Three behaviours to know before trusting an import: a tunnel token is minted only
        when a server row is **created**, never on an update; a profile created here belongs to the
        account this token belongs to and may narrow an existing pool's sharing but never widen it
        (#141); and an import-created server defaults `max_concurrent` to 8, where `create_server`
        defaults it to 1.

        `acknowledge_posture` is how a security-posture loosening gets through (#279). The document
        carries `cookie_secure`, `allow_private_engine_urls` and `trusted_proxy_cidrs`, so importing
        one onto a hardened box would take its protections off in a call that answers 200; such a
        move is therefore refused — the row is skipped, counted as **`posture_skipped`**, and logged
        — while the rest of the document applies. `posture_skipped: 1` means this, and it stays 1 if
        you re-import the same document: the acknowledgement belongs on the call, so the permission
        never travels inside the artifact it loosens. Pass `acknowledge_posture=true` to apply it
        deliberately; the answer then reports `posture_applied` and `posture_changed`, each key with
        its old and new value. Tightening a key is never refused, and a key already matching is a
        no-op.

        `restore` is the other permission that rides on the call and never inside the document (#286,
        exposed here by #320). It lifts #243's two owner-boundary rules and nothing else — the
        reduce-only gate, which stops an ordinary import raising `max_concurrent`, revealing a hidden
        model, opening the nested-router gate or setting a preferred node type on a server this
        token's account does not own, and the price reservation that keeps a foreign model's **price**
        its owner's alone. It is there because a backup is a whole fleet
        export, and the fields that broke a configuration are the fields an ordinary import refuses.
        Crossing the owner boundary is therefore something an agent asks for deliberately and is told
        about: the answer carries **`restore_applied`** and **`restore_rows`**, one entry per foreign
        row that moved, and those numbers are what you relay to the human rather than summarising the
        call as "config applied". Each row also records itself in that server's edit history as
        `source=config_restore` (#285) and notifies its owner (#243), so the person whose machine
        changed sees it without being asked. A restore lifts nothing else — an engine URL, a widened
        share scope (#141) and a minted or cleared tunnel token are still refused — and it is **not** a
        licence to loosen a protection: `acknowledge_posture` stays a separate flag, so one call cannot
        both widen somebody else's server and turn off `cookie_secure`. If `restore_rows` is not empty
        and you did not mean to cross the boundary, stop and ask; do not re-import hoping it goes away.

        **Which route applies depends on the credential** (#336). A non-admin token is posted to
        `POST /config/account`: it applies only this account's rows and answers `scoped: true`, the
        `settings` section is refused outright (`settings_skipped`, `settings_keys`), and another
        account's servers, profiles, prices and overlays are counted in `foreign_rows_skipped` and
        `foreign_rows` instead of written. `restore` then has nothing to lift and reports
        `restore_skipped` — a non-admin cannot reach foreign rows by asking. An admin's export
        imported with a normal token therefore applies its own-account half only: say which half.

        **So a refusal here is the credential speaking, not the document.** A normal account never reaches
        the fleet route at all: its document goes to the account-scoped route, which answers `scoped: true`
        and refuses settings outright. The one whole-document refusal is `422` — a document whose
        `settings` name `notify_gotify_token` (#325), a credential, which is not something an import may
        place by skipping a line.
        """
        return await client.import_config(document, format, acknowledge_posture, restore)

    @tool()
    async def get_build() -> dict[str, Any]:
        """Which build of the router is answering — commit, image tag, build time, schema revision (#464).

        **Administrator's credential only.** The route exists because nothing else on the HTTP surface said
        which revision was serving — `/openapi.json` reports the coarse product version and `/healthz` says
        `{"status":"ok"}` — and the identity is kept off those anonymous surfaces deliberately, so an
        attacker without a credential cannot pick an exploit for the exact build they are talking to. A `403`
        here is not a bug to work around: it means this token is not an administrator's.

        Call it first when a task depends on shipped behaviour ("is the fix I deployed the one serving?"),
        and quote `commit_display` or `image_version` back to the human rather than the tag the platform was
        told to pull — the tag is what was asked for, the stamp is what is running.

        Read `source` before weighing the answer: `baked` is build-time truth the builder wrote, `runtime-git`
        is a checkout reading its own `HEAD`, and `unknown` means nothing knew, in which case every typed
        field is `null` and `commit_display` is the literal `unknown git`. Fields are `null` for the same
        reason: a source run has no image, and `image_digest` is never knowable from inside a container.
        `db_revision` is where the **database** is stamped, which can disagree with the image — an image is
        one build and the database you pointed it at is another.
        """
        return await client.build_identity()

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="buncha-ai-mcp",
        description="buncha.ai admin MCP server (stdio or streamable HTTP).",
        epilog=(
            "Environment: BUNCHA_AI_BASE_URL, BUNCHA_AI_ADMIN_TOKEN (outbound, required), "
            "BUNCHA_AI_MCP_AUTH_TOKEN (inbound: the bearer credential HTTP callers must present — "
            "required for --transport streamable-http/sse, unused for stdio), "
            "BUNCHA_AI_MCP_ALLOWED_HOSTS (Host/Origin allow-list, required for a wildcard --host)."
        ),
    )
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for HTTP transports.")
    parser.add_argument(
        "--port", type=int, default=8081,
        help="Bind port for HTTP transports (default 8081, to avoid the router's 8000).",
    )
    args = parser.parse_args(argv)

    client = RouterClient.from_env()
    mcp = build_server(client)
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return

    # #272: the HTTP transports used to start open — no caller credential, and a non-loopback bind
    # also switched the SDK's Host/Origin check off. Build the app here (`mcp.run()` cannot wrap it)
    # so the bearer check sits in front of it, and always pass transport_security explicitly.
    token = caller_token(args.host)
    app = build_http_app(
        mcp, transport=args.transport, host=args.host, token=token,
        allowed_hosts=allowed_hosts_from_env(),
    )
    if args.host not in LOOPBACK_HOSTS:
        hosts = allowed_hosts_from_env() or [f"{args.host}:*", "127.0.0.1:*"]
        print(
            f"[buncha-ai-mcp] {args.transport} on {args.host}:{args.port} is reachable from the "
            f"network. Every call needs 'Authorization: Bearer $BUNCHA_AI_MCP_AUTH_TOKEN'; "
            f"Host/Origin checks accept {', '.join(hosts)}.",
            flush=True,
        )

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()
