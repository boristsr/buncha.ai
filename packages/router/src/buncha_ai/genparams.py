"""Per-model generation defaults: the shared rules for storing them (#150, #152).

A model's defaults are a JSON object of top-level request fields — sampling values like
``temperature`` or ``top_k``, and engine-specific extras like ``reasoning_effort`` or
``chat_template_kwargs``. The Model params page edits the *known* sampling knobs as structured
per-field inputs (#152): a blank field stores nothing and injects nothing; a typed value becomes
that model's default for requests that leave the field unset. Engine extras stay free-form JSON
in the page's collapsed advanced section, so the REST blob keeps its full generality.

One rule the two write doors share: what they store must be readable JSON (#754). A non-finite
number is refused rather than written, because `json.dumps` emits `NaN` and `Infinity` unquoted —
text `stored_params` reads back as "no defaults", so a save would report success while erasing the
row's defaults, and *apply* would hand that blob to every model on the server.

Three surfaces touch the blob and must agree on it:

- the Model params page merges its form fields with :func:`build_params`; the admin REST router
  stores a submitted object through :func:`parse_params_json`; both run the known-field
  validation in :func:`check_known_value`;
- the proxy dispatch reads it with :func:`stored_params` and injects it *fill-missing-only*:
  a field the requester sent is never overwritten;
- discovery never rewrites the column (the cost-column precedent), so a stored default
  survives health-check refreshes.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from .models import ServerModel, VirtualProfile

# A stored blob is small config, not payload: cap what a form or a REST update may write.
MAX_PARAMS_JSON_CHARS = 8192

# A number that cannot survive a JSON round-trip is not a value this router stores (#754).
# Python is generous on both ends and the generosity is invisible: `float("nan")` succeeds,
# `json.loads` accepts the bare literals `NaN` / `Infinity` / `-Infinity`, and `json.dumps`
# writes them back unquoted — text no JSON reader accepts. `stored_params` then behaves exactly
# as it does for any broken blob and returns "no defaults", so a save that answered *"Params
# updated"* stores nothing, the audit entry compares `{}` with `{}` and records no change, and
# `/apply` copies the unusable blob to every model on that server. Every range check is a
# comparison, so a bound cannot catch it either: `nan < min` and `nan > max` are both `False`.
# #666 ruled this for numeric settings and #667 for a config document; this is the same rule at
# the door that edits a model's defaults.
NON_FINITE_REASON = "NaN and infinity are not JSON, and a blob holding one stores no defaults at all"

# Fields that define *what* a request asks for. Generation defaults fill gaps in *how* the
# model generates; they must never replace the prompt content, the stream switch, the routing
# model, or a response chain — so a submitted blob naming one of these is refused, and an old
# blob that still contains one never injects it.
RESERVED_PARAM_KEYS = frozenset(
    {"model", "messages", "input", "prompt", "stream", "previous_response_id"}
)


class ParamsError(ValueError):
    """The submitted params cannot be stored; the message is user-facing."""


def _finite_error(label: str) -> ParamsError:
    return ParamsError(f"{label} must be a finite number ({NON_FINITE_REASON}).")


def _reject_constant(name: str) -> Any:
    """`json.loads`' `parse_constant` hook: refuse the literals where they are written (#754).

    Raising here rather than post-walking the parsed object is what covers a nested value
    (`{"chat_template_kwargs": {"x": NaN}}`) as cheaply as a top-level one, and it names the
    literal the caller actually typed.
    """
    raise ParamsError(f"Params must not contain {name} ({NON_FINITE_REASON}).")


@dataclass(frozen=True)
class ParamField:
    """One known sampling knob the params editor renders as a labelled input (#152).

    The guard ranges are *nonsense guards*, not engine-strict limits: they catch typos
    (``top_p: 1.5``, ``max_tokens: 0``, ``temperature: hot``) while staying inside what any
    mainstream OpenAI-compatible engine accepts. The engine still decides the final say.
    """

    key: str
    label: str
    kind: str  # "int" | "float" | "text"
    min: float | None = None
    max: float | None = None
    hint: str = ""

    def inputmode(self) -> str:
        return {"int": "numeric", "float": "decimal"}.get(self.kind, "text")


# Ordered exactly as the params form should present them (maintainer mockup order, #152).
KNOWN_PARAM_FIELDS: dict[str, ParamField] = {f.key: f for f in (
    ParamField("max_tokens", "Max tokens", "int", min=1,
               hint="Whole number, 1 or more. Blank leaves the engine's own cap in charge."),
    ParamField("temperature", "Temperature", "float", min=0.0, max=10.0,
               hint="Number 0–10 as a typo guard; most engines cap around 2."),
    ParamField("top_p", "Top p", "float", min=0.0, max=1.0, hint="Number between 0 and 1."),
    ParamField("top_k", "Top k", "int", min=0, hint="Whole number, 0 or more."),
    ParamField("min_p", "Min p", "float", min=0.0, max=1.0, hint="Number between 0 and 1."),
    ParamField("repetition_penalty", "Repetition penalty", "float", min=0.0, max=5.0,
               hint="Number 0–5; 1 is neutral (no penalty)."),
    ParamField("presence_penalty", "Presence penalty", "float", min=-5.0, max=5.0,
               hint="Number −5 to 5; 0 is neutral."),
    ParamField("frequency_penalty", "Frequency penalty", "float", min=-5.0, max=5.0,
               hint="Number −5 to 5; 0 is neutral."),
    ParamField("reasoning_effort", "Reasoning effort", "text",
               hint="Free text, spelled as your engine accepts it — e.g. none / minimal / low / medium / high."),
)}
KNOWN_PARAM_KEYS = frozenset(KNOWN_PARAM_FIELDS)


def _range_error(field: ParamField) -> ParamsError:
    lo, hi = field.min, field.max
    if lo is not None and hi is not None:
        span = f"between {lo:g} and {hi:g}"
    elif lo is not None:
        span = f"at least {lo:g}"
    else:
        span = f"at most {hi:g}"
    return ParamsError(f"{field.label} must be {span}.")


def check_known_value(key: str, value: Any) -> Any:
    """Validate one known field's value (already JSON-typed) and normalize its numeric kind.

    ``bool`` counts as a typo everywhere here — JSON ``true`` is never a sampling number.
    Unknown keys never reach this function; their validation is only the blob rules below.
    """
    field = KNOWN_PARAM_FIELDS[key]
    if field.kind == "text":
        if not isinstance(value, str) or not value.strip():
            raise ParamsError(f"{field.label} must be a non-empty string.")
        return value.strip()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParamsError(f"{field.label} must be a number.")
    # Before the range test, because a range test cannot see it: `nan < min` and `nan > max` are
    # both False, so a bounded field would accept NaN as comfortably as it accepts 0 (#754).
    if isinstance(value, float) and not math.isfinite(value):
        raise _finite_error(field.label)
    if field.kind == "int":
        if isinstance(value, float) and not value.is_integer():
            raise ParamsError(f"{field.label} must be a whole number.")
        value = int(value)
    else:
        value = float(value)
    if (field.min is not None and value < field.min) or (field.max is not None and value > field.max):
        raise _range_error(field)
    return value


def coerce_known_text(key: str, raw: str) -> Any:
    """Parse one SSR form input (always text) into the field's typed value."""
    field = KNOWN_PARAM_FIELDS[key]
    raw = (raw or "").strip()
    if field.kind == "text":
        return check_known_value(key, raw)
    try:
        value = int(raw) if field.kind == "int" else float(raw)
    except ValueError:
        raise ParamsError(
            f"{field.label} must be a number, or left blank for Default."
        ) from None
    return check_known_value(key, value)


def _parse_obj(raw: str) -> dict:
    """The shared blob gate: size cap, JSON object, no reserved keys, typed known fields."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    if len(raw) > MAX_PARAMS_JSON_CHARS:
        raise ParamsError(
            f"Params JSON is too large ({len(raw)} characters; the limit is "
            f"{MAX_PARAMS_JSON_CHARS})."
        )
    try:
        parsed = json.loads(raw, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ParamsError(f"Params must be a valid JSON object: {exc.msg}.") from exc
    if not isinstance(parsed, dict):
        raise ParamsError("Params must be a JSON object of field names to values.")
    reserved = sorted(k for k in parsed if k in RESERVED_PARAM_KEYS)
    if reserved:
        raise ParamsError(
            "These request fields cannot carry a default: " + ", ".join(reserved) + "."
        )
    for key in parsed.keys() & KNOWN_PARAM_KEYS:
        parsed[key] = check_known_value(key, parsed[key])
    return parsed


def _serialize(merged: dict[str, Any]) -> str:
    """The last gate before a blob is stored (#754): `allow_nan=False`.

    The doors above already refuse a non-finite number, so this should never fire. It stays
    because the alternative failure is silent rather than loud: an unwritable number would be
    written as unquoted `NaN`, read back by `stored_params` as "no defaults", and reported to the
    operator as a save that worked. A refusal here costs one message; the alternative costs a
    model's defaults and the audit row that would have named their loss.
    """
    try:
        return json.dumps(merged, allow_nan=False)
    except ValueError as exc:
        raise ParamsError(f"Params must contain only finite numbers ({NON_FINITE_REASON}).") from exc


def parse_params_json(raw: str) -> str:
    """Validate a submitted blob and return the canonical JSON text to store.

    Empty input clears the defaults (``"{}"``). Anything else must be a JSON object of at
    most ``MAX_PARAMS_JSON_CHARS`` characters, may not name a reserved request field, and a
    known sampling knob must carry a typed, in-range and finite value (#152, #754).
    """
    return _serialize(_parse_obj(raw))


def build_params(known_raw: dict[str, str], extras_json: str) -> str:
    """Merge the structured form fields with the advanced-JSON textarea into one stored blob (#152).

    A blank known field stores nothing — the key is absent, so injection skips it entirely.
    Extras run through the same blob gate; a known knob present in *both* sections is refused
    (edit it in one place), while a known knob present only in extras stays valid and later
    re-renders in its structured input, so old blobs migrate without an edit.
    """
    merged: dict[str, Any] = {}
    for key, raw in ((k, known_raw.get(k, "")) for k in KNOWN_PARAM_FIELDS):
        if (raw or "").strip():
            merged[key] = coerce_known_text(key, raw)
    for key, value in _parse_obj(extras_json).items():
        if key in merged:
            raise ParamsError(
                f"{KNOWN_PARAM_FIELDS[key].label} appears in both the fields above and the "
                "custom fields — edit it in one place."
            )
        merged[key] = value
    text = _serialize(merged)
    if len(text) > MAX_PARAMS_JSON_CHARS:
        raise ParamsError(
            f"Params are too large ({len(text)} characters; the limit is "
            f"{MAX_PARAMS_JSON_CHARS})."
        )
    return text


def stored_params(row: ServerModel | VirtualProfile | None) -> dict:
    """Read a candidate row's or virtual profile's stored defaults defensively.

    Routing must survive a broken blob (a hand-edited row, older data): a malformed or
    non-object value behaves as "no defaults", and reserved keys are dropped even if an old
    blob still holds them. A config error must never take a model off the road. Both
    ``ServerModel`` and ``VirtualProfile`` carry a ``params_json`` column; #992 added the
    latter so a profile can override a pool-wide default ahead of the answering model row.
    """
    if row is None:
        return {}
    try:
        parsed = json.loads(row.params_json or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {k: v for k, v in parsed.items() if k not in RESERVED_PARAM_KEYS}
