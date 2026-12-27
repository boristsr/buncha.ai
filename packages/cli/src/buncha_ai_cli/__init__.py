"""The buncha CLI: sign in to a buncha.ai router and manage it from a terminal (#977).

Commands: `login`, `logout`, `status`, `key list|new|revoke`, `token list|new|revoke`,
`model list`, `launch opencode|pi|codex`.

The scope is the maintainer's, from #977's sweep comments 29790 and 29791: the admin/user REST API
(a config token minted on the caller's own Tokens page, not an inference key), a standalone client
that installs on a user's machine without the router's code, and the API client shared with the MCP
server rather than duplicated. The login flow is ruled A — paste the token the user minted in the
browser, validated against `GET /admin/api/v1/me` and saved at 0600 — so it works over SSH and needs
no server-side change.

The version is the workspace's: `tests/test_docs_currency.py` refuses a pyproject whose number has
fallen behind the others.
"""
__version__ = "0.2.0"
