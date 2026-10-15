"""OpenAI-format error envelope for router-generated errors (§7).

Keeps OpenAI SDKs working without special-casing the router. Upstream errors are
passed through unchanged elsewhere.
"""
from __future__ import annotations

from fastapi import Response
from fastapi.responses import JSONResponse


def openai_error(
    status: int,
    message: str,
    err_type: str,
    code: str | None = None,
    param: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = {"error": {"message": message, "type": err_type, "param": param, "code": code}}
    return JSONResponse(body, status_code=status, headers=headers)


class OpenAIAPIError(Exception):
    """Raised inside routing to short-circuit with an OpenAI-format response."""

    def __init__(self, status: int, message: str, err_type: str,
                 code: str | None = None, param: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.err_type = err_type
        self.code = code
        self.param = param
        self.headers = headers

    def to_response(self) -> Response:
        return openai_error(self.status, self.message, self.err_type,
                            self.code, self.param, self.headers)
