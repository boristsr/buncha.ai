"""Thin admin-REST client behind the MCP tools (#62).

Wraps an ``httpx.AsyncClient`` pointed at a router instance and authenticated with a single
admin API token. All tool logic lives here so it can be exercised in-process against the ASGI
app (via ``httpx.ASGITransport``) without a live network transport, and reused verbatim by the
MCP server for a real (possibly remote) router.
"""
from __future__ import annotations

import json
import os
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://localhost:8000"
# The two bulk-config routes (#336): the fleet document, and the one-account document beside it.
ADMIN_CONFIG_PATH = "/admin/api/v1/config"
SCOPED_CONFIG_PATH = "/admin/api/v1/config/account"
ME_PATH = "/admin/api/v1/me"
# Per-(server, model) prices (#243), reached through MCP by #430. The route addresses rows by an
# internal integer; the tools address them by the pair an agent can actually see, and resolve.
MODEL_COSTS_PATH = "/admin/api/v1/models"
# Per-model generation defaults (#150, #152), same address shape as the prices, same reason (#430).
MODEL_PARAMS_PATH = "/admin/api/v1/model-params"
# Client keys (§10.1-10.2): the credential inference clients run on. Reached through MCP by #430
# because mint-and-forget is how keys rot.
KEYS_PATH = "/admin/api/v1/keys"
# Virtual-model pools (§6.5), through MCP by #430. Routes address the integer `id`; `public_id`
# (`<owner>/<name>`) is what clients send to /v1, and the listing shows both.
VIRTUAL_PATH = "/admin/api/v1/virtual"
# Admin API tokens — the bearer credential an agent or script calls this API with. Reached through
# MCP by #431, whose ruling allows the mint on one condition: the condition lives in the tool, not in
# the route, because the REST behaviour is somebody's script's contract and does not tighten just
# because an agent found the surface.
TOKENS_PATH = "/admin/api/v1/tokens"
# #431's floor: no admin API token minted **through MCP** may outlive this many days. `None` was
# legal over REST and still is — a human's long-lived service credential is theirs to carry,
# knowingly — but the repo's own operator rule is that an agent-facing token is "scoped and
# time-boxed", and an agent cannot be trusted to notice it has minted something permanent.
MCP_TOKEN_MAX_EXPIRY_DAYS = 30


class RouterAPIError(RuntimeError):
    """A router REST call returned a non-2xx response (FastAPI ``{"detail": ...}`` shape).

    #431's Q2 ruling decides what the caller reads here: the refusal must arrive **verbatim, rule
    sentence included**, because the action it makes possible is "I need X permission to do this on
    this server" — an agent that can name the permission can go and ask for it, while one handed a bare
    code either stops or retries blindly. So the message is not a Python repr of the JSON envelope
    (which buries the one part that is actionable under a `{'detail': '...'}` prefix) but that sentence,
    after a code that says who refused. Nothing in here re-implements a permission check: the router
    decided, and this class only says what it said.
    """

    def __init__(self, status_code: int, detail: Any) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"router refused {status_code}: {_rule_text(detail)}")


def _rule_text(detail: Any) -> str:
    """The router's own sentence, lifted out of the envelope it travels in, never a summary of it.

    Three shapes arrive: the ordinary ``{"detail": "sentence"}``, a validation error whose ``detail``
    is a list of ``{"loc", "msg"}`` entries, and anything that was not JSON at all (a proxy's HTML page,
    say). All three are rendered as text rather than swallowed, because an unreadable refusal is the
    failure this class exists to avoid.
    """
    inner = detail.get("detail", detail) if isinstance(detail, dict) else detail
    if isinstance(inner, str):
        return inner
    if isinstance(inner, list):
        # FastAPI's 422: one line per rejected field, each naming the field and what was wrong, so an
        # agent can fix the argument rather than re-send the same call.
        parts = [
            f"{'.'.join(str(x) for x in item.get('loc', []))}: {item.get('msg')}"
            if isinstance(item, dict) else str(item)
            for item in inner
        ]
        return "; ".join(parts) or "no detail"
    return json.dumps(detail, ensure_ascii=False)


class ModelRowNotFound(RuntimeError):
    """An agent addressed ``(server_id, model)`` and that row is not in this credential's view (#430).

    Deliberately **not** a `RouterAPIError`: no route refused anything. The list route answered 200 and
    the address simply was not in it, and the three honest reasons for that read differently than a 404
    would say — the engine stopped advertising the model (#88), its server was deleted, or the server is
    merely *shared* with this caller and contributes no rows to any editing surface (#206). Saying
    "404 from the router" would send an agent retrying an id it does not have; this says which list to
    look in and what a missing row means.
    """


class LocalRefusal(ValueError):
    """A refusal this surface wrote itself, before any route was called (#1167).

    Six argument shapes are refused without dialling a route: a price call naming no price, a token
    mint naming no expiry or naming one past #431's 30-day ceiling, a pool edit naming no field, and
    a config document sent as the format its own ``format`` says it is not. Each sentence says what to
    send instead and that nothing was written, which is what #431's Q2 rules a refusal must carry —
    so this class exists to be *carried*: the MCP boundary turns it into a `ToolError` the caller
    reads, rather than the SDK's crash branch, which answers `Error executing tool <name>` and keeps
    the sentence in the server log.

    It subclasses `ValueError` because that is what these sites already raise and what a caller of
    `RouterClient` catches today. A `ValueError` from a defect stays a plain `ValueError` and is still
    reported as a crash, with its traceback — the split that keeps an intended refusal from being
    mistaken for a bug.
    """


class RouterClient:
    def __init__(self, client: httpx.AsyncClient, *, cache_role: bool = True) -> None:
        self._client = client
        # Which bulk-config route this credential should use, resolved once (#336). `None` means
        # "not asked yet"; the config tools ask on their first call.
        self._is_admin: bool | None = None
        # #1218: whether that answer may be remembered. `True` is this package's own shape — one
        # credential per process, so a role cannot change while the token stays the same. The
        # router-hosted `/mcp` is not that shape: it builds **one** client for the process and
        # substitutes a different bearer per request, so a remembered role is whichever caller asked
        # first, answering every later one. That caller passes `False`.
        self._cache_role = cache_role

    @classmethod
    def from_env(cls) -> RouterClient:
        """Build a client from ``BUNCHA_AI_BASE_URL`` + ``BUNCHA_AI_ADMIN_TOKEN``."""
        base = os.environ.get("BUNCHA_AI_BASE_URL", DEFAULT_BASE_URL)
        token = os.environ.get("BUNCHA_AI_ADMIN_TOKEN", "")
        if not token:
            raise RuntimeError(
                "BUNCHA_AI_ADMIN_TOKEN is required: set it to an admin API token "
                "(see docs/admin-api.md) before running the MCP server."
            )
        return cls(
            httpx.AsyncClient(
                base_url=base,
                headers={"Authorization": f"Bearer {token}"},
                timeout=30.0,
            )
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        content: str | None = None,
        headers: dict[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        # `content`/`headers` exist for the YAML config document (#297): the REST route reads the
        # request body verbatim and decides by `?format=`, so a YAML body cannot be sent as JSON.
        # `raw` returns the response text for the same reason — `?format=yaml` answers
        # `application/x-yaml`, which is not JSON.
        resp = await self._client.request(method, path, json=json, params=params,
                                          content=content, headers=headers)
        if resp.status_code == 204:
            return None
        if resp.status_code >= 400:
            try:
                detail: Any = resp.json()
            except ValueError:
                detail = resp.text
            raise RouterAPIError(resp.status_code, detail)
        if raw:
            return resp.text
        return resp.json()

    # ---- who the credential belongs to -------------------------------------------------------
    async def whoami(self) -> dict[str, Any]:
        """`GET /admin/api/v1/me` — the account this bearer belongs to, and whether it is an admin.

        The cheapest proof that a credential works, which is why both callers ask it first: the MCP
        server's first tool call, and `buncha login` before it saves a pasted token (#977). A bad,
        expired or retired token raises :class:`RouterAPIError` with the router's 401 sentence, so a
        caller never stores something that will refuse later.

        Side effect worth knowing: calling with a bearer token stamps that token's `last_used_at`,
        so `buncha status` is not a purely read-only look at the credential.
        """
        me: dict[str, Any] = await self._call("GET", ME_PATH)
        return me

    # ---- the caller's role (#336) ----------------------------------------------------------
    async def config_scope(self) -> bool:
        """Whether this credential is an administrator's — which config document it is answered with.

        Bulk config lives on two routes: the admin pair, which answers the whole fleet, and the scoped
        pair beside it that answers one account's rows and no settings at all. The MCP tools keep one
        signature each (#336 item 5), so the client picks the route from the credential it was
        configured with rather than from a parameter an agent could guess.

        The answer comes from `GET /admin/api/v1/me`, and whether it is remembered is the `cache_role`
        argument. Remembering it is right for this package: one credential per process, so a role cannot
        change while the token stays the same, and probing per call would be a request per import. It is
        wrong for the router-hosted `/mcp`, which shares one client across callers (#1218): there a
        remembered role is whichever caller asked first, so an admin's later export is answered the
        scoped document and an ordinary account's later export is sent to the admin-only route and
        refused. Re-reading costs one in-process `GET /me` per config call, which is cheaper than
        holding a role cache keyed by somebody's credential for the process's lifetime.
        """
        if self._is_admin is not None and self._cache_role:
            return self._is_admin
        is_admin = bool((await self.whoami()).get("is_admin"))
        if self._cache_role:
            self._is_admin = is_admin
        return is_admin

    async def _config_path(self) -> str:
        """`/config` for an admin token, `/config/account` for any other account's."""
        return ADMIN_CONFIG_PATH if await self.config_scope() else SCOPED_CONFIG_PATH

    # ---- build identity (#464) ---------------------------------------------------------------
    async def build_identity(self) -> dict[str, Any]:
        """Which build the router is running — an **administrator's** route, refused to a normal token.

        No parameters and no retry logic: it reads one baked file and one row. A 403 here is the answer to
        a different question (the credential is not an admin's), and the caller's error path already says
        that in the same shape as every other route.
        """
        data: dict[str, Any] = await self._call("GET", "/admin/api/v1/build")
        return data

    # ---- server management ---------------------------------------------------------------
    async def list_servers(self, deleted: str = "active") -> list[dict[str, Any]]:
        data: list[dict[str, Any]] = await self._call("GET", "/admin/api/v1/servers", params={"deleted": deleted})
        return data

    async def get_server(self, server_id: int) -> dict[str, Any]:
        data: dict[str, Any] = await self._call("GET", f"/admin/api/v1/servers/{server_id}")
        return data

    async def create_server(self, **fields: Any) -> dict[str, Any]:
        data: dict[str, Any] = await self._call("POST", "/admin/api/v1/servers", json=fields)
        return data

    async def update_server(self, server_id: int, **fields: Any) -> dict[str, Any]:
        payload = {k: v for k, v in fields.items() if v is not None}
        data: dict[str, Any] = await self._call("PATCH", f"/admin/api/v1/servers/{server_id}", json=payload)
        return data

    async def enable_server(self, server_id: int) -> dict[str, Any]:
        data: dict[str, Any] = await self._call("POST", f"/admin/api/v1/servers/{server_id}/enable")
        return data

    async def disable_server(self, server_id: int) -> dict[str, Any]:
        data: dict[str, Any] = await self._call("POST", f"/admin/api/v1/servers/{server_id}/disable")
        return data

    async def revoke_server(self, server_id: int) -> dict[str, Any]:
        data: dict[str, Any] = await self._call("POST", f"/admin/api/v1/servers/{server_id}/revoke")
        return data

    async def regenerate_token(self, server_id: int) -> dict[str, Any]:
        data: dict[str, Any] = await self._call("POST", f"/admin/api/v1/servers/{server_id}/regenerate-token")
        return data

    async def delete_server(self, server_id: int) -> Any:
        return await self._call("DELETE", f"/admin/api/v1/servers/{server_id}")

    async def connect_instructions(self, server_id: int) -> dict[str, Any]:
        data: dict[str, Any] = await self._call("GET", f"/admin/api/v1/servers/{server_id}/connect-instructions")
        return data

    # ---- model catalog ---------------------------------------------------------------------
    async def list_models(
        self,
        capabilities: str | None = None,
        protocol: str | None = None,
        window: str | None = None,
    ) -> list[dict[str, Any]]:
        """Capability-aware model search (#64 step 4): `capabilities` is a comma-separated list of
        flags, `protocol` narrows to one wire (#192), `window` the speed look-back."""
        params: dict[str, Any] = {}
        if capabilities:
            params["capabilities"] = capabilities
        if protocol:
            params["protocol"] = protocol
        if window:
            params["window"] = window
        data: list[dict[str, Any]] = await self._call("GET", "/admin/api/v1/model-catalog",
                                                      params=params or None)
        return data

    # ---- model capacity --------------------------------------------------------------------
    async def model_capacity(self, model: str | None = None) -> Any:
        """Capacity for every model (no `model`) or for one model (`model` = bare engine id)."""
        path = "/admin/api/v1/model-capacity"
        if model:
            path = f"{path}/{model}"
        return await self._call("GET", path)

    # ---- model prices (#243, through MCP by #430) ----------------------------------------------
    async def list_model_costs(self, include_tombstoned: bool = False) -> list[dict[str, Any]]:
        """Every priceable (server, model) row and the price on it, at the caller's read scope.

        One row per pair: the same engine-reported id on two machines is two rows, priced separately.
        `id` is what the write routes address, `server_id` + `model` is what the tools take. Unpriced
        rows report nulls, and routing treats a null as zero cost — the row simply never loses on cost.

        The read is wider than the write by design (#243): an administrator lists the whole fleet,
        because "which rows are unpriced" is a fleet reporting question, while the right to write a row
        stays the server's owner alone. A normal account is answered its own servers' rows. A server
        *shared with you* contributes nothing here (#206) — sharing is routing, not administration.
        `owned_by_caller` says which side of that line a row is on (#435): false on the rows an admin can
        read and must not price.
        """
        params: dict[str, Any] | None = {"include_tombstoned": True} if include_tombstoned else None
        data: list[dict[str, Any]] = await self._call("GET", MODEL_COSTS_PATH, params=params)
        return data

    async def _priceable_row(self, server_id: int, model: str) -> dict[str, Any]:
        """Resolve the address an agent can see to the row id the price routes address (#430)."""
        return self._find_row(
            await self.list_model_costs(), server_id, model, tool="list_model_costs"
        )

    @staticmethod
    def _find_row(rows: list[dict[str, Any]], server_id: int, model: str, *, tool: str) -> dict[str, Any]:
        """Pick the (server, model) row out of a listing the router already scoped for this caller.

        `PATCH /models/{row_id}` and `PATCH /model-params/{row_id}` want an integer no agent can
        cheaply discover — `list_models` answers `<server>/<model_id>`, not row ids — so the tools take
        the pair the agent actually has and look it up in the same listing the REST route calls its
        editing surface. Resolution adds one request per write and buys the property that matters: the
        call an agent makes names the model it was asked to change, so a wrong address fails where a
        human can see which model was meant.

        Both listings already read **live** rows only, and the write routes refuse a dead row anyway
        (`410` on prices, `404` on params). Resolving from the live listing means a dead model surfaces
        as this sentence, which names "its engine stopped advertising that model" as a live
        possibility, rather than as a code the caller has to interpret.
        """
        for row in rows:
            if row["server_id"] == server_id and row["model"] == model:
                return row
        raise ModelRowNotFound(
            f"no model row for server {server_id} model '{model}' in this credential's view. "
            "A row is absent for one of three reasons, none of them a retry: its engine stopped "
            "advertising that model, its server was deleted, or the server is merely shared with this "
            "caller and contributes no rows to an editing surface (#206). "
            f"Call {tool} to see the rows this token may address."
        )

    async def set_model_cost(self, server_id: int, model: str,
                             cost_in_per_mtok: float | None = None,
                             cost_out_per_mtok: float | None = None,
                             cost_cached_in_per_mtok: float | None = None) -> dict[str, Any]:
        """Price one row in USD per million tokens — the server's owner only.

        Partial like the REST route: only the fields named here change. A `0.0` **is** a price (free)
        and is sent; omitting a field leaves the stored value, and this route can never clear one —
        `clear_model_cost` is `DELETE /models/{row_id}/cost` and the only way to unprice anything.
        Refusals come back as `RouterAPIError` with the route's own vocabulary: `403` carrying the
        pricing rule when an administrator touches a row on a machine they do not own (#243), `404`
        "not yours, not here" for anyone else, `410` for a row that can no longer route (#229).
        """
        payload = {
            "cost_in_per_mtok": cost_in_per_mtok,
            "cost_out_per_mtok": cost_out_per_mtok,
            "cost_cached_in_per_mtok": cost_cached_in_per_mtok,
        }
        kept = {k: v for k, v in payload.items() if v is not None}
        if not kept:
            raise LocalRefusal(
                "set_model_cost with no price changes nothing; pass the field you mean to set "
                "(cost_in_per_mtok / cost_out_per_mtok / cost_cached_in_per_mtok), or call "
                "clear_model_cost to remove them all"
            )
        row = await self._priceable_row(server_id, model)
        data: dict[str, Any] = await self._call("PATCH", f"{MODEL_COSTS_PATH}/{row['id']}", json=kept)
        return data

    async def clear_model_cost(self, server_id: int, model: str) -> dict[str, Any]:
        """Remove every price from one row — the server's owner only. Idempotent: an already
        unpriced row answers with three nulls."""
        row = await self._priceable_row(server_id, model)
        data: dict[str, Any] = await self._call("DELETE", f"{MODEL_COSTS_PATH}/{row['id']}/cost")
        return data

    # ---- per-model generation defaults (#150, #152 — through MCP by #430) -----------------------
    async def list_model_params(self) -> list[dict[str, Any]]:
        """Every model row this caller may edit, with the generation defaults stored on it.

        "May edit" is ownership, not routability (#141): a normal account sees its own servers' rows, an
        administrator every server's, and a server merely shared with you contributes nothing (#206).
        Rows on a *disabled* or currently unreachable server are listed — this is the editing surface,
        unlike `model_capacity`, which counts only live ones. Tombstoned models and deleted servers are
        excluded. Each row says whose it is in `owned_by_caller` (#435): the flag is false only for an
        administrator reading a machine that is not theirs, and it is what an announced foreign write has
        to be reported against.
        """
        data: list[dict[str, Any]] = await self._call("GET", MODEL_PARAMS_PATH)
        return data

    async def list_param_fields(self) -> list[dict[str, Any]]:
        """The known sampling knobs and their guard ranges (#152) — read this before building a blob.

        One entry per knob with `key`, `label`, `kind` (int / float / text), `min` / `max` and the
        form's `hint`. These ranges are typo guards, not engine-strict limits, so an out-of-range value
        is a mistake rather than a policy disagreement — and the reason an agent without this contract
        collects `400`s it cannot interpret. Two things the route does not advertise: any *other* key is
        accepted as a free-form engine field, and the whole serialized blob is capped at 8192
        characters.
        """
        data: list[dict[str, Any]] = await self._call("GET", f"{MODEL_PARAMS_PATH}/fields")
        return data

    async def _params_row(self, server_id: int, model: str) -> dict[str, Any]:
        """Resolve the address an agent can see to the row id the params routes address (#430)."""
        return self._find_row(
            await self.list_model_params(), server_id, model, tool="list_model_params"
        )

    async def get_model_params(self, server_id: int, model: str) -> dict[str, Any]:
        """One row's stored generation defaults.

        No REST route addresses a single params row, so this reads the documented listing and selects
        the addressed row here — stated because "the tool exists, therefore the route exists" is the
        wrong inference to make about any tool in this server.
        """
        return await self._params_row(server_id, model)

    async def set_model_params(self, server_id: int, model: str,
                               params: dict[str, Any]) -> dict[str, Any]:
        """Replace the whole generation-defaults blob on one row — owner-or-admin (#150).

        `params` is required and has **no default**: on the REST route a null clears the stored
        defaults, and an optional argument an agent left out would be exactly that null. Clearing is an
        explicit `{}`, which stores the same empty object (#150).

        The blob **replaces**; it is not merged. Read the current value with `get_model_params` first
        when the intent was "add one knob". Validation is the page's (#152): the known knobs are typed
        and range-guarded, unknown keys pass through as engine extras, a blob naming a request field
        (`model`, `messages`, `input`, `prompt`, `stream`, `previous_response_id`) is refused, and the
        serialized blob is capped at 8192 characters. A rejected blob answers `400` with the reason in
        `detail` — not `422` — and writes nothing, so the row keeps its old defaults.
        """
        row = await self._params_row(server_id, model)
        data: dict[str, Any] = await self._call(
            "PATCH", f"{MODEL_PARAMS_PATH}/{row['id']}", json={"params": params}
        )
        return data

    async def copy_model_params(self, server_id: int, model: str,
                                source_server_id: int, source_model: str) -> dict[str, Any]:
        """Copy another row's defaults onto one row — both rows must be rows this caller may edit.

        The stored text is copied verbatim **without re-validating it**, so a legacy blob crosses as its
        source holds it, and copying from a row that stores nothing clears the target's defaults. Both
        addresses are resolved to row ids here; cross-server copies are fine. Copying a row onto itself
        is `400`, and a source this caller cannot see is `404` rather than `403` — the same "not yours,
        not here" answer the rest of this surface gives.
        """
        row = await self._params_row(server_id, model)
        source = await self._params_row(source_server_id, source_model)
        data: dict[str, Any] = await self._call(
            "POST", f"{MODEL_PARAMS_PATH}/{row['id']}/copy", json={"copy_from": source["id"]}
        )
        return data

    async def apply_model_params_to_server(self, server_id: int, model: str) -> dict[str, Any]:
        """Write this row's stored defaults into every other model row on the same server.

        The fleet-wide "same engine, same defaults" shortcut. Only tombstoned rows are skipped, so a
        model the server's availability mode currently blocks still receives the blob, and because the
        text is written as it stands, applying from a row that stores nothing **clears** the defaults of
        every other model on that machine. Read the answer rather than trusting the call: it reports
        `{model, server_id, updated}`, and `updated: 0` means this was the server's only row.
        """
        row = await self._params_row(server_id, model)
        data: dict[str, Any] = await self._call(
            "POST", f"{MODEL_PARAMS_PATH}/{row['id']}/apply-to-server"
        )
        return data

    # ---- client keys (§10.1-10.2, through MCP by #430) --------------------------------------
    async def list_client_keys(self, deleted: str = "active") -> list[dict[str, Any]]:
        """The client keys this caller owns — all of them for an administrator — with no secret attached.

        Only `key_prefix` is ever returned, enough to recognise a key a client is holding. `last_used_at`
        is derived from the newest request-log row rather than a stored column, so a key that has never
        authenticated a `/v1` call reports null — which is how an unused credential is spotted.
        `deleted` filters on revocation: `active` / `deleted` / `all`, and the tool defaults to `active`
        while the REST route it calls defaults to `all`, so `curl` on the same URL answers a superset.

        Revoked keys stay listed rather than vanishing, because the list's purpose is auditing what is
        still live.
        """
        data: list[dict[str, Any]] = await self._call("GET", KEYS_PATH, params={"deleted": deleted})
        return data

    async def create_client_key(self, name: str, priority: str = "medium",
                                privacy_mode: bool = False) -> dict[str, Any]:
        """Mint an ``sk-lr-…`` client key for the ``/v1`` proxy — **the secret is shown once**.

        Stored as SHA-256, so it can never be read back: a lost key is revoked and replaced, never
        recovered. Anything other than `key` is readable later from `list_client_keys`; the `key` field
        here is the only place it ever appears.

        The key belongs to the account this credential belongs to — a normal account mints a key for
        itself — and which servers and profiles it reaches is what that account owns or has been shared,
        decided per request. A deactivated account is refused `403`: its existing keys already refuse
        inference, so minting one would hand out a credential that cannot work.
        """
        data: dict[str, Any] = await self._call(
            "POST", KEYS_PATH,
            json={"name": name, "priority": priority, "privacy_mode": privacy_mode},
        )
        return data

    async def revoke_client_key(self, key_id: int) -> None:
        """Revoke a client key so it stops authenticating against ``/v1`` (204, no body, idempotent).

        A revocation, not a deletion: the row survives with `revoked_at` stamped so request history
        keeps its attribution and the key stays visible in the list. The router's key cache is flushed
        on the route, so the cut takes effect on the next call rather than after the lookup cache ages.

        Owner-or-admin — another account's key answers `404` to a normal account, as does an unknown id.
        """
        # No body to hand back: the route answers 204. Returning `_call`'s value here is what made a
        # function declared `-> None` return `Any` (#422).
        await self._call("DELETE", f"{KEYS_PATH}/{key_id}")

    async def client_key_snippets(self, key_id: int, base_url: str | None = None,
                                  model: str | None = None, include_params: bool = False,
                                  include_models: bool = False) -> dict[str, Any]:
        """Ready-to-paste client configs for one key (#123) — read-only, and never prints the secret.

        The snippets refer to the key only through `BUNCHA_AI_API_KEY`, so this works long after the
        one-time reveal, and a revoked key still renders them with `revoked: true` while they will not
        authenticate. Query parameters are sent only when you name them: `base_url` overrides the base
        clients call `/v1` on, within the host pin #450 puts on it — the host has to be this router's
        own, so a scheme or path change is accepted and a different machine is `422` (a non-absolute or
        non-http(s) value is `422` too, never used as typed),
        `model` bakes a concrete `<server>/<model>` id in place of the `MODEL_ID` placeholder,
        `include_params` embeds that model's pinned generation defaults in the renderings that carry
        per-model options (#150), and `include_models` writes every id this **key** can address into
        OpenCode's `models` block (#350) — OpenCode discovers nothing for a custom OpenAI-compatible
        provider, so that block is all its picker can offer.

        The catalog and pinned params are resolved from the key's own row, not the caller's, so an
        admin browsing somebody else's key sees what *that key* can route to (#350). A key that is not
        yours answers `404` to a normal account.
        """
        params: dict[str, Any] = {}
        if base_url is not None:
            params["base_url"] = base_url
        if model is not None:
            params["model"] = model
        if include_params:
            params["include_params"] = True
        if include_models:
            params["include_models"] = True
        data: dict[str, Any] = await self._call("GET", f"{KEYS_PATH}/{key_id}/snippets",
                                                params=params or None)
        return data

    # ---- admin API tokens (§11, through MCP by #431) ---------------------------------------
    async def list_admin_tokens(self) -> list[dict[str, Any]]:
        """Every admin API token this caller can see — metadata only, and never a usable secret.

        Each row carries `id`, `name`, `owner_id` / `owner_username`, `created_at`, `last_used_at`,
        `created_by` / `created_by_username`, `expires_at` and `expired`. Nothing in the set can be
        replayed: the route stores only a SHA-256 hash, so the plaintext is never readable again after
        the mint. `last_used_at: null` means the token has never authenticated a call — the orphaned
        credential's tell, and the reason this read is worth making before revoking anything.

        Scope is #822's containment shape: an ordinary account is answered **its own** rows, and an
        administrator **every account's**, each row naming who owns it, so a leaked or abandoned
        credential under somebody else's account is visible and stoppable. Rows past their expiry are
        listed with `expired: true` rather than hidden — a stale credential somebody is still trying to
        use is worth seeing. A deactivated account may still read its own list (#356: revoking is the
        half of the posture that stays open); only a missing or expired credential is refused, with `401`.
        """
        data: list[dict[str, Any]] = await self._call("GET", TOKENS_PATH)
        return data

    async def create_admin_token(self, name: str,
                                 expires_in_days: int | None = None) -> dict[str, Any]:
        """Mint an admin API token for **this credential's own account** — `token` is shown once, ever.

        Stored as SHA-256, so the plaintext in this response is the only time it exists anywhere
        readable: `list_admin_tokens` returns metadata afterwards, and a lost token is revoked and
        replaced, never recovered. Capture it and put it where it is needed before anything else in the
        turn happens.

        Two rules are enforced **here** rather than trusted to the caller, and #431's ruling is explicit
        that they are the tool's rules and not the route's:

        * `expires_in_days` is required and may not exceed :data:`MCP_TOKEN_MAX_EXPIRY_DAYS` (30). Omit
          it or ask for longer and nothing is minted — an agent's credential is scoped and time-boxed by
          the project's own operator rule, and REST keeping its optional-expiry behaviour for human
          scripts does not make an agent's permanent token acceptable. A refusal mints nothing, so a
          retry with a shorter figure is free.
        * There is no `user_id` in this signature and none is sent. REST still accepts the field (with
          the value refused unless it names the caller, #822) so an existing client gets the rule
          sentence; over MCP the question simply cannot be asked, which is the same boundary stated the
          way an agent can't misread it.

        What the route still decides, surfaced verbatim if it decides against you: a deactivated account
        is refused `403` (#292 — a suspended account may not issue a new way to run work), and `422` if
        `name` is empty or over 80 characters.
        """
        if expires_in_days is None:
            raise LocalRefusal(
                "create_admin_token needs expires_in_days: this surface mints no credential that "
                f"outlives {MCP_TOKEN_MAX_EXPIRY_DAYS} days, and omitting the figure used to mean "
                "'never expires'. Pass a whole number of days from 1 to "
                f"{MCP_TOKEN_MAX_EXPIRY_DAYS}; nothing was minted."
            )
        if expires_in_days > MCP_TOKEN_MAX_EXPIRY_DAYS:
            raise LocalRefusal(
                f"create_admin_token refuses {expires_in_days} days: an MCP-minted admin token may "
                f"live at most {MCP_TOKEN_MAX_EXPIRY_DAYS} days (#431's floor). Mint one now and re-mint "
                "it when it expires rather than carrying a permanent credential, or have a human mint "
                "the long-lived one over REST, where the optional expiry is somebody's script's "
                "contract. Nothing was minted."
            )
        data: dict[str, Any] = await self._call(
            "POST", TOKENS_PATH,
            json={"name": name, "expires_in_days": expires_in_days},
        )
        return data

    async def revoke_admin_token(self, token_id: int) -> None:
        """Delete an admin API token (204, no body) — the cut is immediate, not bounded by a cache.

        The hash is looked up on every request, so the token stops authenticating on its very next
        call. **This includes the token you are calling with**: revoking your own credential locks you
        out mid-task, so revoke what you minted for a job, and read `list_admin_tokens` first if you
        are not sure which id that was.

        Owner-or-admin, answered the way this API hides things: an id that does not exist and a token
        belonging to another account both answer `404` to a non-admin, without saying which. Re-running
        the revoke is a harmless `204` again. A revocation is not an undo — request history keeps its
        attribution to the retired token.
        """
        # No body to hand back: the route answers 204.
        await self._call("DELETE", f"{TOKENS_PATH}/{token_id}")

    # ---- virtual models (§6.5, through MCP by #430) --------------------------------------
    async def list_virtual_profiles(self) -> list[dict[str, Any]]:
        """Every profile this caller may use: its own first, then those shared to it.

        Each row carries `id` (what the write routes address), `name`, `public_id`
        (`<owner>/<name>` — what a client sends to `/v1`), `strategy`, `entries` in pool order,
        `owner` and `share_scope`. Tombstoned profiles are never listed, to anyone.

        **There is no admin branch on this read** — an administrator is answered its own profiles and
        those shared to it, exactly like any other account. That is the asymmetry to expect: a pool you
        may edit by `id` (the write routes let an administrator into another account's profile) need not
        appear here, and `get_virtual_profile` on it answers `404`. The id is not a secret and the write
        is not refused; the *read* simply does not cover what is not yours to use.
        """
        data: list[dict[str, Any]] = await self._call("GET", VIRTUAL_PATH)
        return data

    async def get_virtual_profile(self, profile_id: int) -> dict[str, Any]:
        """One profile, for a caller allowed to *use* it — owner, grantee, or anyone when shared.

        The check is the same accessibility test routing applies, so this read answers for precisely the
        accounts that could send `<owner>/<name>` to `/v1`: `all` makes a pool visible to everyone,
        `specific` only to its grantees, `owner` to its owner. A pool with no claim on it, an unknown id
        and a tombstoned pool all answer `404`, which is the read-side half of the asymmetry described on
        `list_virtual_profiles`: an administrator may still `PATCH` or delete that same id.
        """
        data: dict[str, Any] = await self._call("GET", f"{VIRTUAL_PATH}/{profile_id}")
        return data

    async def create_virtual_profile(self, name: str, entries: list[str],
                                     strategy: str = "any", share_scope: str = "owner",
                                     share_user_ids: list[int] | None = None,
                                     params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Create a virtual pool owned by this credential's own account (201).

        An ordinary account's pool belongs to it and no one else's — there is no "admin creates a pool
        for someone else" path here; the created row's owner is whoever holds the token.

        `entries` is an ordered pool of concrete model ids (bare engine ids or `<server>/<model>`), and
        **nothing checks them against the catalogue**: an id nothing hosts is accepted and simply never
        wins a request. A typo therefore creates a live routing object that quietly never serves, so read
        the returned `entries` back and treat a pool whose first entry answers nothing as a typo.
        """
        payload: dict[str, Any] = {
            "name": name, "strategy": strategy, "entries": entries, "share_scope": share_scope,
        }
        if share_user_ids is not None:
            payload["share_user_ids"] = share_user_ids
        if params is not None:
            payload["params"] = params
        data: dict[str, Any] = await self._call("POST", VIRTUAL_PATH, json=payload)
        return data

    async def update_virtual_profile(self, profile_id: int, strategy: str | None = None,
                                     entries: list[str] | None = None,
                                     share_scope: str | None = None,
                                     share_user_ids: list[int] | None = None,
                                     params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Edit a pool's strategy, members or sharing — owner or administrator, partial like a server PATCH.

        Omitted fields stay as they are. **There is no rename**: `name` is not on this route, so renaming
        means create-new-then-delete, which breaks any client config already sending the old
        `<owner>/<name>`.

        `entries` **replaces the whole pool** and keeps your order — the pool *is* the candidate list a
        strategy resolves — so "add one model" is a read-then-write, not a patch. `share_user_ids`
        likewise replaces the grant set, and is validated against live accounts before anything is
        written, so a rejected edit leaves both the fields and the previous grants untouched.
        """
        payload = {k: v for k, v in {
            "strategy": strategy, "entries": entries, "share_scope": share_scope,
            "share_user_ids": share_user_ids, "params": params,
        }.items() if v is not None}
        if not payload:
            raise LocalRefusal(
                "update_virtual_profile with no field changes nothing; pass at least one of "
                "strategy / entries / share_scope / share_user_ids / params"
            )
        data: dict[str, Any] = await self._call("PATCH", f"{VIRTUAL_PATH}/{profile_id}", json=payload)
        return data

    async def delete_virtual_profile(self, profile_id: int) -> None:
        """Tombstone a pool: it stops routing, the row and the name survive (204, idempotent).

        `<owner>/<name>` stops resolving on the next request — for its grantees too — while the row stays
        for history and its entries are kept so the tombstone reads recognisably. The `(owner, name)` slot
        is released, so the name can be created again. Re-deleting answers 204 again, where `PATCH` on the
        same id answers `410`.
        """
        await self._call("DELETE", f"{VIRTUAL_PATH}/{profile_id}")

    # ---- whole-config document (#297) ------------------------------------------------------
    async def export_config(self, fmt: str = "json") -> Any:
        """The declarative config document (#279, #253): runtime settings the router runs with,
        servers, virtual models, per-(server, model) prices and capability overlays.

        `fmt="yaml"` returns the document as text, which is what `GET /config?format=yaml` answers.
        Deliberately no secrets in it — no tunnel tokens, engine keys, client keys, admin tokens —
        and no request history or discovered-model rows: it is configuration, not a backup (#287).

        **The credential decides what is in it** (#336). An admin token is answered with the fleet and
        the runtime `settings` this router runs with; any other account's token is routed to
        `GET /config/account` instead and gets only that account's rows, with `scoped: true` and no
        `settings` key at all — instance settings are admin-only. Read `scoped` before treating a
        document as a whole-fleet export.
        """
        return await self._call("GET", await self._config_path(), params={"format": fmt},
                                raw=fmt != "json")

    async def import_config(self, document: Any, fmt: str = "json",
                            acknowledge_posture: bool = False,
                            restore: bool = False) -> dict[str, Any]:
        """Apply a config document: additive, idempotent, never destructive.

        `document` is the exported object for `fmt="json"`, or YAML text for `fmt="yaml"` — the body
        is sent verbatim and the route decides by `format`, exactly as a `curl -d "$DOC"` call does.
        `acknowledge_posture` rides as a query parameter and is **omitted when false**, so the
        default call cannot loosen `cookie_secure`, `allow_private_engine_urls` or
        `trusted_proxy_cidrs` (#279, #443): the permission belongs on the call, never in the document.
        The returned per-section counters are where a refused posture row shows up
        (`posture_skipped`), alongside `settings`, `servers_created`/`servers_updated`,
        `profiles_*`, `costs_*` and `capabilities_*`. A settings row this router refused is reported
        too, not only logged (#782): `settings_rows_skipped` with `settings_rows_skipped_reasons`
        naming each key and the sentence that refused it, and `settings_unchanged` counting the rows
        that landed on the value already in force — the difference between "twelve rows applied" on a
        box that already matched and on a cold one. Say which of those happened rather than
        summarising the call as "settings applied".

        `restore` is likewise sent only when true (#320). It lifts #243's two owner-boundary rules and
        nothing else — the reduce-only gate, which otherwise stops this call raising
        `max_concurrent`, revealing a hidden model, opening the nested-router gate or setting a
        preferred node type on a server the importing account does not own, and the price reservation
        that keeps a foreign model's **price** its owner's alone. Crossing that boundary is the
        caller's decision, so the answer reports what it crossed — `restore_applied` and
        `restore_rows`, one entry per foreign row that moved. Relay those numbers to the human
        rather than summarising the call as "config applied": each such row also writes itself into
        that server's edit history as `source=config_restore` (#285) and notifies its owner
        (#243), and a restore is not a licence to loosen a protection, so `acknowledge_posture`
        remains a separate flag (#286).

        **The credential decides which route answers** (#336). An admin token is posted to
        `/admin/api/v1/config`; any other account's token is posted to `/config/account`, which
        applies only that account's rows. A scoped import never touches the instance: it reports
        `scoped: true`, `settings_skipped` and `settings_keys` instead of applying `settings`, and
        counts foreign rows in `foreign_rows_skipped`/`foreign_rows` rather than writing them.
        `restore` has nothing to lift on that route, so it comes back as `restore_skipped` — a
        non-admin cannot reach another account's rows by asking. A document exported by an admin
        therefore applies only its own-account half when imported with a normal token; say so to
        the human instead of reporting a partial apply as a full one.
        """
        params: dict[str, Any] = {"format": fmt}
        if acknowledge_posture:
            params["acknowledge_posture"] = True
        if restore:
            params["restore"] = True
        if fmt == "yaml":
            if not isinstance(document, str):
                raise LocalRefusal(
                    "a yaml config document must be sent as text; pass format='json' with the "
                    "exported object instead"
                )
            content: str | None = document
            headers: dict[str, str] | None = {"Content-Type": "application/x-yaml"}
            body: dict[str, Any] | None = None
        else:
            if isinstance(document, str):
                raise LocalRefusal(
                    "a json config document must be the exported object, not a string; pass it "
                    "directly, or use format='yaml' for YAML text"
                )
            content = None
            headers = None
            body = document
        data: dict[str, Any] = await self._call("POST", await self._config_path(), json=body,
                                               params=params, content=content, headers=headers)
        return data
