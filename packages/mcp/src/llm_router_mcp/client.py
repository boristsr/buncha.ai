"""Thin admin-REST client behind the MCP tools (#62).

Wraps an ``httpx.AsyncClient`` pointed at a router instance and authenticated with a single
admin API token. All tool logic lives here so it can be exercised in-process against the ASGI
app (via ``httpx.ASGITransport``) without a live network transport, and reused verbatim by the
MCP server for a real (possibly remote) router.
"""
from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://localhost:8000"


class RouterAPIError(RuntimeError):
    """A router REST call returned a non-2xx response (FastAPI ``{"detail": ...}`` shape)."""

    def __init__(self, status_code: int, detail: Any) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"router API error {status_code}: {detail}")


class RouterClient:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @classmethod
    def from_env(cls) -> RouterClient:
        """Build a client from ``LLM_ROUTER_BASE_URL`` + ``LLM_ROUTER_ADMIN_TOKEN``."""
        base = os.environ.get("LLM_ROUTER_BASE_URL", DEFAULT_BASE_URL)
        token = os.environ.get("LLM_ROUTER_ADMIN_TOKEN", "")
        if not token:
            raise RuntimeError(
                "LLM_ROUTER_ADMIN_TOKEN is required: set it to an admin API token "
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
    ) -> Any:
        resp = await self._client.request(method, path, json=json, params=params)
        if resp.status_code == 204:
            return None
        if resp.status_code >= 400:
            try:
                detail: Any = resp.json()
            except ValueError:
                detail = resp.text
            raise RouterAPIError(resp.status_code, detail)
        return resp.json()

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
