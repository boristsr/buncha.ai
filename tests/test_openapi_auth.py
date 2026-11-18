"""#58: the admin REST API must advertise Bearer auth in the OpenAPI schema.

An AI agent reading ``/openapi.json`` has to be able to discover that admin routes
need ``Authorization: Bearer <admin token>``. Before #58 the schema advertised no
security scheme at all (auth was a manual header read), so agents could not
self-serve. These tests lock the schema contract.
"""
from __future__ import annotations

from llm_router.main import app


def _schema() -> dict:
    return app.openapi()


def _bearer_names(schema: dict) -> set[str]:
    schemes = schema.get("components", {}).get("securitySchemes", {})
    return {
        name
        for name, spec in schemes.items()
        if spec.get("type") == "http" and spec.get("scheme") == "bearer"
    }


# Representative admin REST operations across every mounted admin router. Each
# depends (transitively) on get_current_user, so all must advertise the bearer.
ADMIN_OPS = [
    ("get", "/admin/api/v1/me"),
    ("get", "/admin/api/v1/servers"),
    ("post", "/admin/api/v1/servers"),
    ("get", "/admin/api/v1/servers/{server_id}"),
    ("patch", "/admin/api/v1/servers/{server_id}"),
    ("delete", "/admin/api/v1/servers/{server_id}"),
    ("post", "/admin/api/v1/servers/{server_id}/enable"),
    ("post", "/admin/api/v1/servers/{server_id}/disable"),
    ("post", "/admin/api/v1/servers/{server_id}/revoke"),
    ("post", "/admin/api/v1/servers/{server_id}/regenerate-token"),
    ("get", "/admin/api/v1/servers/{server_id}/models"),  # #99
    ("post", "/admin/api/v1/servers/{server_id}/benchmark"),  # #413
    ("get", "/admin/api/v1/tokens"),
    ("post", "/admin/api/v1/tokens"),
    ("get", "/admin/api/v1/settings"),
    ("put", "/admin/api/v1/settings"),
    ("get", "/admin/api/v1/keys"),
    ("post", "/admin/api/v1/keys"),
    ("get", "/admin/api/v1/keys/{key_id}/snippets"),  # #123
    ("get", "/admin/api/v1/virtual"),
    ("get", "/admin/api/v1/users"),
    ("get", "/admin/api/v1/users/{user_id}/edits"),  # #288
    ("get", "/admin/api/v1/models"),
    ("delete", "/admin/api/v1/models/{row_id}/cost"),  # #229
    ("post", "/admin/api/v1/invite-codes/{code}/expire"),  # #240
    ("get", "/admin/api/v1/analytics/summary"),
    ("get", "/admin/api/v1/analytics/dashboard"),  # #120
    ("get", "/admin/api/v1/analytics/queue"),  # #314
]


def test_openapi_advertises_a_bearer_scheme():
    names = _bearer_names(_schema())
    assert names, "OpenAPI schema advertises no HTTP bearer security scheme"


def test_admin_operations_reference_the_bearer_scheme():
    schema = _schema()
    names = _bearer_names(schema)
    assert names
    paths = schema["paths"]
    for method, path in ADMIN_OPS:
        op = paths.get(path, {}).get(method)
        assert op is not None, f"{method.upper()} {path} missing from the schema"
        security = op.get("security")
        assert security, f"{method.upper()} {path} advertises no security requirement"
        referenced = {key for option in security for key in option}
        assert referenced & names, (
            f"{method.upper()} {path} does not reference the bearer scheme "
            f"(references {sorted(referenced)})"
        )


def test_proxy_v1_does_not_advertise_the_admin_bearer_scheme():
    # /v1 authenticates with client keys (require_client_key), not admin tokens.
    schema = _schema()
    names = _bearer_names(schema)
    op = schema["paths"].get("/v1/chat/completions", {}).get("post", {})
    referenced = {key for option in op.get("security", []) for key in option}
    assert not (referenced & names), (
        f"/v1/chat/completions must not require the admin bearer scheme (got {sorted(referenced)})"
    )
