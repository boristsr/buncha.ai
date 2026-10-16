"""Multipart form bodies on the file-upload endpoints (§7).

`/v1/audio/transcriptions`, `/v1/audio/translations` and `/v1/images/edits` take
`multipart/form-data` with a binary file part. Like every other /v1 body these are
forwarded byte-for-byte, with one edit: the `model` field must go from the router's
namespaced public id (`server/model`) back to the engine's bare id.

Re-encoding the whole form is the obvious way to do that and the obvious way to corrupt
a binary part — new boundaries, new line endings, new transfer encodings. So we splice
the replacement value into the existing part in place: locate the part, replace only the
bytes between its header block and its terminator, leave everything else untouched.
When the part cannot be located unambiguously we report that instead of guessing.
"""
from __future__ import annotations

import re

# A simple (non-file) form field: the Content-Disposition line naming it, then the blank
# line that ends its header block. `name=` is quoted in practice; unquoted is tolerated.
_FIELD = re.compile(
    rb"Content-Disposition:\s*form-data;[^\n]*\bname=(?:\"model\"|model)[^\n]*\r?\n\r?\n",
    re.IGNORECASE,
)


def _value_span(raw: bytes) -> tuple[int, int] | None:
    """Byte offsets (start, end) of the `model` field's value, or None if it is absent.

    The value ends at the part terminator: the next boundary line, which always starts
    with a line break followed by `--`. A model id never contains a line break, so the
    earliest such match is the terminator.
    """
    match = _FIELD.search(raw)
    if match is None:
        return None
    start = match.end()
    ends = [pos for pos in (raw.find(b"\r\n--", start), raw.find(b"\n--", start)) if pos != -1]
    if not ends:
        return None
    return start, min(ends)


def form_model(raw: bytes) -> str | None:
    """The `model` form field's value, or None when the body has no such field."""
    span = _value_span(raw)
    if span is None:
        return None
    return raw[span[0]:span[1]].decode("utf-8", "replace").strip() or None


def rewrite_model(raw: bytes, model: str) -> bytes | None:
    """The body with the `model` field's value replaced by ``model``, or None if the
    field could not be located (in which case the caller must not forward a rewritten
    body — the namespaced id would reach the engine unchanged)."""
    span = _value_span(raw)
    if span is None:
        return None
    return raw[:span[0]] + model.encode("utf-8") + raw[span[1]:]
