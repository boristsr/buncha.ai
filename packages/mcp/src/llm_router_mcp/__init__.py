"""MCP server that exposes the LLM Router admin API as agent tools (#62).

A thin, token-authenticated client over the documented admin REST API, surfaced as
Model Context Protocol tools so an AI agent can configure a live inference server
(register a server, connect its tunnel, confirm it is routable) using only MCP tools
and a single admin API token.
"""
