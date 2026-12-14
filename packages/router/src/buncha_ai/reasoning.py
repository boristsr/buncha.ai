"""Per-model reasoning-effort levels: which settings a model's chat template takes, and who said so.

#501 reads the levels off an engine (`/props chat_template_caps`); this module gives them somewhere to
live. One `ServerModel` column, `reasoning_levels_json`, holds a small typed blob with provenance
inside it::

    {"levels": ["low", "medium", "xhigh"], "default": "xhigh",
     "rejected": ["minimal"], "source": "engine-read"}

Three things that decision cost, recorded here because each was argued on #502 and a reader of the
column will otherwise re-litigate it:

* **Not a capability flag.** `capabilities.py` is boolean-shaped end to end — `parse_flags` drops
  non-bools, `validate_flags` refuses them, `merge_views` aggregates over boolean keys. A list inside
  that map means every one of those grows a second type, and "which levels" is a list.
* **No `off` field.** llama.cpp's own probe (#32763, 2026-11-21) made `none` a probed candidate that
  is passed through when supported, so on any build since then an off-spelling appears *in the level
  list* — `Cohere2MoE` answers `["none"]` alone. A stored `off` would be a second place for the same
  fact to disagree with the list, so it is derived: `ReasoningLevels.supports_off`.
* **`rejected` is stored, not discarded.** It is the list of candidates the template *raises on*,
  which is the distinction the request log cannot make: a level the engine ignored and a level the
  engine 400s on both arrive as a completed request with a strange answer.

Provenance decides precedence, and it follows the rule the fleet already runs on for capabilities
(#64): **the operator's word beats the engine's read**, `declared` > `engine-read` > absent, and an
absent blob means *unknown*, never *none*. Discovery rewrites the blob only when the stored one is not
`declared`, so a declaration survives every health cycle — the params/cost-column precedent, and the
reason `params_json` is never touched here.

Levels are **per model, not per server**: a Strata box swaps its resident model and its effort table
is rewritten with the family, so two models on one machine can answer differently.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .models import ServerModel

# A stored blob is config, not payload. Eleven level names at six characters each is a generous model
# template's whole vocabulary, so an order of magnitude above that is bound enough to stop a form or a
# REST client writing garbage into a row a router reads on every request.
MAX_LEVELS_JSON_CHARS = 2048

# The two names a blob may carry as its provenance. `engine-read` is #501's read of the engine's own
# `chat_template_caps`; `declared` is an operator's word on the model card, and outranks it.
SOURCE_ENGINE = "engine-read"
SOURCE_DECLARED = "declared"

# The one spelling of "thinking off" a level list can contain (#502). Named here rather than repeated
# as a literal, because the picker rule that reads it (#503) has to agree with the property that
# derives it, and a second copy of the word is a second thing to disagree about.
OFF_LEVEL = "none"
LEVEL_SOURCES = (SOURCE_ENGINE, SOURCE_DECLARED)

# A level name is a slug: a template's effort spelling, lowercased. Bounded in length and in count so
# a hand-edited blob cannot grow the row past the character bound through key count alone.
MAX_LEVELS = 32
MAX_LEVEL_NAME_CHARS = 32

# The blob's own key set. Anything else in a submitted object is a mistake worth refusing rather than
# a key nobody will ever read back (#64's discipline: an unknown name stores a fact no reader knows).
# `source` is deliberately absent: provenance is decided by whichever route writes the blob, so a
# caller that names it is refused rather than quietly overruled.
_LEVEL_BLOB_KEYS = frozenset({"levels", "default", "rejected"})


class ReasoningError(ValueError):
    """The submitted levels cannot be stored; the message is user-facing."""


@dataclass(frozen=True)
class ReasoningLevels:
    """One model row's thinking-levels picture, with the reader's two derived questions answered.

    `levels` keeps the order the source gave: llama.cpp sorts lowest → highest and collapses levels
    that render identically to the highest name, so the order *is* the answer a picker should show.
    An empty `levels` with a `source` is a real answer — "this template takes none" — while an absent
    blob parses to this dataclass with `source` None, which is *nothing known*.
    """

    levels: list[str] = field(default_factory=list)
    default: str | None = None
    rejected: list[str] = field(default_factory=list)
    source: str | None = None

    def is_empty(self) -> bool:
        """Nothing known at all: the state a row is in before any read or declaration."""
        return not self.levels and not self.rejected and self.default is None and self.source is None

    @property
    def known(self) -> bool:
        """Whether this row carries an answer, as opposed to the absence of one."""
        return self.source is not None

    @property
    def supports_off(self) -> bool:
        """Whether the template takes an off-spelling (#502: derived, never stored).

        `none` is a level like any other on an engine since llama.cpp #32763, so the list already says
        it. A caller that renders a "thinking off" toggle asks this rather than reading a second field.
        """
        return OFF_LEVEL in self.levels


def parse_levels(raw: str | None) -> ReasoningLevels:
    """Read a stored blob back, tolerantly.

    Tolerant on purpose, like `parse_overlay`: a column can hold a blob an older build wrote, or one a
    hand edit damaged, and a router that cannot read it must still serve the model. A key of the wrong
    type contributes nothing rather than raising, and an unparseable blob is the same silence as an
    absent one — *nothing known*, not *none*.
    """
    if not raw:
        return ReasoningLevels()
    try:
        blob = json.loads(raw)
    except (ValueError, TypeError):
        return ReasoningLevels()
    if not isinstance(blob, dict):
        return ReasoningLevels()
    source = blob.get("source")
    if not isinstance(source, str) or source not in LEVEL_SOURCES:
        source = None
    default = blob.get("default")
    default = default.strip() if isinstance(default, str) and default.strip() else None
    return ReasoningLevels(
        levels=_clean_names(blob.get("levels")),
        default=default,
        rejected=_clean_names(blob.get("rejected")),
        source=source,
    )


def _clean_names(raw: object) -> list[str]:
    """Level names from a submitted or stored value: strings only, stripped, deduped, order kept."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue  # a number or a nested object is not a level name; the rest is still readable
        name = item.strip()
        if not name or name in out:
            continue
        out.append(name)
    return out[:MAX_LEVELS]


def levels_json(
    levels: list[str] | None,
    default: str | None,
    rejected: list[str] | None,
    source: str,
) -> str:
    """Serialize a blob with stable key order, so an unchanged verdict does not churn the row.

    `rejected` is written only when there is one, and `default` only when there is one: an empty list
    is not the same fact as an absent list (llama.cpp fills `reasoning_effort_rejected` only once at
    least one level rendered), and the blob should not pretend the two are interchangeable.
    """
    blob: dict[str, Any] = {"levels": list(levels or [])}
    if default:
        blob["default"] = default
    if rejected:
        blob["rejected"] = list(rejected)
    blob["source"] = source
    return json.dumps(blob, separators=(",", ":"), sort_keys=True)


def validate_levels(blob: object, *, field: str = "reasoning") -> dict[str, Any]:
    """Validate a submitted blob strictly, and return it normalized for storage.

    This is the write-side check, so unlike `parse_levels` it refuses rather than ignores: a typo in a
    level name is a menu a picker will offer and the engine will 400 on, which is the exact failure
    #502 exists to remove. Accepted shape is `{levels?, default?, rejected?}`; `source` is not accepted
    from a caller — the route that decides provenance sets it. A present `levels` may be empty, because
    "this template takes no levels" is a fact worth storing; removing the key is the weaker "unknown".
    """
    if not isinstance(blob, dict):
        raise ReasoningError(f"{field} must be an object of levels, not {type(blob).__name__}")
    unknown = set(blob) - _LEVEL_BLOB_KEYS
    if unknown:
        raise ReasoningError(
            f"{field} has unknown key(s): {', '.join(sorted(unknown))} "
            f"(accepted: levels, default, rejected; source is set by the route, not by a caller)"
        )
    out: dict[str, Any] = {}
    if "levels" in blob:
        names = _validated_names(blob["levels"], field="levels", where=field)
        if len(names) > MAX_LEVELS:
            raise ReasoningError(
                f"{field}.levels has {len(names)} names, at most {MAX_LEVELS} are stored"
            )
        out["levels"] = names
    if "rejected" in blob:
        names = _validated_names(blob["rejected"], field="rejected", where=field)
        if len(names) > MAX_LEVELS:
            raise ReasoningError(
                f"{field}.rejected has {len(names)} names, at most {MAX_LEVELS} are stored"
            )
        out["rejected"] = names
    if "default" in blob:
        raw = blob["default"]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            out["default"] = None  # an explicit null clears the default and keeps the menu
        elif isinstance(raw, str):
            out["default"] = raw.strip()
        else:
            raise ReasoningError(f"{field}.default must be a level name or null")
        # A default the menu does not contain is a value a picker cannot render and an engine may
        # refuse, so it is refused on the way in rather than discovered by a client at request time.
        if out.get("default") and "levels" in out and out["default"] not in out["levels"]:
            raise ReasoningError(
                f"{field}.default {out['default']!r} is not one of {field}.levels"
            )
    return out


def _validated_names(raw: object, *, field: str, where: str) -> list[str]:
    """A level list from a caller: real strings, slug-shaped, deduped, order kept."""
    if not isinstance(raw, list):
        raise ReasoningError(f"{where}.{field} must be a list of level names")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ReasoningError(f"{where}.{field} must be level names as strings, not numbers or objects")
        name = item.strip()
        if not name:
            continue
        if len(name) > MAX_LEVEL_NAME_CHARS:
            raise ReasoningError(
                f"{where}.{field} name is too long ({len(name)} chars, max {MAX_LEVEL_NAME_CHARS})"
            )
        if name in out:
            continue
        out.append(name)
    return out


def levels_size_ok(blob: str) -> None:
    """Refuse a blob above the bound, rather than truncating a model's menu."""
    if len(blob) > MAX_LEVELS_JSON_CHARS:
        raise ReasoningError(
            f"reasoning levels are too large ({len(blob)} chars, max {MAX_LEVELS_JSON_CHARS})"
        )


def stored_levels(row: ServerModel) -> ReasoningLevels:
    """The levels routing or a card should use for one model row."""
    return parse_levels(row.reasoning_levels_json)


def levels_from_template_caps(raw: object) -> ReasoningLevels | None:
    """Turn #501's `template_caps` into an engine-read blob, or None when it says nothing.

    The two list-valued keys of `chat_template_caps` are the whole content: `reasoning_effort_levels`
    is the menu, `reasoning_effort_rejected` is what the template raises on. A props object carrying
    only the boolean flags (#501 measured Strata 0.1.65 doing exactly that) yields None — *nothing
    learned*, which leaves a stored blob alone rather than clearing a real menu with an empty one.
    """
    if not isinstance(raw, dict):
        return None
    levels = _clean_names(raw.get("reasoning_effort_levels"))
    rejected = _clean_names(raw.get("reasoning_effort_rejected"))
    if "reasoning_effort_levels" not in raw and not levels:
        return None
    return ReasoningLevels(levels=levels, rejected=rejected, source=SOURCE_ENGINE)


def declared_levels_json(blob: object) -> str:
    """Validate a caller's declaration of levels and serialize it as the stored blob.

    This is the one place the *declaration* rule lives, because two surfaces accept one and must not
    drift: `PATCH /admin/api/v1/model-capabilities/{row}` and a `model_capabilities` entry in a config
    document (#144's round-trip). Both are the operator speaking, so both get the same three rules —
    the blob **replaces** what the row held rather than merging into it, `{}` is the only clear (back to
    *unknown*, which hands the column to an engine read on the next cycle that learns one), and
    provenance is set here to `declared`, since writing at all *is* the declaration.

    `levels` is required unless the object is empty: a declared default with no menu is exactly the
    half-fact #502 exists to remove — a picker offers the level and the engine answers `400`.
    """
    checked = validate_levels(blob, field="reasoning")
    if checked and "levels" not in checked:
        raise ReasoningError(
            "reasoning.levels is required when declaring levels (send {} to clear them)"
        )
    stored = "{}" if not checked else levels_json(
        checked.get("levels", []), checked.get("default"), checked.get("rejected"), SOURCE_DECLARED
    )
    levels_size_ok(stored)
    return stored


def offered_levels(rows: list[ServerModel]) -> tuple[list[str], bool]:
    """The thinking levels one advertised id may offer a client, and whether thinking can be off.

    Returns `(menu, off)` — the menu in the engine's own spellings with the off-spelling removed,
    and `off` saying whether that spelling is evidenced on **every** host serving the id. An empty
    menu means *nothing to offer*, which a caller leaves out of its config rather than writing as an
    empty list, because an empty list reads to a client as "this model takes no thinking levels" —
    an answer about the model, not the absence of one.

    #502 stores a menu per model row, but a client's id is not always one row: a bare id hosted on
    several servers, or a virtual profile's pool, spreads it over machines whose templates answer
    differently. The client cannot choose which machine its request lands on — routing does not ask
    it — so the only menu it is safe to offer is the one every host accepts. Offering `#medium` because
    *one* host takes it is a variant the other host refuses, the exact half-fact #502 exists to stop,
    except this time advertised by the picker itself. `advertised_view`'s capability rule used to be
    the opposite of this and could not be reused; #800 moved that rule to this same intersection, but
    a menu is a list with an off-spelling rather than a boolean, so this helper stays separate.

    A host that has said nothing withdraws the menu rather than being skipped, for #64's reason:
    absence is unknown, not agreement, and skipping unknown rows would promise a level on behalf of a
    machine that may raise on it. That is strict — one unprobed box suppresses thinking variants
    across a whole pool — and it fails in the cheaper direction: the client loses a variant it might
    have used, rather than sending a request the engine refuses.
    """
    if not rows:
        return [], False
    views = [stored_levels(row) for row in rows]
    if any(not view.known for view in views):
        return [], False
    refused = {name for view in views for name in view.rejected}
    menu = list(views[0].levels)
    for view in views[1:]:
        menu = [name for name in menu if name in view.levels]
    menu = [name for name in menu if name not in refused]
    # `off` is read *before* the off-spelling is removed from the menu. Being in `menu` at this
    # point already means every host lists it and no host rejects it — that is what the two filters
    # above just enforced — so no separate per-host check is needed.
    off = OFF_LEVEL in menu
    menu = [name for name in menu if name != OFF_LEVEL]
    return menu, off


def levels_phrase(levels: ReasoningLevels) -> str:
    """One menu as a phrase for an audit sentence, naming who said it.

    Used by both write surfaces — the REST PATCH and a config document import — so an owner reading
    their trail sees one wording rather than two that have to be compared. Provenance is in the
    phrase because the two ends of a change can differ in *kind*, not just in content: moving from an
    engine's own menu to an operator's list is not the event "the menu was corrected", and the owner
    has to be able to tell which one happened. An unknown row reads as *nothing declared*, never as an
    empty list, so "no levels" and "nothing said" stay as distinct here as the column keeps them.
    """
    if not levels.known:
        return "nothing declared"
    menu = ", ".join(levels.levels) if levels.levels else "no levels"
    return f"{menu} (from {levels.source})"


def levels_view(levels: ReasoningLevels) -> str:
    """One line for a card: the menu, its default, and who said it."""
    if not levels.known:
        return ""
    parts = [", ".join(levels.levels) if levels.levels else "no levels"]
    if levels.default:
        parts.append(f"default {levels.default}")
    if levels.rejected:
        parts.append(f"refuses {', '.join(levels.rejected)}")
    parts.append(levels.source or "unknown source")
    return " · ".join(parts)
