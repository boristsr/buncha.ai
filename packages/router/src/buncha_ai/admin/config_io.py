"""Config export/import as plain JSON or YAML (§10.2, §16.8).

The exported document is the *configuration* surface an operator or AI agent drives:
runtime settings overrides, server definitions (non-secret fields only), virtual-model
profiles, per-model prices, and per-model capability declarations (#64). Secrets (password
hashes, client keys, tunnel tokens, upstream API keys) and ephemeral state (logs, metrics,
pins, response state) are never exported — importing regenerates tunnel tokens and leaves
accounts/keys to their own APIs. Import is idempotent and additive: it creates missing
entries and updates mutable fields, never deletes.

One runtime setting is a credential rather than a preference — ``notify_gotify_token`` (#325).
It is dropped from the export rather than masked, because a masked placeholder would then be
refused on the way back in and break the export/edit/import cycle; and a document that *names*
that key is refused whole, before any section is applied, so a partial import cannot leave an
operator thinking the file was applied. The first-boot seed is the exception: ``data/config.yaml``
is written on the machine it seeds, so naming the token there encrypts and applies it like any
other stored credential would.

The same builder/section-appliers also seed the system on first boot from ``data/config.yaml``.
"""
from __future__ import annotations

import json
import math
from dataclasses import replace
from enum import Enum
from typing import Any

import yaml
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import share_windows
from ..auth.tokens import generate_tunnel_token, hash_token
from ..capabilities import (
    CAP_KEYS,
    PROBE_OWNED_KEYS,
    CapabilitiesError,
    overlay_json,
    overlay_scopes,
    overlay_size_ok,
    parse_overlay,
    validate_declared_context_length,
    validate_flags,
    validate_protocol_map,
)
from ..command import tunnel_router_url_insecure
from ..config import get_settings
from ..db import get_session_factory
from ..genparams import ParamsError, parse_params_json, stored_params
from ..logging_config import get_logger
from ..models import (
    EDIT_SOURCE_CONFIG_IMPORT,
    EDIT_SOURCE_CONFIG_RESTORE,
    ConnectMode,
    ModelAccessMode,
    NodeType,
    Server,
    ServerModel,
    Setting,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
    utcnow,
)
from ..names import SLUG_HINT, is_slug
from ..notify import ConfigPostureChanged, emit
from ..proxy.discovery import (
    NESTED_REFUSED,
    NESTED_REFUSED_NOTICE,
    nested_router_verdict,
)
from ..proxy.ssrf import (
    EngineUrlVerdict,
    note_insecure_transport,
    validate_engine_url,
    validate_tunnel_engine_url,
)
from ..reasoning import (
    SOURCE_DECLARED,
    ReasoningError,
    ReasoningLevels,
    declared_levels_json,
    levels_phrase,
    parse_levels,
)
from ..schemas.admin import ModelCostUpdate, ServerCreate, VirtualProfileCreate
from ..settings_runtime import (
    POSTURE_SETTINGS,
    SECRET_RUNTIME_SETTINGS,
    SettingPolicyError,
    credential_in_document,
    credential_keys_in_document,
    defaults,
    exportable_overrides,
    get_runtime_overrides,
    posture_loosening,
    posture_refusal,
    set_runtime_setting,
)
from .name_checks import (
    active_profile_by_name,
    active_server_by_name,
    fold_name,
    server_name_taken,
)
from .server_authority import (
    PRICE_FIELDS,
    PRICE_RULE,
    RESTORE_RULE,
    ServerChanges,
    describe,
    describe_capability_changes,
    describe_price_changes,
    record_edit,
    snapshot,
    split_import_changes,
)
from .sharing import scope_narrowing_ok, sharing_widen_check

# #253: version 2 gives a model price the server it belongs to. Version 1 collected prices by bare
# model id across every server hosting that id, so two hosts of one id could export only one
# number — whichever row was read last won, and a tombstoned row could be that winner — and the
# importer wrote that single number onto every row carrying the id, live rows included. A version-1
# document is still read as fleet-wide, because it has no server to attribute its number to and
# inventing one would be worse: the version field is what tells a reader which shape a file is.
CONFIG_VERSION = 2


class ConfigRefusal(ValueError):
    """A whole config document is refused before anything is applied (#325).

    The per-section counters are the normal way an import reports a partial result, and that is right
    for rows this router cannot attach yet. A credential is different: half-importing a document that
    carries one would leave an operator believing the file was applied, and the value it names is one
    no file may hold. So the refusal is raised, the route answers 422, and nothing moved.
    """


# Each section's shape as `GET /config` writes it (#656). The pair is what a reader needs to fix a
# document: a refusal that only says "wrong" leaves them guessing whether `servers` wanted an object
# or a list, and the export they are holding is the answer.
CONFIG_SECTION_SHAPES: tuple[tuple[str, str, type], ...] = (
    ("settings", "an object", dict),
    ("servers", "a list", list),
    ("virtual_profiles", "a list", list),
    ("model_costs", "a list", list),
    ("model_capabilities", "a list", list),
)


def malformed_sections(cfg: dict[str, Any]) -> list[tuple[str, str, str]]:
    """The named sections of a config document that are present but the wrong shape (#656).

    Each entry names the section, the shape it must be, and the Python type found. `None` and an
    absent key are both "this document says nothing about that section", which every applier already
    reads as a no-op, so neither is reported here — a validator that rejected them would refuse the
    export this router writes for a section it had nothing to say about.

    A wrong shape is checked rather than tolerated for two reasons the code makes concrete. A list
    where `settings` wanted an object reaches `(section or {}).items()` and raises `AttributeError`,
    which the route answers 500 for and the first-boot seed answers with a router that does not
    start. A dict where a list section wanted a list iterates its **keys**, so every entry misses the
    `isinstance(entry, dict)` guard each applier has and is skipped in silence: the import answers 200,
    reports no skip counter, and applies nothing. Refusing at the boundary is the only answer that is
    right for both.
    """
    bad: list[tuple[str, str, str]] = []
    for name, expected, kind in CONFIG_SECTION_SHAPES:
        value = cfg.get(name)
        if value is not None and not isinstance(value, kind):
            bad.append((name, expected, type(value).__name__))
    return bad


def section_shape_refusal(cfg: dict[str, Any]) -> str | None:
    """The sentence for a config document with sections of the wrong shape, or None (#656).

    One document can carry two mistakes, so every offending section is named: a caller who fixes the
    one reported and re-posts is being charged a round trip for the other.
    """
    bad = malformed_sections(cfg)
    if not bad:
        return None
    details = "; ".join(f"`{name}` is a {found}, not {expected}" for name, expected, found in bad)
    return (
        f"Config document sections are the wrong shape: {details}. Nothing in this document was "
        "applied; `GET /config` shows what each section looks like."
    )


def _bool_flag(value: Any) -> bool:
    """A switch field's cast, written as a function so the door can refuse what it cannot mean (#787).

    `bool()` never raises: `bool("false")`, `bool("no")` and `bool("off")` are each True, so an entry
    that quotes a boolean — or interpolates one from an env file, where every value is a string — made
    `single_model_mode: "false"` turn the flag ON, and #255's ownership stamp then kept the fingerprint
    cycle from ever correcting it. Same on #296's nesting gate and #439's residency holds. The applier's
    cast stays a plain truth test; naming it here is what lets `entry_value_problems` refuse the
    ambiguous spellings before it runs.
    """
    return bool(value)


def _name_list(value: Any) -> list[str]:
    """A list-of-model-names field's cast, for the same reason (#787).

    Two failures the inline comprehensions produced. A scalar reached `for x in value` and raised
    `TypeError`, which is neither of the exceptions #658's door catches, so `model_selection: 5` and
    `entries: 5` answered 500 on both import doors — and, reached from the seed, `Application startup
    failed. Exiting.` A string iterated as its characters, so `model_selection: "abc"` ruled the
    one-letter names `a`, `b`, `c` in or out on that machine, and a pool gained three members named
    `a`, `b`, `c` that no engine hosts.

    An item that is a `{model: …}` map is the shape `_profile_entries` reads on the way out, so it is
    read as that name rather than `str()`-ed into a model literally called `{'model': 'qwen'}`, which
    matches nothing and answers every request with a route gap. Anything else contributes nothing: the
    door has already refused it, and an applier reached past the door must not invent a model name.
    """
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("model")
        if isinstance(item, str) and item.strip():
            names.append(item)
    return names


def _is_bool_spelling(value: Any) -> bool:
    """Whether a switch field's value says true or false without the router guessing.

    A real boolean; the two numbers `bool()` already reads as false and true; and an empty string,
    which the appliers treat as false today. YAML's unquoted `yes`/`no`/`on`/`off` arrive as real
    booleans, so they are not affected. A word is refused rather than parsed: `"false"` and `"no"`
    mean the opposite of what `bool()` does with them, and a document cannot be blamed for the
    difference once the answer is a 422 that says `true or false`.
    """
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return value in (0, 1)
    if isinstance(value, str):
        return not value.strip()
    return False


def _is_name_list(value: Any) -> bool:
    """Whether a model-name list field is a list of names, item by item (#787).

    The scalar half is the crash; the item half is the garbage. A blank item is refused rather than
    dropped the way the create path dropped it silently: #334 ruled the same for a blank capability
    flag, and an entry whose `- ` line YAML read as `null` is a typo the caller can only fix if the
    answer names it. An empty list stays valid — `"entries": []` is #301's statement that the pool is
    empty, not an omission.
    """
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, dict):
            item = item.get("model")
        if not isinstance(item, str) or not item.strip():
            return False
    return True


def _windows_entry(entry: dict[str, Any]) -> str | None:
    """#693: a `share_windows` entry key as the stored blob, or `None` when the entry says nothing.

    Presence is the whole distinction: `"share_windows": []` is the statement "this server has no
    schedule" (the widest thing the field can hold), while a key the document does not carry is not a
    proposal at all and must leave the row's windows alone — the same rule #301 set for `"entries": []`
    on a pool. Values were refused by `entry_value_problems` before anything applied, so what reaches
    here parses; the tolerant cast is still used so the first-boot seed cannot be bricked by a window
    this door never saw (#658).
    """
    if "share_windows" not in entry or entry["share_windows"] is None:
        return None
    return json.dumps(_share_window_list(entry["share_windows"]))


class _ParamsObject:
    """Marker kind for a virtual profile's `params` mapping (#992): validated by the shared
    generation-params rules rather than a plain cast, so reserved keys, bad ranges and non-finite
    numbers are refused at the document door just as at REST/SSR."""


def _is_params_object(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    try:
        parse_params_json(json.dumps(value))
    except (ParamsError, TypeError, ValueError):
        return False
    return True


def _is_share_window_list(value: Any) -> bool:
    """Whether a #693 `share_windows` value is a list of windows, item by item.

    Same division of labour as `_is_name_list`: the door refuses what the applier would otherwise read
    as an empty list, which for this field is the widest answer it can give — an unreadable window
    dropped in silence would leave a machine the owner narrowed shared around the clock. So the door is
    strict about every item: a list of objects, each with at least one weekday number and two `HH:MM`
    times, and no more than `share_windows.MAX_WINDOWS` of them.
    """
    if not isinstance(value, list):
        return False
    if any(not isinstance(item, dict) for item in value):
        return False
    return share_windows.windows_payload_ok(value)


def _share_window_list(value: Any) -> list[dict[str, Any]]:
    """The applier's cast: a `share_windows` value as canonical payloads, unreadable items dropped.

    Never raises — an applier reached past the door (the first-boot seed, an older caller) must not take
    the route or the boot down, which is #658's whole argument. The door has refused what it refuses;
    what is left is normalised through `share_windows`, so `start: 540` and `start: "09:00"` arrive at
    the same stored blob and a schedule the router exported re-imports byte-identically.
    """
    if not isinstance(value, list):
        return []
    out: list[dict[str, Any]] = []
    for item in value:
        try:
            window = share_windows.parse_window_payloads([item])[0]
        except (share_windows.WindowError, IndexError, TypeError):
            continue
        out.append(window.to_payload())
    return out[: share_windows.MAX_WINDOWS]


class _TextLength:
    """A kind marker for a text field the typed REST door bounds by length (#788).

    Not a cast: `str(entry.get("name"))` accepts anything, so the door has nothing to catch and the
    importer used to store a 300-character server slug while `POST /servers` refused the same entry
    with `String should have at most 120 characters`. The maximum is read off the schema the other
    door validates against rather than repeated here, because the importer's job is to honour the
    bound that door already has and two copies of a number are two numbers that can drift. Note the
    #1014 unifies the server and pool name bounds at `names.MAX_NAME_LEN` (120), which is still
    read from the schema rather than repeated here.
    """

    def __init__(self, schema: Any, schema_field: str) -> None:
        info = schema.model_fields[schema_field]
        limits = [getattr(m, "max_length", None) for m in info.metadata]
        self.max_length = next((m for m in limits if m), 120)



class _WholeNumberRange:
    """A kind marker for an integer field the typed REST door bounds by **value** (#697).

    The cast here is the applier's own `int()`, so it is still what the drift guard in
    `tests/test_config_entry_values.py` looks for — `__name__` stays `int` for that reason. What the
    cast cannot see is the range: `int("-1")` parses and the applier stores it, and since #697 a
    cap that is not positive means **no ceiling at all** rather than the 1 the scheduler used to
    clamp it to. So a minus typed into `data/config.yaml` would open a machine its owner capped,
    while `POST /admin/api/v1/servers` refuses that same value. The bounds are read off the schema
    the other door validates against, never repeated here: two copies of a number are two numbers
    that can drift.
    """

    __name__ = "int"  # the cast this kind stands for; the drift guard reads it

    def __init__(self, schema: Any, schema_field: str) -> None:
        info = schema.model_fields[schema_field]
        self.ge = next((m.ge for m in info.metadata if getattr(m, "ge", None) is not None), None)
        self.le = next((m.le for m in info.metadata if getattr(m, "le", None) is not None), None)

    def contains(self, value: int) -> bool:
        return (self.ge is None or value >= self.ge) and (self.le is None or value <= self.le)

    def expectation(self) -> str:
        """The sentence that says what a parsed-but-out-of-range number wanted.

        It names 0's meaning because that is the value a reader of this refusal is most likely to be
        reaching for: `max_concurrent: -1` is a typo for 1, and `max_concurrent: 9000` is someone who
        wants no ceiling and should write 0 (#697).
        """
        bounds = f"between {self.ge} and {self.le}"
        return f"{bounds}, where 0 means unlimited" if self.ge == 0 else bounds


class _NonNegativeNumber:
    """A kind marker for a float field the typed REST door bounds by **value** (#662).

    `_WholeNumberRange`'s argument one type over, and the reason #658's cleanest property stops
    holding here on purpose: `float("-5")` parses, so "the check is the applier's own cast" cannot
    see a sign, and the applier stores what it parses. A price is not decoration —
    `routing/virtual.py:32` adds `cost_in_per_mtok` and `cost_out_per_mtok` into the cost
    tie-breaker, so a negative price is a permanent first preference in every comparison that model
    appears in, not a discount, and `cost_cached_in_per_mtok` (#162) is a billing figure. #662 ruled
    **a price is non-negative or unset**, which is what `schemas/admin.py`'s `ge=0.0` already
    encodes; this door now says the same thing as that schema instead of contradicting it. The bound
    is read off the schema rather than repeated here, because two copies of a number are two numbers
    that can drift.
    """

    __name__ = "float"  # the cast this kind stands for; the drift guard reads it

    def __init__(self, schema: Any, schema_field: str) -> None:
        info = schema.model_fields[schema_field]
        self.ge = next((m.ge for m in info.metadata if getattr(m, "ge", None) is not None), None)
        self.le = next((m.le for m in info.metadata if getattr(m, "le", None) is not None), None)

    def contains(self, value: float) -> bool:
        return (self.ge is None or value >= self.ge) and (self.le is None or value <= self.le)

    def expectation(self) -> str:
        if self.le is None:
            return f"a number at or above {self.ge:g}" if self.ge is not None else "a number"
        return f"between {self.ge:g} and {self.le:g}"



# The entry-level counterpart of `CONFIG_SECTION_SHAPES` (#658): the fields whose value each applier
# hands straight to an enum constructor, `int()` or `float()`. A document can hold the right shapes
# and still name `node_type: gpu`, and until this table existed that answer was a 500 — with the
# entries before it already committed, and at first boot a router that would not start.
#
# The table is the validator's whole world on purpose: a tracked field is refused here only if the
# value would raise at the cast, so `max_concurrent: "8"` and `cost_in_per_mtok: 0.5` — strings a
# YAML operator writes and the appliers parse happily — keep importing. The classes and casts listed
# here are exactly the ones the appliers perform; `tests/test_config_entry_values.py` pins that
# against the source, because a field this table forgot is a 500 this door would wave through.
# Four kinds are the deliberate exceptions to "the check is the cast", each because the cast cannot
# see the rule the typed door already has: enums and text length (#658, #788), a switch whose
# `bool()` means something other than what it parsed and a name list read by iterating (#787), an
# integer cap whose range changed meaning (#697), and a price whose sign the cast cannot see (#662).
CONFIG_ENTRY_VALUE_KINDS: dict[str, dict[str, Any]] = {
    "servers": {
        "connect_mode": ConnectMode,
        "node_type": NodeType,
        "share_scope": ShareScope,
        "model_access_mode": ModelAccessMode,
        # #697: `int` alone would accept `-1`, and a cap that is not positive now means *no
        # ceiling*, so the cast stopped being a sufficient check on this field. See `_WholeNumberRange`.
        "max_concurrent": _WholeNumberRange(ServerCreate, "max_concurrent"),
        # #787: the three switches and the #99 selection. The enums and numerics above are refused
        # because their cast raises; these two kinds are refused because their cast *cannot* raise and
        # so quietly means something else — `bool("false")` is True, and `for x in 5` is a TypeError
        # that climbed out of the route and out of `main.py`'s lifespan.
        "single_model_mode": _bool_flag,
        "residency_enabled": _bool_flag,
        # #434: the same switch guard, because a quoted `"false"` is a word and `bool()` would read it as
        # on. The field has a third position (`null` = hand the decision back to the engine family), which
        # the door skips as "the entry says nothing" and `_entry_changes` reads off the key's presence.
        "stream_to_upstream": _bool_flag,
        "allow_nested_router": _bool_flag,
        "model_selection": _name_list,
        # #693: the sharing schedule. Read by parsing, so the identity "the check is the cast" does not
        # hold — an unreadable window would otherwise be dropped into an *empty* schedule, which is the
        # opposite of what the owner wrote (no schedule means shared around the clock). The door refuses
        # the document instead, and the applier keeps the tolerant cast for the seed's sake.
        "share_windows": _share_window_list,
        # #788: text the typed door bounds and this door read unbounded. `name` is the first half of
        # every public model id, so an over-long one is not a cosmetic problem: `<server>/<model>`
        # rides the model listing, the ledger, and every card on the Servers page.
        "name": _TextLength(ServerCreate, "name"),
        "display_name": _TextLength(ServerCreate, "display_name"),
    },
    "virtual_profiles": {
        "strategy": VirtualStrategy,
        "share_scope": ShareScope,
        "entries": _name_list,  # #787: the pool's membership, same cast as `model_selection`
        # #992: generation defaults on a virtual model, validated by the shared generation-params
        # rules (bounded JSON object, no request fields, typed known knobs, finite numbers).
        "params": _ParamsObject(),
        # #788: the same divergence on the pool's own name — a 300-character one answered `200` with
        # `profiles_created: 1`, while `POST /admin/api/v1/virtual` refuses it at 120 (#1014).
        "name": _TextLength(VirtualProfileCreate, "name"),
    },
    "model_costs": {
        # #662: not the bare `float` any more. The cast parses `-5` and the applier stores it, and the
        # REST door (`PATCH /admin/api/v1/models/{id}`) refuses that same value at `ge=0.0` — so the
        # document door was the one surface in the repo that called a negative number a price.
        "cost_in_per_mtok": _NonNegativeNumber(ModelCostUpdate, "cost_in_per_mtok"),
        "cost_cached_in_per_mtok": _NonNegativeNumber(ModelCostUpdate, "cost_cached_in_per_mtok"),
        "cost_out_per_mtok": _NonNegativeNumber(ModelCostUpdate, "cost_out_per_mtok"),
    },
}


def _is_enum(kind: Any) -> bool:
    return isinstance(kind, type) and issubclass(kind, Enum)


def _value_expectation(kind: Any) -> str:
    if _is_enum(kind):
        return "one of: " + ", ".join(str(member.value) for member in kind)
    if kind is _bool_flag:
        return "true or false"
    if kind is _name_list:
        return "a list of model names"
    if kind is _share_window_list:
        return 'a list of {"days": [0-6], "start": "HH:MM", "end": "HH:MM"} sharing windows'
    if isinstance(kind, _ParamsObject):
        return "a JSON object of generation parameters"
    if isinstance(kind, _TextLength):
        return f"at most {kind.max_length} characters"
    if isinstance(kind, _NonNegativeNumber):
        return kind.expectation()
    if kind is int or isinstance(kind, _WholeNumberRange):
        return "a whole number"
    return "a number"


def entry_value_problems(section: str, entry: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(field, value as written, expectation) for every tracked field this entry cannot parse.

    "Says nothing" follows each applier's own presence test, not a rule invented here. The enum
    fields are read behind a truthiness check (`NodeType(entry["node_type"]) if entry.get(...)`),
    so `""` is an omission and imports today — refusing it would turn a working 200 into a 422.
    The numeric fields are read behind `is not None`, so `""` reaches `int()` and 500s today, and
    is refused here like any other value that cannot parse. A present key with anything else in it
    must survive exactly the cast the applier will perform — which is why the check *is* the cast,
    and cannot disagree with it. Two values make that identity insufficient rather than wrong (#667),
    and both are handled below: `int()` refuses an infinity by raising `OverflowError`, and a
    non-finite float parses cleanly, so the cast alone cannot see it.

    Two kinds go the other way, because their cast never fails at all (#787). A switch is read with
    `bool()`, which is True for `"false"` as much as for `"true"`, and a model-name list is read by
    iterating, so a scalar raises `TypeError` — the 500 and the first-boot brick #658 exists to stop,
    arriving through a field the table had not learned. Those two are checked against a written rule
    (`_is_bool_spelling`, `_is_name_list`) and the appliers call the same helpers the table names, so
    the door and the write are still one fact rather than two.

    A third kind goes the other way on a rule rather than on a crash (#662): the three `model_costs`
    prices are refused for their **sign**, which `float()` cannot see. #658's tolerance existed for
    values that would raise in the applier; `-5` does not raise, it stores, and then steers —
    `routing/virtual.py:32` sums it into the cost tie-breaker and `cost_cached_in_per_mtok` (#162)
    bills it. The maintainer ruled a price is non-negative or unset, so this door now agrees with
    `ge=0.0` on the typed door, the Costs page, and the browser's own `pattern`. It is a deliberate
    narrowing: a document that imported before stops importing, and `docs/admin-api.md` is rewritten
    in the same commit rather than left claiming the old tolerance.
    """
    problems: list[tuple[str, str, str]] = []
    for field, kind in CONFIG_ENTRY_VALUE_KINDS.get(section, {}).items():
        if field not in entry:
            continue
        value = entry[field]
        if value is None:
            continue  # the entry says nothing about this field
        if _is_enum(kind) and not value:
            continue  # "" is an omission under the applier's truthiness test, not a value
        if kind is _bool_flag:
            # The two kinds the applier's own cast cannot refuse (#787). A switch is read with
            # `bool()`, which answers True for every non-empty string, so the door cannot wait for the
            # cast to fail — it has to say which spellings mean a switch and which are a word.
            if not _is_bool_spelling(value):
                problems.append((field, repr(value), _value_expectation(kind)))
            continue
        if kind is _name_list:
            # Read by iterating, so a scalar is a `TypeError` and a string is a list of its own
            # characters: the identity "the check is the cast" buys nothing here, and the rule is
            # written out below (`_is_name_list`).
            if not _is_name_list(value):
                problems.append((field, repr(value), _value_expectation(kind)))
            continue
        if kind is _share_window_list:
            # #693, same reasoning one field over: a window that cannot be parsed would be dropped by
            # the applier's cast, and the absence it leaves is "no schedule" = shared around the clock.
            if not _is_share_window_list(value):
                problems.append((field, repr(value), _value_expectation(kind)))
            continue
        if isinstance(kind, _ParamsObject):
            # #992: a profile's generation defaults take the same rules as the model-params door.
            if not _is_params_object(value):
                problems.append((field, repr(value), _value_expectation(kind)))
            continue
        if isinstance(kind, _TextLength):
            # #788: `str()` parses anything, so the bound has to be stated. Measured raw, the same way
            # pydantic measures it, because trimming first would let `"  x…300  "` through a door whose
            # other half refuses that exact string.
            if isinstance(value, str) and len(value) > kind.max_length:
                problems.append((field, repr(value), _value_expectation(kind)))
            continue
        if isinstance(kind, _WholeNumberRange):
            # #697: the same argument as #788, one type over. `int()` parses `-1` and `200`, the
            # applier stores them, and a cap that is not positive now means **no ceiling** rather
            # than the 1 the scheduler used to clamp it to — so a minus typed into
            # `data/config.yaml` would open a machine its owner capped while the REST door refuses
            # that exact value. The cast is still performed first, so a typo keeps reading
            # `not a whole number` rather than a range it never got far enough to violate.
            try:
                parsed = int(value)
            except (TypeError, ValueError, OverflowError):
                problems.append((field, repr(value), _value_expectation(kind)))
                continue
            if not kind.contains(parsed):
                problems.append((field, repr(value), kind.expectation()))
            continue
        if isinstance(kind, _NonNegativeNumber):
            # #662: the cast parses a sign it cannot judge. `float(-5)` succeeds and the applier
            # stores it, while `PATCH /admin/api/v1/models/{id}` answers 422 on the same number — so
            # the document door was the last surface in the repo that called a negative price a price.
            # A price is a summand (`routing/virtual.py:32`), so a negative row is not a discount but
            # a permanent first preference in every cost comparison that model appears in. The cast is
            # still performed first, and keeps its own wording, so a typo reads `a number` rather than
            # a bound it never got far enough to violate (#667's order).
            try:
                price = float(value)
            except (TypeError, ValueError, OverflowError):
                problems.append((field, repr(value), "a number"))
                continue
            if not math.isfinite(price):
                problems.append((field, repr(value), "a finite number"))
                continue
            if not kind.contains(price):
                problems.append((field, repr(value), kind.expectation()))
            continue
        try:
            parsed = kind(value)
        except (TypeError, ValueError, OverflowError):
            # `OverflowError` joins the list for one value: `int(inf)` raises it, and until #667 it
            # walked straight out of this function, out of the route, and — reached from
            # `_drop_unparsable_seed_entries` — out of `main.py`'s lifespan, where a one-line edit to
            # `data/config.yaml` answered `Application startup failed. Exiting.` and the only recovery
            # was shell access on the box. That is the precise failure this helper was written to
            # remove (#658); `max_concurrent: .inf` brought it back.
            problems.append((field, repr(value), _value_expectation(kind)))
            continue
        if kind is float and not math.isfinite(parsed):
            # The same blind spot's quieter half. A non-finite float *parses*, so a check that is the
            # applier's own cast waves it through and the applier stores it — and every reader then
            # disagrees about one number: the models API reports `null` (pydantic serialises non-finite
            # floats that way, which is #661's whole complaint), the Costs page shows `$inf`, and
            # `routing/virtual.py` sums the column into the cost tie-breaker and sees infinity, so that
            # model wins every comparison it appears in, forever. Naming it `a finite number` rather
            # than `a number` is what makes the sentence actionable, and it is deliberately only ever
            # applied to a value that *did* parse, so `cost_in_per_mtok: "free"` still reads
            # `not a number`.
            problems.append((field, repr(value), "a finite number"))
    return problems


def _entry_label(section: str, entry: dict[str, Any], index: int) -> str:
    name = entry.get("name")
    if name:
        return f"entry {name!r}"
    if section == "model_costs":
        return f"entry {entry.get('server', '?')}/{entry.get('model', '?')}"
    return f"entry #{index + 1}"


def malformed_entry_values(cfg: dict[str, Any]) -> list[tuple[str, str, str, str, str]]:
    """Every (section, entry, field, value, expectation) this document cannot have applied (#658).

    Sections of the wrong shape are not walked here — the shape door answers those first, and a
    section that is not a list has no entries to read.
    """
    bad: list[tuple[str, str, str, str, str]] = []
    for section in CONFIG_ENTRY_VALUE_KINDS:
        entries = cfg.get(section)
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            for field, found, expected in entry_value_problems(section, entry):
                bad.append((section, _entry_label(section, entry, index), field, found, expected))
    return bad


def entry_value_refusal(cfg: dict[str, Any]) -> str | None:
    """The sentence for a document carrying a value no applier could parse, or None (#658).

    All of them, in one answer, for #656's reason: a caller told about one mistake and left to
    discover the second by re-posting is being charged a round trip for nothing.
    """
    bad = malformed_entry_values(cfg)
    if not bad:
        return None
    details = "; ".join(
        f"`{field}` in `{section}` {entry} is {found}, not {expected}"
        for section, entry, field, found, expected in bad
    )
    return (
        f"Config document entries carry values this router cannot parse: {details}. Nothing in this "
        "document was applied; `GET /config` shows what each field looks like."
    )


def _drop_unparsable_seed_entries(cfg: dict[str, Any], log) -> None:
    """Drop the seed entries whose values cannot be parsed, in place, and say so (#658).

    The section-shape drop above is whole-section, and right there: a section of the wrong shape has
    no entries to salvage. This granularity is one level down on purpose — one typoed value in one
    server row says nothing about the other rows of a file that otherwise seeds this box, and the
    alternative is the failure this function exists to remove: `_apply_servers` feeding `"gpu"` to
    `NodeType` inside `main.py`'s lifespan, so `Application startup failed. Exiting.` and the only
    recovery is shell access on a box whose one-line file edit nobody can walk back.

    The route refuses the same document whole, which is the opposite rule and also correct: there is
    a caller watching, and a partial apply would leave them diffing their fleet against their file.
    """
    for section in CONFIG_ENTRY_VALUE_KINDS:
        entries = cfg.get(section)
        if not isinstance(entries, list):
            continue
        kept = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                kept.append(entry)
                continue
            problems = entry_value_problems(section, entry)
            if not problems:
                kept.append(entry)
                continue
            for field, found, expected in problems:
                log.warning(
                    "config_seed_entry_skipped", path=str(get_settings().config_yaml_path),
                    section=section, entry=_entry_label(section, entry, index), field=field,
                    found=found, expected=expected,
                    rule="a seed entry this router cannot parse is skipped so the box still boots",
                )
        cfg[section] = kept


# The accepted spellings of `?format=` on the four config routes (#659). Until this table existed the
# parameter was an unvalidated string compared with `== "yaml"`, so every other spelling meant JSON —
# `format=YAML` exported JSON with a 200 and no word about it, and the same spelling on the import
# door parsed a valid YAML document as JSON and then refused it as `Invalid YAML config: Expecting
# value…`, blaming the caller's document for a parse the router had itself chosen.
CONFIG_FORMATS = ("json", "yaml")
CONFIG_FORMAT_ALIASES = {"yml": "yaml"}

# How much of a rejected `?format=` value the refusal repeats back. Naming the value is the point of
# #463's rule — `unsupported config format 'xml'` is actionable in a way that "bad format" is not — but
# the value is caller-controlled and unbounded, and before this check existed a 500-character one came
# back whole in the error body (#659's Face 3). Long enough to recognise a mistake, short enough that
# an error body cannot be sized by the request.
_FORMAT_ECHO_MAX = 40


def _format_echo(value: Any) -> str:
    text = str(value)
    if len(text) > _FORMAT_ECHO_MAX:
        return f"{text[:_FORMAT_ECHO_MAX]!r}… ({len(text)} characters)"
    return repr(text)


def parse_config_format(value: Any) -> str:
    """The canonical format name a `?format=` value asks for, or a `ValueError` naming it (#659).

    Same contract as `monitor.analytics.parse_window_hours`, which ruled this family (#463): raise on
    a value that names nothing, and let each surface decide what that is — here, a 422. A silent
    fallback is what the rule forbids, because the caller then holds a document it did not ask for and
    nothing in the answer says so.

    Case and surrounding space are tolerated, not because lenience is free, but because they are noise
    the caller cannot see in a query string and the intent is unambiguous: `?format=YAML` means YAML.
    `yml` joins them as the extension those files already have on disk. Anything else — `xml`, `proto`
    — is refused naming the value and the accepted set. An empty value is the parameter being
    unspecified rather than a wrong answer, so it takes the default, which is what it does today.
    """
    text = str(value or "").strip().lower()
    if not text:
        return CONFIG_FORMATS[0]
    if text in CONFIG_FORMAT_ALIASES:
        return CONFIG_FORMAT_ALIASES[text]
    if text in CONFIG_FORMATS:
        return text
    raise ValueError(
        f"unsupported config format {_format_echo(value)}: expected json or yaml"
        f" (yml is accepted as a spelling of yaml)"
    )


def _load_yaml(settings) -> dict[str, Any] | None:
    path = settings.config_yaml_path
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # malformed seed must not block startup
        get_logger("config").warning("config_yaml_unreadable", path=str(path), error=str(exc))
        return None
    return data if isinstance(data, dict) else None


def _profile_entries(raw: str) -> list[str]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out: list[str] = []
    for entry in data:
        model = entry.get("model") if isinstance(entry, dict) else entry
        if model:
            out.append(str(model))
    return out


# --------------------------------------------------------------------------- export
def _in_vocab_order(flags: dict[str, bool]) -> dict[str, bool]:
    """Capability flags in vocabulary order, so an export is byte-stable across round-trips."""
    return {flag: flags[flag] for flag in CAP_KEYS if flag in flags}


def _operator_door_words(protocols: dict[str, dict[str, bool]]) -> dict[str, dict[str, bool]]:
    """A door's observations minus the keys discovery owns (#64).

    A config document is the operator's intent, so it must not carry facts a fingerprint cycle
    re-derives: exporting the probe's `embedding` verdict would make an import read as though the
    operator had claimed it, and the probe overwrites or withdraws that key on its next pass anyway.
    An empty door map after the filter is dropped rather than exported as `{}`.
    """
    out: dict[str, dict[str, bool]] = {}
    for door, flags in protocols.items():
        kept = _in_vocab_order({k: v for k, v in flags.items() if k not in PROBE_OWNED_KEYS})
        if kept:
            out[door] = kept
    return out


def _selection_of(server: Server) -> list[str]:
    """#99: the server's model selection as a list (corrupt stored JSON → empty)."""
    try:
        raw = json.loads(server.model_selection_json or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(x) for x in raw] if isinstance(raw, list) else []


def _display_name_entry(entry: dict) -> str | None:
    """#207 label from a config entry: free text, trimmed. Absent or blank means no label.

    Deliberately not slug-checked and never compared for uniqueness: like every other additive
    field here it can only set a value, never delete one, so an import cannot strip a label that
    the instance already has.
    """
    raw = entry.get("display_name")
    if raw is None:
        return None
    return str(raw).strip() or None


# Keys a config document may still carry that no import may honour, each with the log event name it
# already uses and the sentence that explains it. Both are probe findings: a document that writes one
# puts words on someone's hardware that nothing verified, and the server's next fingerprint cycle
# rewrites them anyway. Exports written before the removal still carry `protocols` (#239), so the key
# is dropped with a warning rather than refused — an operator reading the log learns the field is gone
# instead of assuming the fleet came back as declared. `route_matrix` has never been exported (#197),
# so naming it can only be a hand-authored document trying to declare a verdict, which is refused the
# same way an unverified claim is refused everywhere else: reported, never applied.
STALE_REPORTED_KEYS: dict[str, tuple[str, str]] = {
    "protocols": (
        "config_server_protocols_ignored",
        "wire protocols are reported by the engine probe, not configured (#239)",
    ),
    "route_matrix": (
        "config_server_route_matrix_ignored",
        "the route matrix is reported by the engine probe, not configured (#197)",
    ),
}


def note_stale_protocols(entry: dict, name: str, log) -> None:
    """Ignore a probe-reported key on a server entry (#239, #197), but say so in the import log."""
    for key, (event, reason) in STALE_REPORTED_KEYS.items():
        if entry.get(key) is not None:
            log.warning(event, name=name, reason=reason)


async def build_config(db: AsyncSession, *, owner_id: int | None = None) -> dict[str, Any]:
    """The config document — the whole fleet's for an admin caller, one account's for a scoped one.

    `owner_id=None` is the admin shape: every live row plus the runtime `settings` overrides.
    Passing an owner (#336) gives the **scoped** shape, which is that document minus three things:
    the `settings` section, every row the caller does not own, and nothing else — the secret and
    tombstone exclusions below are the same rules, not a weaker set. A server shared *with* the
    caller but owned by someone else is absent, as is a price on it, because prices belong to the
    owner. The section is omitted rather than written empty on purpose: `{}` reads to anyone trusting
    a round trip as "clear the overrides", and instance settings are admin-only in every shape.
    `scoped: true` is what tells a reader which of the two documents it is holding.

    One override never appears in either shape: a **stored credential** (#325) is dropped from
    `settings` rather than masked, so neither the plaintext nor #247's ciphertext leaves the machine in
    a file an operator may commit or copy to another host. The same reasoning covers a **price that is
    not a number** (#667): a non-finite price is left out of the entry it sits on, named in the log, and
    a row whose only price was such a value exports no entry at all.
    """
    from ..settings_runtime import get_runtime_overrides

    log = get_logger("config")
    servers_stmt = select(Server).where(Server.deleted_at.is_(None))
    if owner_id is not None:
        servers_stmt = servers_stmt.where(Server.owner_id == owner_id)
    servers = (await db.exec(servers_stmt.order_by(Server.name))).all()
    names = {s.id: s.name for s in servers}
    servers_out = [
        {
            "name": s.name,
            # #207: the label round-trips as-is (including None) — an export/import cycle keeps it
            # and never invents one. Absent in exports predating #207, which import as no label.
            "display_name": s.display_name,
            "connect_mode": s.connect_mode.value,
            "engine_url": s.engine_url,
            "max_concurrent": s.max_concurrent,
            "node_type": s.node_type.value,
            "share_scope": s.share_scope.value,
            # #98: single-model admission flag round-trips through the config document.
            "single_model_mode": s.single_model_mode,
            # #439: residency enforcement round-trips too — a fleet declared in one document
            # restores with the same machines holding conversations, and the #243 rule still
            # refuses an admin turning it *on* for somebody else's server.
            "residency_enabled": s.residency_enabled,
            # #434: the lever round-trips including its third position — `null` in a document is the
            # family default, so an exported fleet restores with "nobody has overridden this" wherever
            # that is what the row held, and a machine the operator switched on stays on.
            "stream_to_upstream": s.stream_to_upstream,
            # #139: the nested-router opt-in round-trips too — an exported fleet that
            # deliberately routes through another router must restore with the gate open.
            "allow_nested_router": s.allow_nested_router,
            # #99: model availability control round-trips through the config document.
            "model_access_mode": s.model_access_mode.value,
            "model_selection": _selection_of(s),
            # #693: the sharing schedule round-trips (ruling 24662 ¶4) — an exported fleet restores its
            # windows, including the ones that wrap past UTC midnight. An empty list is exported for a
            # server with no schedule, which re-imports as the same "no schedule" it was written from.
            "share_windows": share_windows.payloads_of(s.share_windows_json),
            # There is no `protocols` key (#239): what the engine speaks is a probe finding, not
            # configuration, so it is not exported and an import cannot restate it. Exports written
            # before #239 still carry it; `note_stale_protocols` ignores such a key with a warning
            # so an old document stays re-importable instead of erroring.
        }
        for s in servers
    ]

    # #168 gap 2: tombstoned profiles are never exported — a config round-trip must not
    # resurrect a deleted pool.
    profiles_stmt = select(VirtualProfile).where(VirtualProfile.deleted_at.is_(None))
    if owner_id is not None:
        profiles_stmt = profiles_stmt.where(VirtualProfile.owner_id == owner_id)
    profiles = (await db.exec(profiles_stmt.order_by(VirtualProfile.name))).all()
    owner_ids = {p.owner_id for p in profiles}
    owner_names = (
        {u.id: u.username for u in (await db.exec(select(User).where(User.id.in_(owner_ids)))).all()}
        if owner_ids else {}
    )
    profiles_out = [
        {
            "name": p.name,
            "owner": owner_names.get(p.owner_id),
            "strategy": p.strategy.value,
            "share_scope": p.share_scope.value,
            "entries": _profile_entries(p.entries_json),
            "params": stored_params(p),
        }
        for p in profiles
    ]

    # Per-model price (§10.1, #253): one entry per (server, model) row, not one per model id. Two
    # hosts of the same id may price it differently — one box may be a cheaper GPU, or an engine
    # with a prompt-cache discount — so the entry names its server, exactly like the capability
    # section below. Tombstoned rows are skipped (#229's rule) and a row on a deleted server is
    # skipped with it, because there is nothing to restore it onto: either one used to be able to
    # win the merge and then bill a live server a price nobody set on it.
    costs_out: list[dict[str, Any]] = []
    for row in (await db.exec(
        select(ServerModel).where(ServerModel.deleted_at.is_(None))
    )).all():
        name = names.get(row.server_id)
        if name is None:
            continue
        stored = [
            (key, value)
            for key, value in (
                ("cost_in_per_mtok", row.cost_in_per_mtok),
                ("cost_cached_in_per_mtok", row.cost_cached_in_per_mtok),
                ("cost_out_per_mtok", row.cost_out_per_mtok),
            )
            if value is not None
        ]
        # A price this router would refuse to write does not belong in the document either (#667):
        # the same rule #325 applies to a stored credential and #666 to a stored setting, that an
        # export has to stay a document this router could be rebuilt from. Leaving it in was not even
        # a quiet problem — Starlette refuses to encode a non-finite float, so one poisoned price had
        # the JSON export answering 500 (an operator with no backup at all) while the YAML export
        # answered 200 and carried `.inf` on, straight into the seed file that then refused to boot.
        # Each dropped field is named in the log, so the document is auditable rather than quietly
        # shorter, and a row whose only price was poisoned exports no entry at all: an entry with no
        # price keys is not a statement about a price, and on import it would read as one.
        exported: list[tuple[str, Any]] = []
        for key, value in stored:
            if math.isfinite(value):
                exported.append((key, value))
            else:
                log.warning(
                    "config_export_price_skipped", server=name, model=row.model_id, field=key,
                    rule="a non-finite price is never exported; clearing the row restores the backup",
                )
        if not exported:
            continue
        costs_out.append({"server": name, "model": row.model_id, **dict(exported)})
    # Sorted by (server, model) so a round-trip is byte-stable. A bare engine model id may itself
    # contain a `/` (`meta-llama/Llama-3.2-3B`), which is why the entry carries the server as a
    # separate key rather than a `server/model` public id.
    costs_out.sort(key=lambda e: (str(e["server"]), str(e["model"])))

    # Capability declarations (#64, #144): the operator's overlay, per (server, model) row —
    # a tag about a model on one box says nothing about another box hosting the same id, so
    # unlike prices this is not aggregated across servers. Rows on a deleted server are not
    # exported (there is nothing to restore them onto), and tombstoned rows are skipped like
    # tombstoned profiles (#168 gap 2): a round-trip must not re-attach a fact to a model its
    # engine no longer advertises.
    caps_out: list[dict[str, Any]] = []
    for row in (await db.exec(
        select(ServerModel).where(ServerModel.deleted_at.is_(None))
    )).all():
        name = names.get(row.server_id)
        if name is None:
            continue
        overlay = parse_overlay(row.capability_overlay_json)
        declared = _in_vocab_order(overlay.declared)
        protocols = _operator_door_words(overlay.protocols)
        # #502: an operator's declared menu of thinking levels travels with the flags it sits beside on
        # the card, for the same reason the flags do — a fleet exported without it would have to be
        # re-declared by hand, and on the engines that advertise nothing (apoc, oMLX, most hosted
        # backends) that declaration is the *only* thing the row knows. An `engine-read` blob is not
        # exported at all: it is a probe's answer, and `_operator_door_words` already states why a
        # document must not carry a fact the next cycle re-derives — an import would read as a human
        # claim and then be silently overwritten.
        levels = parse_levels(row.reasoning_levels_json)
        if levels.source != SOURCE_DECLARED:
            levels = ReasoningLevels()
        if not declared and not protocols and not levels.known and row.declared_context_length is None:
            continue
        cap_entry: dict[str, Any] = {"server": name, "model": row.model_id}
        if row.declared_context_length is not None:
            cap_entry["declared_context_length"] = row.declared_context_length
        if declared:
            cap_entry["declared"] = declared
        if protocols:
            cap_entry["protocols"] = protocols
        if levels.known:
            reasoning: dict[str, Any] = {"levels": levels.levels}
            if levels.default:
                reasoning["default"] = levels.default
            if levels.rejected:
                reasoning["rejected"] = levels.rejected
            cap_entry["reasoning"] = reasoning
        caps_out.append(cap_entry)
    caps_out.sort(key=lambda e: (str(e["server"]), str(e["model"])))

    doc: dict[str, Any] = {"version": CONFIG_VERSION}
    if owner_id is not None:
        # #336: the marker, not an empty `settings`. A scoped document is a different artifact, and a
        # reader who cannot tell the two apart is the one who re-imports a partial file as a full one.
        doc["scoped"] = True
    else:
        # #325: a stored credential is dropped here, not masked — see `exportable_overrides`. The
        # export stays a document that can be re-applied, and the secret stays on this machine.
        doc["settings"] = exportable_overrides(await get_runtime_overrides())
    doc["servers"] = servers_out
    doc["virtual_profiles"] = profiles_out
    doc["model_costs"] = costs_out
    doc["model_capabilities"] = caps_out
    return doc


# --------------------------------------------------------------------------- import sections
def import_result(*, model_sections: bool = True, scoped: bool = False) -> dict[str, Any]:
    """The counter document an import reports, built in one place.

    Both callers use it — `apply_config`, and the first-boot `data/config.yaml` seed, which runs no
    price or capability section and so asks for `model_sections=False`. One builder is what keeps a
    counter from existing in one path and being missing in the other: `_apply_settings` increments
    the #279 posture counters on every key it inspects, so a partial document would raise mid-import
    rather than report a skip.

    `restore_applied` and `restore_rows` are also always present (#286), for an import that never asked
    for a restore as much as for one that restored nothing: a missing key would read to a script as
    "this router does not report restores" rather than as the answer "no foreign row was written".

    `scoped=True` adds the #336 counters, and they follow the same rule as those two: each one is
    present on every scoped answer, so `0` means "nothing was refused this way" and never "this router
    does not say". `foreign_rows` names each refused entry as the document wrote it, which is the
    difference between "my twelve servers applied, two of them aren't mine" and a silent success.
    """
    result: dict[str, Any] = {
        "settings": 0,
        # #782: the settings section had no answer for a row it left alone. Every other section has
        # carried a `*_skipped` since #243, and a refused settings row went only to the log — so an
        # import that applied three of twelve lines answered `settings: 3` and said nothing about the
        # nine, which is the opposite of how `foreign_rows` and `nested_servers` report their refusals.
        # `settings_rows_skipped_reasons` maps each refused key to the sentence the write raised. The
        # name is deliberately not `settings_skipped`: that key is #336's **section** flag, set to 1
        # when a scoped call is refused the whole section and attempts no rows at all, and reusing it
        # would make "nine rows refused" and "the section was not mine to touch" one number.
        # Always present, for the same reason #286 made `restore_applied` always present: a missing key
        # reads to a script as "this router does not report it", not as "nothing was refused".
        "settings_rows_skipped": 0,
        "settings_rows_skipped_reasons": {},
        # A row that landed on the value this router was already running: `settings` counts it, because
        # the import did write that row, and this says it changed nothing. A subset of `settings`, the
        # shape #279 gave `posture_applied` — what an operator wants from a declarative re-import is to
        # be able to tell "twelve rows applied, twelve already matched" from "twelve rows applied and
        # this box was cold". Whether `settings` itself should stop counting an unchanged row is the
        # half of #782 left for the maintainer; adding this beside it keeps every existing meaning.
        "settings_unchanged": 0,
        "servers_created": 0,
        "servers_updated": 0,
        "servers_skipped": 0,
        "profiles_created": 0,
        "profiles_updated": 0,
        # #279: `posture_applied` is a subset of `settings` — a forced posture row is both — while
        # `posture_skipped` rows are counted nowhere else, so `settings` never reads as though a
        # refused protection had been applied. `posture_changed` maps key → (value before, after).
        "posture_applied": 0,
        "posture_skipped": 0,
        "posture_changed": {},
        # #286: what a `?restore=true` import wrote across the owner boundary, and on which servers.
        # Always present, including for an import that did not ask for a restore and for a restore that
        # changed no foreign row — an absent key would make "nothing was restored" indistinguishable
        # from "this router does not report it", which is the reading a script has to get right.
        "restore_applied": 0,
        "restore_rows": [],
        # #277: servers this import took out of, or back into, rotation because it wrote
        # `allow_private_engine_urls`. Deliberately separate from `servers_updated`: these rows are
        # not ones the document named, so a caller reading `servers_updated` would see an import
        # that touched no server while four machines went dark. Always present for the same reason
        # as the restore counters — `0` has to mean "no row moved", not "this router does not say".
        "servers_guard_stopped": 0,
        "servers_guard_released": 0,
        # #296: #139's nested-router outcome for each entry this import applied. Separate from
        # `servers_updated` for the same reason the guard counters above are: a document can apply
        # twenty entries while two of them route nothing, and a caller that reads only
        # `servers_updated` sees a healthy fleet. `pending` is the state a created server is always
        # in — the importer never probes — and `nested_servers` names which rows are which, because
        # a count tells a 20-entry document nothing it can act on. Always present, like the restore
        # and guard counters: `0` must mean "no row is nested", not "this router does not report it".
        "servers_nested_refused": 0,
        "servers_nested_allowed": 0,
        "servers_nested_pending": 0,
        "nested_servers": [],
    }
    if model_sections:
        result["costs_updated"] = 0
        result["costs_skipped"] = 0
        result["capabilities_updated"] = 0
        result["capabilities_skipped"] = 0
    if scoped:
        # #336: what this account was not allowed to write, named entry by entry.
        result["foreign_rows_skipped"] = 0
        result["foreign_rows"] = []
        # The settings section is refused wholesale rather than filtered key by key: instance
        # settings are admin-only (#336's maintainer rule), so a scoped document that carries one
        # says so in `settings_keys` instead of applying the tuning keys and refusing only posture.
        result["settings_skipped"] = 0
        result["settings_keys"] = []
        # Both permission flags are reported when a scoped caller sends them. Silently ignoring
        # `restore` would leave a caller believing a backup had been lifted across the boundary.
        result["restore_skipped"] = 0
        result["posture_ack_skipped"] = 0
    return result


async def _apply_settings(
    section: Any,
    result: dict[str, Any],
    *,
    acknowledge_posture: bool = False,
    actor_name: str = "a config import",
) -> None:
    """Apply the document's `settings` rows, one at a time, skipping what this router refuses.

    `acknowledge_posture` (#279) is what says whether a laxing move of a posture key may land. A
    document is an artifact an operator exports from one box and imports onto another, so a
    protection being switched off must not ride inside the file that switches it off: without the
    acknowledgement on this call, a row that would move `cookie_secure`, `allow_private_engine_urls`
    or `trusted_proxy_cidrs` the lax way is counted as `posture_skipped`, logged as
    `config_posture_skipped`, and left alone while every other row still applies — the same
    field-by-field shape #243's reduce-only rule uses on servers below. Forcing it applies the row
    and records the move with its old and new values, which `apply_config` then logs and notifies.

    Tightening is never refused, and a row whose value already matches this router is still written and
    still counted (#784): the headline figure is the answer to "is every row of this document now in
    force?", so skipping the write while keeping the count would report a confirmation the call did not
    deliver. That is this door's answer, deliberately — #372's rule that a value which did not move is
    not rewritten stays a Settings-page and single-key rule, because those answer "what moved?". Both
    are what keep one document usable as a hardening tool and re-importable as an idempotent one.

    Two counters say what this loop left alone (#782). A row the write refused — an unknown key, a
    value outside its bounds, a pair rule — is counted in `settings_rows_skipped` with the refusal's own
    sentence in `settings_rows_skipped_reasons`; a row that landed on the value already in force is
    counted in `settings_unchanged` beside `settings`, so re-importing onto a box that already matches
    reports that instead of the same figure an import onto a cold box reports. Neither is attempted when
    a scoped caller sends the section, because #336 refuses that whole — which is what keeps #336's
    `settings_skipped` a section flag and this pair a row count. A posture row refused by #279 is
    deliberately **not** counted here either: `posture_skipped` is that row's counter, and mixing the
    two would make one number answer both "the value is wrong" and "the value is allowed but this call
    did not acknowledge it".

    A document that turns `allow_private_engine_urls` off also moves servers (#277): the write goes
    through `set_runtime_setting`, which reconciles the stored rows, and what it moved is counted
    here rather than left in the log. An import is the surface an agent drives, so the counters are
    the only place that caller learns four machines left routing.
    """
    log = get_logger("config")
    guard_reports: list[Any] = []
    # What this router runs with before the document is applied, so a row can be told from the value
    # it lands on: an override row wins, and with no row the field's own default is what is live.
    # `get_runtime_overrides` is the same read the boot path uses, so a row this router refuses to
    # apply (#666) is not treated as a value the router holds.
    overrides = await get_runtime_overrides()
    env_defaults = defaults()
    for key, value in (section or {}).items():
        key = str(key)
        move = posture_loosening(key, value)
        if move is not None and not acknowledge_posture:
            before, after = move
            result["posture_skipped"] += 1
            log.warning(
                "config_posture_skipped", key=key, current=before, proposed=after,
                acknowledged=False, reason=posture_refusal(key, before, after),
            )
            continue
        was = overrides[key] if key in overrides else env_defaults.get(key)
        try:
            applied = await set_runtime_setting(key, value, actor_name=actor_name,
                                                guard_reports=guard_reports)
            result["settings"] += 1
            # A credential is never reported as unchanged: what `set_runtime_setting` stores is a fresh
            # ciphertext for the same secret (#247's rotation), so "did this move" cannot be answered
            # from the rows without comparing plaintexts here, and this path must not do that (#325).
            if key not in SECRET_RUNTIME_SETTINGS and applied == was:
                result["settings_unchanged"] += 1
            # Kept current so a later row is compared against what this call has already written.
            # Each key appears once per document, so this only matters where one write moves
            # another row — #277's guard cascade being the case that exists today.
            overrides[key] = applied
        except SettingPolicyError as exc:
            # #208's pair rule is the one refusal whose reason is worth keeping: an import that
            # skips keyless access because the address cap is 0 is otherwise indistinguishable from
            # a typo'd key.
            result["settings_rows_skipped"] += 1
            result["settings_rows_skipped_reasons"][key] = str(exc)[:200]
            log.warning("config_setting_skipped", key=key, reason=str(exc))
        except (KeyError, ValueError, TypeError) as exc:
            # A credential's refusal sentence names the rule and quotes no value (#325), so the seed
            # file's log line can say why that row was left alone. Every other key keeps the old
            # bare line, because its text can repeat what the document held.
            result["settings_rows_skipped"] += 1
            # The response echoes to the caller that wrote the document, and only to it: the settings
            # section is admin-only (#336), so whoever reads this sentence supplied the value the
            # sentence quotes. The log above stays bare for those keys, because a log line is read by
            # everyone.
            result["settings_rows_skipped_reasons"][key] = str(exc)[:200]
            if key in SECRET_RUNTIME_SETTINGS:
                log.warning("config_setting_skipped", key=key, reason=str(exc))
            else:
                log.warning("config_setting_skipped", key=key)
        else:
            if move is not None:
                before, _proposed = move
                result["posture_applied"] += 1
                # The value the write actually stored, not the document's: `_coerce` decides what
                # "on", "1" and true all mean, and the announce has to say what really changed. It is
                # reported as it was stored rather than as a truth value, because #443 made the third
                # posture key a list — `bool()` on it would announce "True" where the operator needs
                # to read which proxy was added.
                result["posture_changed"][key] = (before, applied)
                log.warning(
                    "config_posture_changed", key=key, current=before, proposed=applied,
                    acknowledged=True,
                )
    for report in guard_reports:
        result["servers_guard_stopped"] += len(report.stopped)
        result["servers_guard_released"] += len(report.released)


def _entry_changes(entry: dict[str, Any], name: str, log) -> ServerChanges:
    """What a config entry proposes against an existing server, in #243's shape.

    Only keys the entry actually carries become proposals: the import is additive (§10.2), so an
    absent key must leave the server's field alone rather than propose a value for it — and a
    proposal is what the authority rule has to judge. The server's name is never a proposal here,
    because entries are matched *by* name: this path cannot rename. A `protocols` key is not a
    proposal at all (#239) — see ``note_stale_protocols``.
    """
    note_stale_protocols(entry, name, log)
    selection = None
    if "model_selection" in entry and isinstance(entry["model_selection"], list):
        selection = _name_list(entry["model_selection"])
    return ServerChanges(
        engine_url=str(entry["engine_url"]) if entry.get("engine_url") else None,
        max_concurrent=int(entry["max_concurrent"]) if entry.get("max_concurrent") is not None else None,
        node_type=NodeType(entry["node_type"]) if entry.get("node_type") else None,
        single_model_mode=(
            _bool_flag(entry["single_model_mode"])
            if entry.get("single_model_mode") is not None else None
        ),
        # #439: residency enforcement, declarative like the flag above. Absent in exports
        # predating #439 → no change, so an old document never switches a machine's holds on.
        residency_enabled=(
            _bool_flag(entry["residency_enabled"])
            if entry.get("residency_enabled") is not None else None
        ),
        # #434: the lever, in the column's three states rather than two. A key naming a boolean is the
        # operator's override; a key whose value is `null` is the statement "hand it back to the engine
        # family", which is the only spelling that reaches NULL; a key the entry does not carry is not a
        # proposal at all, so an export written before #434 re-imports without touching anybody's lever.
        stream_to_upstream=(
            _bool_flag(entry["stream_to_upstream"])
            if entry.get("stream_to_upstream") is not None
            else ("default" if "stream_to_upstream" in entry else None)
        ),
        allow_nested_router=(
            _bool_flag(entry["allow_nested_router"])
            if entry.get("allow_nested_router") is not None else None
        ),
        model_access_mode=(
            ModelAccessMode(str(entry["model_access_mode"])) if entry.get("model_access_mode") else None
        ),
        model_selection=selection,
        share_scope=ShareScope(entry["share_scope"]) if entry.get("share_scope") else None,
        # #693: presence, not truthiness — `"share_windows": []` is the statement "no schedule", the
        # same way `"entries": []` means an empty pool, while an entry that omits the key proposes
        # nothing. The #141 gate this travels behind is the sharing check below, on minutes.
        share_windows_json=_windows_entry(entry),
        # "" is a proposal to clear the label, None is "the entry says nothing about it".
        display_name=(
            str(entry["display_name"]).strip() if entry.get("display_name") is not None else None
        ),
    )


def _note_restore(
    result: dict[str, Any], *, kind: str, server: str, changes: list[str], model: str | None = None
) -> None:
    """One foreign row this import wrote *because* the caller declared a restore (#286).

    Called only when the flag was set and the write landed on a server somebody else owns and actually
    moved something, so the list stays empty for an ordinary import and for a restore confined to the
    importer's own fleet. `changes` is the same sentence list the trail row carries: the response and
    the owner's history then say the thing once, in the same words, instead of each inventing a shape.

    The `kind` label is what makes the list readable without a schema — a server's settings, a price
    and a capability declaration are three different things an operator may want to undo separately,
    and a bare list of sentences does not say which.
    """
    row: dict[str, Any] = {"kind": kind, "server": server, "changes": list(changes)}
    if model is not None:
        row["model"] = model
    result["restore_rows"].append(row)


NESTED_PENDING = "pending"


def _note_nested_verdict(server: Server, result: dict[str, Any], log: Any) -> None:
    """Report #139's nested-router outcome for one entry this import actually applied (#296).

    Called on the create and the update path only — an entry skipped for its name, its URL or a
    refused field declares nothing, and counting it would report a verdict for a row the document
    never touched. The verdict itself is `discovery.nested_router_verdict`, the same derivation the
    card's tag and `ServerOut.nested_router` read, so the import cannot state an outcome that the
    page disagrees with.

    Three states, because the third is the one an importer hits most often and the one with no
    sentence today:

    * **refused** — the stored fingerprint says another buncha.ai and the gate is off, so this row
      routes nothing. A warning line: an import that reports `servers_updated: 20` while two of them
      are inert is the silence this ticket is about.
    * **allowed** — fingerprint says router, gate on. Logged, not warned: this is the operator's
      explicit opt-in, and they want it visible when auditing a fleet.
    * **pending** — the gate is on but the endpoint has never been fingerprinted, which is *every*
      server this import creates: the importer never probes (a first boot must not block on
      unreachable engines), so nothing yet knows what runs at that URL. It is reported rather than
      folded into `allowed` for the same reason `nested_router_verdict` returns None instead of a
      pass (#239's rule about unknown protocols) — an entry saying `allow_nested_router: true` is a
      request, not a verdict, and a script that reads "allowed" from the import response and stops
      looking would ship a fleet it believes is nested-on-purpose.

    An entry that declares no opt-in and has no fingerprint says nothing at all: that is the normal
    case for a real engine, and a counter for it would bury the two that matter.
    """
    verdict = nested_router_verdict(server)
    if verdict is None:
        if not server.allow_nested_router:
            return
        result["servers_nested_pending"] += 1
        result["nested_servers"].append({"server": server.name, "verdict": NESTED_PENDING})
        log.info("config_server_nested_pending", name=server.name,
                 reason="allow_nested_router is on, but this endpoint has never been fingerprinted, "
                        "so whether it is another buncha.ai is not known yet; the first discovery "
                        "cycle answers it (#296)")
        return
    if verdict == NESTED_REFUSED:
        result["servers_nested_refused"] += 1
        log.warning("config_server_nested_router", name=server.name, verdict=verdict,
                    reason=NESTED_REFUSED_NOTICE)
    else:
        result["servers_nested_allowed"] += 1
        log.info("config_server_nested_router", name=server.name, verdict=verdict)
    result["nested_servers"].append({"server": server.name, "verdict": verdict})


async def _apply_servers(
    db: AsyncSession, section: Any, admin_id: int, result: dict[str, Any], *, restore: bool = False
) -> None:
    log = get_logger("config")
    allow_private = get_settings().allow_private_engine_urls
    for entry in section or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        # #658: truthy presence, like every other enum read in this module — an explicit `null` or
        # `""` is the entry saying nothing, not a value to feed the constructor. `.get(k, default)`
        # returned the null/"" whenever the key was present, and the constructor's `ValueError` was
        # the 500 (and the first-boot brick) that door now refuses before any row moves.
        connect_mode = ConnectMode(entry.get("connect_mode") or ConnectMode.tunnel.value)
        # #677: the name a config document types resolves in any case, so an entry spelling an
        # existing server `Box-D` edits that server instead of trying to create a second one.
        existing = await active_server_by_name(db, name)
        if existing is None:
            # #207: bulk setup used to accept any non-empty name, so an import could create a
            # server whose name contains the `/` separator — which corrupts `split_prefixed`'s
            # first-slash split and makes that server's models unroutable by their public ids.
            # REST and the web form already enforced the slug; the importer now does too, and a
            # name that is a live account's username is refused for the same namespace reason.
            # Both checks run only on create: a grandfathered name already in the database (e.g.
            # one with spaces) stays importable, exactly as a rename grandfathers it.
            if not is_slug(name):
                log.warning("config_server_skipped", name=name, reason=SLUG_HINT)
                result["servers_skipped"] += 1
                continue
            taken = await server_name_taken(db, name)
            if taken is not None:
                log.warning("config_server_skipped", name=name, reason=taken)
                result["servers_skipped"] += 1
                continue
            engine_url = str(entry.get("engine_url") or "http://127.0.0.1:8000")
            # #284/#1039: the entry's transport verdict is stored with the row, so an imported fleet
            # shows the same badge as one registered through the API or the form. A tunnel row's badge
            # tracks whether the generated command dials ws:// with the token in the clear.
            entry_verdict: EngineUrlVerdict | None = None
            if connect_mode == ConnectMode.direct:
                try:
                    verdict = validate_engine_url(engine_url, allow_private=allow_private)
                except ValueError as exc:  # SSRF guard (§11): skip the unsafe row
                    log.warning("config_server_skipped", name=name, reason=str(exc))
                    result["servers_skipped"] += 1
                    continue
                entry_verdict = verdict
            else:
                # #951: a tunnel entry's URL is never dialled by this router, but the same document is what
                # an operator can export and re-import, and the server's command is printed from it. Skip the
                # entry whose URL is not a URL.
                try:
                    validate_tunnel_engine_url(engine_url)
                except ValueError as exc:
                    log.warning("config_server_skipped", name=name, reason=str(exc))
                    result["servers_skipped"] += 1
                    continue
            server = Server(
                owner_id=admin_id,
                name=name,
                # #207: the label rides the entry as free text; absent means no label.
                display_name=_display_name_entry(entry),
                connect_mode=connect_mode,
                engine_url=engine_url,
                # #284/#1039: warning state from the guard above (direct) or the generated
                # router URL's scheme (tunnel); an exported entry carries no engine key, so the log
                # line says the row has none rather than implying a leaked credential.
                insecure_transport=(
                    tunnel_router_url_insecure(get_settings())
                    if connect_mode == ConnectMode.tunnel
                    else bool(entry_verdict and entry_verdict.insecure_transport)
                ),
                engine_address_public=bool(entry_verdict and entry_verdict.public),
                # `if not None`, not `or 8`: #697 made 0 a value with meaning (**no ceiling**), and
                # `entry.get("max_concurrent") or 8` would turn an operator's deliberate 0 into 8.
                max_concurrent=(int(entry["max_concurrent"])
                                if entry.get("max_concurrent") is not None else 8),
                node_type=NodeType(entry.get("node_type") or NodeType.auto.value),
                share_scope=ShareScope(entry.get("share_scope") or ShareScope.owner.value),
                # #693: read through `_share_window_list`, which is the cast the import door also
                # checks (#787's rule that the table and the appliers stay one fact: the drift guard in
                # `test_config_entry_values.py` reads this line). Presence rather than truthiness, though
                # the two agree here: `"share_windows": []` says "no schedule", and so does a key the
                # document does not carry, because on a server that does not exist yet both mean the row
                # every export written before this field describes — shared whenever its scope allows.
                share_windows_json=(json.dumps(_share_window_list(entry["share_windows"]))
                                    if entry.get("share_windows") is not None else "[]"),
                # #98: single-model mode at creation (default False = historical interleaving).
                # #255: a config document that names the key is an explicit human statement about
                # this machine, so it stamps the flag as owned and inference never runs. An entry
                # that omits it keeps the marker NULL — a declarative document that says nothing
                # must not silently opt a server out of inference forever.
                single_model_mode=_bool_flag(entry.get("single_model_mode")),
                single_model_human_set_at=(
                    utcnow() if entry.get("single_model_mode") is not None else None
                ),
                # #139 (additive): absent in exports predating #139 → default gate.
                allow_nested_router=_bool_flag(entry.get("allow_nested_router")),
                # #439: residency enforcement at creation (default False = today's fair
                # interleaving). No ownership stamp, because nothing is ever inferred here.
                residency_enabled=_bool_flag(entry.get("residency_enabled")),
                # #434: the lever at creation. An entry that names a boolean is the operator's override;
                # an entry that omits the key, or says `null`, leaves the column NULL, which is the state
                # ruling 23215 wants of a machine nobody has decided about — the engine family's statement
                # decides, and today that is off for every family until a probe earns it.
                stream_to_upstream=(
                    _bool_flag(entry["stream_to_upstream"])
                    if entry.get("stream_to_upstream") is not None else None
                ),
                # #99: availability control on create (mode defaults to blocklist, selection empty).
                model_access_mode=ModelAccessMode(
                    entry.get("model_access_mode") or ModelAccessMode.blocklist.value
                ),
                # #787: `_name_list`, the cast the door checks. The comprehension this replaces
                # iterated whatever was there, so a scalar 500ed the route and a string "abc" stored
                # three one-letter model names.
                model_selection_json=json.dumps(_name_list(entry.get("model_selection"))),
                # #239: protocols_json keeps the column's own default ("[]" = never probed). A stale
                # `protocols` key in an older export is ignored with a warning rather than seeding a
                # dialect the engine was never asked about.
            )
            note_stale_protocols(entry, name, log)
            if connect_mode == ConnectMode.tunnel:
                server.tunnel_token_hash = hash_token(generate_tunnel_token())
            db.add(server)
            await db.commit()
            if entry_verdict is not None:
                note_insecure_transport(name, entry_verdict, carries_key=False)
            result["servers_created"] += 1
            # #296: a created row can only ever be `pending` here — the importer runs no probe, so
            # nothing yet knows what answers at that URL. Reporting it is the point: an entry that
            # asks for nesting is a request, and the response says so instead of staying quiet until
            # the health loop has an answer.
            _note_nested_verdict(server, result, log)
        else:
            proposed = _entry_changes(entry, name, log)
            # #243: an import may only REDUCE a server owned by somebody else, and never re-point or
            # re-credential it. Like #141's share rule the entry is applied field by field — a
            # refused field is logged and skipped rather than failing the whole import, because a
            # fleet export has to stay re-importable. `restore` (#286) lifts the reduce-only half of
            # that split for a document its operator declares to be a backup; the credential half is
            # not lifted, an export never carried either value, and the log line below still names
            # whatever was refused.
            allowed, refused = await split_import_changes(
                db, existing, admin_id, proposed, restore=restore
            )
            for reason in refused:
                log.warning("config_server_field_skipped", name=name, reason=reason)
            before = await snapshot(db, existing)
            actor = await db.get(User, admin_id)
            allowed_scope: ShareScope | None = None  # whatever the #141 rule below actually applied
            allowed_schedule: str | None = None  # #693, same: what the #141 minute test accepted
            url_verdict: EngineUrlVerdict | None = None  # #284: badged after the entry actually lands

            if allowed.engine_url is not None and allowed.engine_url != existing.engine_url:
                # The row's mode decides whether the SSRF guard runs, not the entry's (#945). The entry's
                # `connect_mode` defaults to `tunnel` above when the document says nothing, and an update
                # never changes this row's mode, so reading the entry's value meant a partial entry —
                # `{"name": ..., "engine_url": ...}`, which is exactly what re-pointing one machine looks
                # like — skipped the guard entirely. What that stored was everything `validate_engine_url`
                # refuses: the always-blocked metadata set, a private address under #277's hardened
                # posture, and credentials in the URL (#275), then dialled by discovery, health and the
                # proxy. Reachable from both doors, because `split_import_changes` is a no-op for a row the
                # actor owns and #336 opened the scoped route to ordinary accounts.
                if existing.connect_mode == ConnectMode.direct:
                    try:
                        verdict = validate_engine_url(allowed.engine_url, allow_private=allow_private)
                    except ValueError as exc:  # SSRF guard (§11): skip the unsafe update
                        log.warning("config_server_skipped", name=name, reason=str(exc))
                        result["servers_skipped"] += 1
                        continue
                    existing.insecure_transport = verdict.insecure_transport  # #284
                    existing.engine_address_public = verdict.public  # #1037
                    # Logged after the commit below, with the key as it stands afterwards — an import
                    # may have just set or cleared it, and the line is about the saved row.
                    url_verdict = verdict
                else:
                    # #951: the same row-mode rule, applied to the guard a tunnel row does need. Nothing
                    # dials this URL, so the address policy stays out of it — but `connect-instructions`
                    # and *Regenerate token* print it back inside the command an operator pastes, and the
                    # document this came from is itself re-importable.
                    try:
                        validate_tunnel_engine_url(allowed.engine_url)
                    except ValueError as exc:
                        log.warning("config_server_skipped", name=name, reason=str(exc))
                        result["servers_skipped"] += 1
                        continue
                existing.engine_url = allowed.engine_url
            if existing.connect_mode == ConnectMode.tunnel:
                # #1039: a tunnel row's badge tracks the current generated router URL scheme.
                existing.insecure_transport = tunnel_router_url_insecure(get_settings())
            if allowed.max_concurrent is not None:
                existing.max_concurrent = allowed.max_concurrent
            if allowed.node_type is not None:
                existing.node_type = allowed.node_type
            if entry.get("share_scope"):
                # #141: sharing on a server the importer does not own is the owner's
                # prerogative — an import entry may only narrow it; a widening share_scope
                # is skipped (logged) while the entry's other fields still apply.
                new_scope = ShareScope(entry["share_scope"])
                error = await sharing_widen_check(db, existing, admin_id, new_scope, None)
                if error is not None:
                    log.warning("config_server_share_skipped", name=name, reason=error)
                    allowed_scope = None
                else:
                    existing.share_scope = new_scope
                    allowed_scope = new_scope
            if allowed.share_windows_json is not None:
                # #693: the schedule is #141 material, so a foreign entry may only narrow it — and
                # "narrower" is the minute test ruling 24662 ¶2 set, not a comparison of window lists.
                # A widening is skipped and named, exactly as a widening `share_scope` above is: the
                # import stays additive and the entry's other fields still land.
                schedule_error = await sharing_widen_check(
                    db, existing, admin_id, None, None, allowed.share_windows_json
                )
                if schedule_error is not None:
                    log.warning("config_server_schedule_skipped", name=name, reason=schedule_error)
                else:
                    existing.share_windows_json = allowed.share_windows_json
                    allowed_schedule = allowed.share_windows_json
            # #98: declarative like max_concurrent — a present key is applied, absent leaves
            # the server's flag untouched.
            # #255: the stamp is on the *change*, not on the key being present. Every export
            # writes `single_model_mode`, so re-importing one's own export (or a #286 restore of
            # it) is a round trip rather than a decision, and stamping on presence would retire
            # inference across the fleet the moment somebody re-applied a document. Naming a
            # value the server does not already hold is the statement that means "this is mine".
            if allowed.single_model_mode is not None and (
                allowed.single_model_mode != existing.single_model_mode
            ):
                existing.single_model_mode = allowed.single_model_mode
                existing.single_model_human_set_at = utcnow()
            # #139: declarative config can open (or close) the nesting gate; the change
            # takes effect on the next discovery cycle, same as the REST/SSR paths. #243 keeps
            # opening it owner-only, so an admin's entry can only close a foreign server's gate.
            if allowed.allow_nested_router is not None:
                existing.allow_nested_router = allowed.allow_nested_router
            # #439: declarative like the flags above — a present key applies, an absent one leaves
            # the server's setting alone. `split_import_changes` already routed this through the
            # reduce-only gate, so on a foreign server this line can only ever be switching holds
            # *off*; turning them on for somebody else's machine is refused before it gets here.
            if allowed.residency_enabled is not None:
                existing.residency_enabled = allowed.residency_enabled
            # #434: declarative like the flags above — a key naming a boolean writes that override, a key
            # saying `null` writes the column's third state (the engine family decides), and an absent key
            # leaves the row alone. `split_import_changes` has already run this through the reduce-only
            # gate, resolving `null` against the server's own engine family first, so on a foreign row
            # these two lines can only ever take the lever off.
            if allowed.stream_to_upstream is not None:
                existing.stream_to_upstream = (
                    None if allowed.stream_to_upstream == "default" else allowed.stream_to_upstream
                )
            # #207: declarative like the flags above — a present label applies, "" clears it back
            # to none, an absent key leaves the server's label alone (an import of an older export
            # must not strip a label the instance has since acquired). Renaming is a lever an admin
            # keeps on a foreign server too (#243 B2), so the label and name stay applicable.
            if entry.get("display_name") is not None:
                existing.display_name = _display_name_entry(entry)
            # #239: nothing writes protocols_json here. A stale `protocols` key on the entry was
            # already reported by `_entry_changes` and dropped — the engine's probe is the only
            # writer, so an import can neither seed nor replace what a server reports it speaks.
            # #99: mode and selection are declarative — present keys are applied, absent
            # ones leave the server's control untouched (an explicit empty selection clears).
            if allowed.model_access_mode is not None:
                existing.model_access_mode = allowed.model_access_mode
            if allowed.model_selection is not None:
                existing.model_selection_json = json.dumps(allowed.model_selection)
            db.add(existing)
            await db.commit()
            # #284: logged after the commit — an entry that applied no other change still saved this
            # verdict, and the key is read afterwards because the row may have just gained or lost one.
            if url_verdict is not None:
                note_insecure_transport(name, url_verdict, carries_key=bool(existing.engine_api_key_enc))
            result["servers_updated"] += 1
            # #243 D: whatever of this entry landed on someone else's server is recorded, including
            # a share narrowing #141 allowed; the fields it refused are in the log line above.
            # #286: an entry applied under `?restore=true` records itself as a restore rather than as
            # an import, because the two say different things about the same raise — an owner reading
            # "by a config import" beside a concurrency that went *up* would conclude #243 had been
            # broken, when what happened is that somebody restored a backup across the owner boundary.
            summary = describe(
                before,
                replace(allowed, share_scope=allowed_scope, share_windows_json=allowed_schedule),
            )
            foreign = existing.owner_id != admin_id
            if actor is not None:
                await record_edit(
                    db,
                    existing,
                    actor,
                    summary,
                    source=EDIT_SOURCE_CONFIG_RESTORE if restore else EDIT_SOURCE_CONFIG_IMPORT,
                )
            if restore and foreign and summary:
                _note_restore(result, kind="server fields", server=name, changes=summary)
            # #296: the row's nested-router outcome as it now stands. A fingerprint from an earlier
            # probe survives an edit, so an update can report a real refusal — including one this
            # entry just opened by turning the gate off — without probing anything.
            _note_nested_verdict(existing, result, log)


async def _apply_virtual(db: AsyncSession, section: Any, admin_id: int, result: dict[str, int]) -> None:
    """Apply the `virtual_profiles` section: create what is missing, update what exists.

    **A profile this import creates is shared as its entry says (#26).** The point of the first-boot
    seed is that a fresh install routes out of the box, and a starter pool that only its owner can
    route shares that with nobody — a second account gets nothing from a `fastest` pool it cannot
    name in a request. The importer is creating *their own* row, so taking `share_scope` from the
    entry is that account deciding how to share their own object; #141's "may narrow, never widen"
    rule is about acting on **another account's** object and is untouched here. An absent key keeps
    the column's default (`owner`), which is what an entry written before #26 means.

    **`owner` is read as information, never as an instruction.** Profiles an import creates belong to
    the account running the import; naming a third account would hand somebody else's object to the
    importer, and naming an existing row's owner would move it. `build_config` writes the field so a
    document says whose pool it was, and re-importing someone else's export still does not recreate
    their ownership.

    **An existing profile keeps its sharing unless the entry tightens it.** The #141 ladder
    (`all` → `specific` → `owner`) is the test, and here it is not an ownership rule: a config
    document is an artifact people replay, so re-importing a file written before somebody narrowed
    a pool must not hand that pool back to every account. A widening is logged and skipped while the
    other fields the entry names still land, exactly as a refused server field is; a narrowing
    applies, including under `?restore=true`, which lifts #243's owner boundary but never a widening
    (#286 says so about servers and the same sentence holds for pools).

    **`strategy` and `entries` apply on presence (#301), which is what makes the paragraph above
    readable at all.** A profile section where only `share_scope` is declarative would otherwise be a
    rule nobody can guess from a document: an operator who edits one line of `config.yaml` to share a
    pool ("make this pool shared") empties the pool they were editing, because an omitted `entries`
    used to become `[]` and an omitted `strategy` became `any`. The route's own promise is that "a
    field the document omits is left alone", and the server section already keeps it for every field
    that arrived later — `display_name` (#207), `protocols` (#239), `single_model_mode` (#255). An
    explicit `"entries": []` still clears the pool: that is a statement, not an omission. `build_config`
    exports both keys always, so a round trip through `GET /config` still lands every field.

    Rows are matched by owner and live name (#168 gap 2), so a restart neither duplicates a seed nor
    resurrects a tombstone.
    """
    log = get_logger("config")
    for entry in section or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or not is_slug(name):
            continue
        strategy = VirtualStrategy(entry.get("strategy") or VirtualStrategy.any.value)
        # #787: `_name_list` is the cast the door checks, and it reads a `{model: …}` item as the name
        # `_profile_entries` reads back on the way out, instead of `str()`-ing the whole map into a
        # model called `{'model': 'qwen'}`. A value that is not a list stays *no statement* rather
        # than becoming `[]`: #301 reserves an explicit empty list for "this pool is empty", and an
        # applier reached past the door must not hand back a pool nobody meant to clear.
        raw_entries = entry.get("entries")
        entries_json = (
            json.dumps([{"model": m} for m in _name_list(raw_entries)])
            if isinstance(raw_entries, list) else None
        )
        # Presence, not truthiness, for `entries`: `"entries": []` is the statement "this pool is
        # empty" and must still clear it, while an entry that omits the key is editing something
        # else (#301). `strategy` is the opposite, and matches how it is read above: a falsy value
        # is the entry saying nothing (#658), so it leaves the profile's strategy alone rather than
        # writing a default it never named.
        has_strategy = bool(entry.get("strategy"))
        has_entries = "entries" in entry and entries_json is not None
        # #992: `params` is present-semantics like `entries`: an explicit `{}` clears the defaults,
        # while an entry that omits the key leaves the profile's params alone. The door has already
        # validated the mapping through parse_params_json, so this cast cannot fail on a passed door.
        raw_params = entry.get("params")
        has_params = "params" in entry and isinstance(raw_params, dict)
        params_json = parse_params_json(json.dumps(raw_params)) if has_params else None
        # #168 gap 2: match live rows only — a tombstone releases its name slot, so
        # the import creates a fresh profile instead of resurrecting the dead one.
        # #677: the match folds case, so an entry called `Fast` edits the owner's `fast`.
        existing = await active_profile_by_name(db, admin_id, name)
        if existing is None:
            db.add(VirtualProfile(
                owner_id=admin_id, name=name, strategy=strategy,
                # A new pool with nothing named in its entry is an empty pool, as it was before #787.
                entries_json=entries_json if entries_json is not None else "[]",
                params_json=params_json if params_json is not None else "{}",
                share_scope=ShareScope(entry.get("share_scope") or ShareScope.owner.value),
            ))
            result["profiles_created"] += 1
        else:
            if has_strategy:
                existing.strategy = strategy
            if has_entries and entries_json is not None:
                existing.entries_json = entries_json
            if has_params and params_json is not None:
                existing.params_json = params_json
            if entry.get("share_scope"):
                new_scope = ShareScope(entry["share_scope"])
                if scope_narrowing_ok(existing.share_scope, new_scope):
                    existing.share_scope = new_scope
                else:
                    # Named, and named beside the fields that did land: an operator whose document
                    # says `all` and whose pool says `owner` needs to know the pool still says
                    # `owner`, rather than reading `profiles_updated` as though the sharing moved.
                    # The list names only keys the entry actually carried (#301) — claiming that
                    # "strategy and entries were applied" for an entry that named neither would send
                    # someone looking for an edit that was never made.
                    landed = [f for f, ok in (("strategy", has_strategy), ("entries", has_entries),
                                              ("params", has_params))
                              if ok]
                    log.warning(
                        "config_profile_share_skipped",
                        name=name,
                        reason=(f"would widen a pool's audience from {existing.share_scope.value} to "
                                f"{new_scope.value}; an import may only narrow it (#26). "
                                + ("The entry's " + " and ".join(landed) + " were applied."
                                   if landed else "The entry named no other field.")),
                    )
            db.add(existing)
            result["profiles_updated"] += 1
        await db.commit()


async def _apply_costs(
    db: AsyncSession, section: Any, result: dict[str, Any], *, actor_id: int, restore: bool = False
) -> None:
    """Apply the `model_costs` section (§10.1, #253).

    A version-2 entry names its server and writes only the row it names: a price belongs to a model
    *on one box*, so the same id hosted elsewhere keeps its own number. A version-1 entry carries no
    server and therefore stays fleet-wide — that is what a document written before #253 means, and
    attributing its number to a server the file never named would be inventing a fact. What version 1
    no longer reaches is a tombstoned row or a row on a deleted server (#229's rule), which is the
    half of the old bug that billed a live server from a row nothing routes to.

    **Prices are the importing account's to set (#243).** This route is admin-only and writes without
    asking anybody, so without this check it would be a door around the strict-owner rule: an entry
    naming a server the importer does not own is skipped and counted, exactly as the capability section
    skips a server it cannot find, rather than failing the document or repricing someone else's
    machine. A version-1 fleet-wide entry therefore reaches only the importer's own live rows.

    **`?restore=true` lifts that rule and says so out loud (#286).** A config document is what an
    operator re-applies when they broke a configuration, and a restore that could not reprice a foreign
    model would leave the broken half of the fleet broken while the history, users and keys survive —
    the trade the maintainer accepted for a backup. So under the flag a foreign row is written, recorded
    in that server's edit history with the `config_restore` surface naming the three numbers that moved,
    announced to its owner as every foreign write is, and listed in the response's `restore_rows`. The
    row still has to exist: a price is not invented here any more than it is without the flag, so an
    entry naming a model no engine has advertised onto the server yet stays a skip.

    Entries are skipped rather than fatal in the two ways an import legitimately runs ahead of the
    fleet — the server is not in this instance yet, the model has not been discovered onto it yet —
    logged and counted exactly like the capability section, so re-importing once the server is online
    applies the price instead of inventing a `ServerModel` row the engine never advertised.
    """
    log = get_logger("config")
    # Live servers read once: the version-1 branch needs to know which servers a fleet-wide entry may
    # reach, and a restore needs each foreign server's name and owner to record what it repriced. A
    # deleted server is absent from this map for both reasons, as #229's rule already excludes its rows.
    live = {
        s.id: s
        for s in (await db.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
        if s.id is not None
    }
    actor: User | None = None
    for entry in section or []:
        if not isinstance(entry, dict):
            continue
        model = str(entry.get("model") or "").strip()
        if not model:
            continue
        cin = entry.get("cost_in_per_mtok")
        ccached = entry.get("cost_cached_in_per_mtok")
        cout = entry.get("cost_out_per_mtok")
        server_name = str(entry.get("server") or "").strip()
        if server_name:
            server = await active_server_by_name(db, server_name)
            if server is None:
                log.warning("config_model_costs_skipped", server=server_name, model=model,
                            reason="unknown server")
                result["costs_skipped"] += 1
                continue
            if server.owner_id != actor_id and not restore:
                log.warning("config_model_costs_skipped", server=server_name, model=model,
                            reason=PRICE_RULE)
                result["costs_skipped"] += 1
                continue
            rows = (await db.exec(select(ServerModel).where(
                ServerModel.server_id == server.id,
                ServerModel.model_id == model,
                ServerModel.deleted_at.is_(None),
            ))).all()
            if not rows:
                log.warning("config_model_costs_skipped", server=server_name, model=model,
                            reason="model not discovered yet; re-import once the server is online")
                result["costs_skipped"] += 1
                continue
        else:
            # Version 1, fleet-wide by definition — but without a restore, fleet-wide means the
            # *importer's* fleet (#243): a price is the server owner's to set, so a foreign server's
            # rows are out of reach whatever the document's version. `restore` widens that to every
            # live server, which is the whole point of the flag (#286). Live rows only: a tombstoned
            # row is #229's refusal, and a row whose server has been deleted has nothing to bill.
            reachable = {
                sid for sid, srv in live.items() if restore or srv.owner_id == actor_id
            }
            rows = [
                row for row in (await db.exec(select(ServerModel).where(
                    ServerModel.model_id == model,
                    ServerModel.deleted_at.is_(None),
                ))).all() if row.server_id in reachable
            ]
            if not rows:
                log.warning(
                    "config_model_costs_skipped",
                    model=model,
                    reason=(
                        "no live server carries this model id"
                        if restore
                        else "no live row on a server this account owns carries this model id"
                    ),
                )
                result["costs_skipped"] += 1
                continue
        # Per server, because a trail row belongs to one server: a version-1 entry that reprices the
        # same id on three machines writes three history lines, and each of those three owners has to
        # see the one that landed on theirs.
        foreign_lines: dict[int, list[str]] = {}
        for row in rows:
            before = {key: getattr(row, key) for key, _ in PRICE_FIELDS}
            if cin is not None:
                row.cost_in_per_mtok = float(cin)
            if ccached is not None:
                row.cost_cached_in_per_mtok = float(ccached)
            if cout is not None:
                row.cost_out_per_mtok = float(cout)
            db.add(row)
            if restore:
                srv = live.get(row.server_id)
                if srv is not None and srv.owner_id != actor_id:
                    after = {key: getattr(row, key) for key, _ in PRICE_FIELDS}
                    foreign_lines.setdefault(row.server_id, []).extend(
                        describe_price_changes(before, after, model=model)
                    )
        await db.commit()
        result["costs_updated"] += len(rows)
        for server_id, sentences in foreign_lines.items():
            if actor is None:
                actor = await db.get(User, actor_id)
            srv = live[server_id]
            if actor is not None:
                await record_edit(db, srv, actor, sentences, source=EDIT_SOURCE_CONFIG_RESTORE)
            _note_restore(result, kind="model price", server=srv.name, model=model, changes=sentences)


async def _apply_capabilities(
    db: AsyncSession, section: Any, result: dict[str, Any], *, actor_id: int, restore: bool = False
) -> None:
    """Apply the `model_capabilities` section (#64 facts, #144 round-trip).

    An entry names its server and the bare engine model id, because a capability declaration is about
    a model on one box: the same id elsewhere is a different deployment with different facts. A
    present scope **replaces** that scope on the row, exactly as `PATCH /model-capabilities/{row}`
    does — `{}` clears it back to "inherit the engine's answer" — and an omitted scope is left alone.

    **A foreign server's overlay is applied and then recorded (#273), not skipped like a price.**
    #243 makes prices strictly the owner's, and this section was the one place that asymmetry was
    copied without the announcement that goes with it: it had no actor at all, so an administrator's
    import rewrote someone else's capability claims — which decide whether that machine is a routing
    candidate — and the owner's trail stayed empty. The 2026-10-31 answer keeps the surface
    owner-or-admin and fixes the trail instead: some writes legitimately cross the owner boundary, a
    restore above all, and a refusal would make a restore impossible while a record only makes it
    explainable. So each entry that moved a row on somebody else's server produces one `serveredit`
    line naming the scope and the flags, plus the usual `server_edited_by_admin` notice — the same
    sentence the REST PATCH writes, and nothing is recorded for the importer's own servers or for an
    entry that changed no flag.

    `restore` (#286) changes only the *surface* that line records, not what is applied: this section has
    never refused a foreign server, so there is nothing for the flag to lift here. It still matters to
    the owner, because a declaration that came back from a backup and a declaration that arrived from an
    ordinary import are different answers to "who else can change my model's capability tags, and how?".
    Rows a restore wrote are therefore listed in the response's `restore_rows` as well, so one call's
    whole cross-owner footprint reads in one place.

    Entries are skipped rather than fatal, in the two ways an import legitimately runs ahead of the
    fleet: the server is not in this instance yet, or the model has not been discovered onto it yet.
    Both are logged (`config_model_capabilities_skipped`) and counted, so re-importing once the
    server is online applies the declaration; silently creating a `ServerModel` row would invent a
    model the engine has never advertised. A value outside the vocabulary is skipped the same way,
    leaving the row's stored overlay untouched rather than half-written.

    **The overlay's size cap is enforced here too, as it is on the REST route (#298).**
    `PATCH /admin/api/v1/model-capabilities/{row}` refuses a blob above `MAX_OVERLAY_JSON_CHARS` and
    `docs/admin-api.md` states the limit beside that route, so a reader takes the bound to be the
    column's. It is: `stored_capabilities` parses this blob on every eligibility check, so an
    oversized overlay is engine time spent per candidate per request rather than a cosmetic excess.
    Vocabulary validation alone let a document store up to its own 2 MiB (#258) into that column, so
    an oversized result is skipped and counted exactly like an unknown flag — no failed document, no
    new counter, and the entry's rows keep the overlay they had rather than half of a new one.
    """
    log = get_logger("config")
    actor: User | None = None
    for entry in section or []:
        if not isinstance(entry, dict):
            continue
        server_name = str(entry.get("server") or "").strip()
        model = str(entry.get("model") or "").strip()
        if not server_name or not model:
            continue
        server = await active_server_by_name(db, server_name)
        if server is None:
            log.warning("config_model_capabilities_skipped", server=server_name, model=model,
                        reason="unknown server")
            result["capabilities_skipped"] += 1
            continue
        rows = (await db.exec(select(ServerModel).where(
            ServerModel.server_id == server.id,
            ServerModel.model_id == model,
            ServerModel.deleted_at.is_(None),
        ))).all()
        if not rows:
            log.warning("config_model_capabilities_skipped", server=server_name, model=model,
                        reason="model not discovered yet; re-import once the server is online")
            result["capabilities_skipped"] += 1
            continue
        try:
            declared = (validate_flags(entry["declared"], field="declared")
                        if entry.get("declared") is not None else None)
            protocols = (validate_protocol_map(entry["protocols"], field="protocols")
                         if entry.get("protocols") is not None else None)
            # #502: a declared menu of thinking levels rides the same entry as the flags it sits beside
            # on the card, for the same reason — an exported fleet whose declared menus did not travel
            # would have to have them re-typed by hand, and on the engines that advertise nothing that
            # declaration is the only thing the row will ever know. `declared_levels_json` is what the
            # REST PATCH calls too, so replace-not-merge, `{}` as the only clear, and provenance set by
            # the route rather than the caller are one implementation. A blob that fails any of it skips
            # the entry like an unknown flag does, leaving the row's stored menu untouched.
            levels_stored = (declared_levels_json(entry["reasoning"])
                             if entry.get("reasoning") is not None else None)
            context_supplied = "declared_context_length" in entry
            context_length = (validate_declared_context_length(entry.get("declared_context_length"))
                              if context_supplied else None)
        except (CapabilitiesError, ReasoningError) as exc:
            log.warning("config_model_capabilities_skipped", server=server_name, model=model,
                        reason=str(exc))
            result["capabilities_skipped"] += 1
            continue
        # Every row's blob is built and bounded before any of them is written. The stored overlay is
        # the entry's scope merged with what the row already holds, so the bound the REST route applies
        # can only be measured per row — and a row that breaks it must skip the *entry*, because
        # applying the rest would leave one model carrying half a declaration. Nothing is mutated above
        # this point, so a refusal here leaves every row exactly as it was (#298).
        staged: list[tuple[ServerModel, dict[str, Any], str]] = []
        for row in rows:
            before = overlay_scopes(row.capability_overlay_json)
            overlay = parse_overlay(row.capability_overlay_json)
            stored = overlay_json(
                declared if declared is not None else overlay.declared,
                protocols if protocols is not None else overlay.protocols,
            )
            staged.append((row, before, stored))
        try:
            for _row, _before, stored in staged:
                overlay_size_ok(stored)
        except CapabilitiesError as exc:
            log.warning("config_model_capabilities_skipped", server=server_name, model=model,
                        reason=str(exc))
            result["capabilities_skipped"] += 1
            continue
        summary: list[str] = []
        for row, before, stored in staged:
            row.capability_overlay_json = stored
            if context_supplied and row.declared_context_length != context_length:
                summary.append(
                    f"{model}: declared context length changed from "
                    f"{row.declared_context_length if row.declared_context_length is not None else 'unset'} "
                    f"to {context_length if context_length is not None else 'unset'}"
                )
                row.declared_context_length = context_length
            db.add(row)
            if levels_stored is not None:
                # Diffed per row like the flags beside it: two rows for one model id on one server are
                # rare but possible, and each may have held a different answer (one engine-read, one
                # nothing), so a single entry-wide sentence would misstate at least one of them.
                before_levels = parse_levels(row.reasoning_levels_json)
                after_levels = parse_levels(levels_stored)
                if after_levels != before_levels:
                    summary.append(
                        f"{model}: declared thinking levels changed from "
                        f"{levels_phrase(before_levels)} to {levels_phrase(after_levels)}"
                    )
                row.reasoning_levels_json = levels_stored
            if server.owner_id != actor_id:
                # Diffed per row, then merged into one line for the entry: an owner reading their
                # card wants "this declaration landed on my model", not one row per stored row.
                summary += describe_capability_changes(before, overlay_scopes(stored), model=model)
        await db.commit()
        result["capabilities_updated"] += len(rows)
        if summary and actor is None:
            actor = await db.get(User, actor_id)
        if summary and actor is not None:
            await record_edit(
                db,
                server,
                actor,
                summary,
                source=EDIT_SOURCE_CONFIG_RESTORE if restore else EDIT_SOURCE_CONFIG_IMPORT,
            )
        if restore and server.owner_id != actor_id:
            _note_restore(
                result, kind="capability overlay", server=server_name, model=model, changes=summary
            )


async def apply_config(
    cfg: dict[str, Any], *, admin_id: int, acknowledge_posture: bool = False, restore: bool = False
) -> dict[str, Any]:
    """Apply an imported config document. Additive/idempotent; returns per-section counts.

    The counts distinguish what landed from what was refused: `costs_skipped` and
    `capabilities_skipped` (#253, #144) are entries this instance could not attach a row to yet —
    a server that is not registered here, or a model no engine has advertised onto it yet. A price
    entry naming a server this account does not own is refused the same way (#243). A capability
    entry naming one is not: overlays stay owner-or-admin and are applied and then recorded in that
    server's edit history (#273). Nothing is deleted, and re-importing once the fleet is online
    applies the refused entries instead.

    **A document naming a stored credential is turned back whole (#325).** `notify_gotify_token` is a
    credential, not a preference, so it is dropped from exports (`exportable_overrides`) and refused on
    the way in: `ConfigRefusal` is raised before any section is applied and the route answers 422, so a
    file carrying it leaves this router exactly as it was rather than half-applied. That is also why the
    export *drops* the key instead of masking it — a masked placeholder arriving back here would be
    refused too, and an operator re-applying their own exported fleet would be told their file is bad.

    `acknowledge_posture` (#279) is the caller's own statement that it means a loosening: without
    it a settings row that would take `cookie_secure`, `allow_private_engine_urls` or
    `trusted_proxy_cidrs` off its hardened value is refused, counted as `posture_skipped`, and
    reported by name, while everything else in the document still applies. With it, the move lands
    and is announced three ways — `posture_changed` in the response with each key's old and new
    value, a `config_posture_changed` warning line, and a `config_posture_changed` event on the
    notification bus — because a fleet-wide push that turned a protection off should be visible to
    more than the account that ran it.

    Settings are applied before the server entries on purpose: an imported row is validated against
    the guard as it stands, so forcing `allow_private_engine_urls` on is what lets a document's
    private-address engines be admitted at all, and refusing it is what keeps them skipped.

    `restore` (#286) is a separate declaration from `acknowledge_posture`, and neither implies the
    other: restoring a backup is not a licence to take a protection off, and loosening a protection is
    not a licence to reprice someone else's models. With it, the importer's foreign-server entries stop
    being reduced to what #243 allows — a raised `max_concurrent`, a revealed hidden model, an opened
    nested-router gate, a preferred node and a **price** all land — because a config document is what an
    operator re-applies after breaking a configuration while the request history, users and keys have to
    survive. What it deliberately does not lift: an engine URL or engine key (an export never carried
    either), a minted or cleared tunnel token, a widened share scope (#141), a posture loosening
    (#279), or anything about a server the document cannot name yet.

    Because that is a door around an ownership rule, it is loud. Every foreign row it writes records
    itself with the `config_restore` surface so the owner's trail says "restored from a config document"
    rather than showing an unexplained raise, `server_edited_by_admin` reaches each owner as #243 D
    requires, the response reports `restore_applied` and `restore_rows` (one entry per recorded trail
    row, naming the server, the kind of row and the sentences the owner reads), and one
    `config_import_restore_applied` warning line names the actor, how many foreign servers moved and
    how many price rows were written.
    """
    result = import_result()
    # Refused before a single row moves (#325): a document naming a stored credential is turned back
    # whole, so no server, profile or price from it lands either.
    refusal = credential_in_document(cfg.get("settings"))
    if refusal is not None:
        get_logger("config").warning(
            "config_credential_refused", keys=credential_keys_in_document(cfg.get("settings"))
        )
        raise ConfigRefusal(refusal)
    # The actor is read first, before the settings section: #277's guard runs inside that write and
    # both its log line and its notification name who moved the switch, which is the one fact the
    # owner of a machine that just left routing needs. The same account the server sections act as,
    # and the same name the posture and restore announcements below use.
    factory = get_session_factory()
    async with factory() as db:
        actor = await db.get(User, admin_id)
    actor_name: str = actor.username if actor is not None else f"id {admin_id}"

    # Settings next (each override manages its own session), then the rest in one session.
    await _apply_settings(cfg.get("settings"), result, acknowledge_posture=acknowledge_posture,
                          actor_name=actor_name)
    async with factory() as db:
        await _apply_servers(db, cfg.get("servers"), admin_id, result, restore=restore)
        await _apply_virtual(db, cfg.get("virtual_profiles"), admin_id, result)
        await _apply_costs(db, cfg.get("model_costs"), result, actor_id=admin_id, restore=restore)
        await _apply_capabilities(
            db, cfg.get("model_capabilities"), result, actor_id=admin_id, restore=restore
        )
    if result["posture_changed"]:
        emit(ConfigPostureChanged(actor_name=actor_name,
                                  changes=dict(result["posture_changed"])))
    if result["restore_rows"]:
        # One line per import, not per row (#286): the flag is the operator saying "put this backup
        # back", and the fact worth keeping is who ran it and how far it reached. The rows themselves
        # are already durable in each server's history; this is the operator's own audit trail of the
        # call, so a restore that was run by mistake can be found in the log by who ran it.
        result["restore_applied"] = len(result["restore_rows"])
        log = get_logger("config")
        log.warning(
            "config_import_restore_applied",
            actor_name=actor_name,
            actor_id=admin_id,
            foreign_servers=len({row["server"] for row in result["restore_rows"]}),
            price_rows=sum(1 for row in result["restore_rows"] if row["kind"] == "model price"),
            # The rule itself, beside the rows: a reader of this line has to be able to tell what the
            # flag was allowed to lift from what it still refused, without opening the source.
            rule=RESTORE_RULE,
            rows=result["restore_rows"],
        )
    return result


# --------------------------------------------------------------------------- scoped import (#336)
# The two rules a scoped surface is built on, each kept as one sentence so the refusal, the route's
# docstring and the guide cannot state them three different ways.
SCOPED_SETTINGS_RULE = (
    "instance settings are admin-only, so a scoped import applies no settings row at all"
)
SCOPED_OWNERSHIP_RULE = (
    "a scoped import writes only rows this account owns or creates as its own; a row another account "
    "owns is skipped and named, and the rest of the document still applies"
)


def _foreign_row(section: str, entry: dict[str, Any]) -> dict[str, Any]:
    """One refused entry, named the way the document wrote it, so the caller can find it again."""
    row: dict[str, Any] = {"section": section}
    for key in ("name", "server", "model"):
        if entry.get(key) is not None:
            row[key] = str(entry[key])
    return row


def _keep_owned(entries: Any, *, section: str, key: str, user_id: int,
                owners: dict[str, int], foreign: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the entries this account may not write, reporting each one instead of failing the call.

    Skipping rather than refusing (#336's answer 2) is #243's precedent, and for the same reason: a
    document people replay has to stay re-importable, so an account that imports a file written when
    it owned more, or borrowed from somewhere else, gets a partial apply with the refused entries
    named rather than a 403 that hides which entry was the problem.

    A name nobody owns is *not* foreign: `key="name"` is a server or a profile the importer creates as
    its own, which is what rule 1 grants. A price or an overlay is different — neither has a
    create-as-mine path, since both attach to a server row — but an entry naming a server this
    instance does not have stays with the section's own skip counter (#253), because "not here yet" is
    not the same refusal as "not yours".
    """
    kept: list[dict[str, Any]] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        owner = owners.get(fold_name(str(entry.get(key) or "").strip()))
        if owner is not None and owner != user_id:
            foreign.append(_foreign_row(section, entry))
            continue
        kept.append(entry)
    return kept


async def _server_owners(db: AsyncSession) -> dict[str, int]:
    """Live server name → owner, keyed by the folded name (#677).

    Server names are global, so one map answers both halves, and `Box-D` and `box-d` are the same
    row — one key. A pair that differs only by case can only predate #677; if one exists, it
    collapses to whichever row the map reads last, and the section's own lookup edits the first
    match it finds. Nothing here invents a tie-break.
    """
    return {
        fold_name(s.name): s.owner_id
        for s in (await db.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
    }


async def _profile_owners(db: AsyncSession) -> dict[str, set[int]]:
    """Live profile name → the accounts that own one under it (#686's per-owner namespace).

    Profile names are namespaced per owner, so "does this name belong to somebody else?" is a
    question about the pair, not the name: the caller may own a pool of that name while a third
    account owns one with it too, and its own row is the one to apply. A name only someone else owns
    is a foreign row and must not be answered by creating the caller's own pool of that name. The key
    is folded (#677), so one pool answers an entry whatever case it was typed in.
    """
    owners: dict[str, set[int]] = {}
    for p in (await db.exec(
        select(VirtualProfile).where(VirtualProfile.deleted_at.is_(None))
    )).all():
        owners.setdefault(fold_name(p.name), set()).add(p.owner_id)
    return owners


def _foreign_profile_names(profile_owners: dict[str, set[int]], user_id: int) -> dict[str, int]:
    """The pool names to refuse: owned by someone, and not by this account.

    Named this way so `_keep_owned`'s ownership test works unchanged on a namespace that is per-owner
    rather than global; the owner id it reports is the other account's, which is whose pool it was.
    """
    return {name: min(ids) for name, ids in profile_owners.items() if user_id not in ids}


async def apply_scoped_config(
    cfg: dict[str, Any], *, user_id: int,
    acknowledge_posture: bool = False, restore: bool = False,
) -> dict[str, Any]:
    """Apply a config document as one account, on its own rows only (#336).

    This is the bulk surface a non-admin account has never had: both config routes were
    `require_admin`, so the route refused the *account* rather than the row and an ordinary account
    could not round-trip any of its own servers, pools, prices or overlays. The admin routes stay
    admin-only and this is a second pair beside them, not a relaxation of them.

    What it grants is exactly what an owner already has on the single-object routes: their own
    `max_concurrent` may go up, their own hidden models may come back, their own models may be
    repriced. #243's reduce-only rule is an admin acting on somebody else's machine, so it is not in
    play here at all — and because ownership is decided before the sections run, the same appliers run
    unchanged with the caller as the actor, which is what keeps #285's edit history, #141's narrowing,
    #301's presence-only profile fields and the create-only tunnel token intact rather than
    re-implementing them.

    What it refuses, in the shape the answer reports:

    * **the `settings` section, whole** — queue behaviour, the instance name, the posture keys and
      every other runtime key stay admin-only (the maintainer's rule, recorded the same day as the
      ticket). Filtering it key by key would let tuning rows through and refuse only posture, which is
      not the rule; `settings_keys` names what arrived and `posture_skipped` counts the posture keys
      among them, so #279's counter keeps meaning "a posture row this call refused".
    * **rows owned by another account**, entry by entry, listed in `foreign_rows`. A server, pool,
      price or overlay the caller does not own is skipped while the rest applies.
    * **both permission flags.** `restore` (#286) exists to cross the owner boundary, and on this
      surface there is nothing to widen — so it reports `restore_skipped` rather than doing nothing in
      silence. `acknowledge_posture` has nothing to acknowledge once settings are refused, and is
      reported the same way.

    A scoped answer always carries these counters, including when nothing was refused: `0` has to mean
    "nothing was refused this way", never "this router does not say".
    """
    result = import_result(scoped=True)
    factory = get_session_factory()
    async with factory() as db:
        actor = await db.get(User, user_id)
    actor_name = actor.username if actor is not None else f"id {user_id}"
    log = get_logger("config")

    settings = cfg.get("settings")
    if isinstance(settings, dict) and settings:
        keys = sorted(str(key) for key in settings)
        result["settings_skipped"] = 1
        result["settings_keys"] = keys
        result["posture_skipped"] = sum(1 for key in keys if key in POSTURE_SETTINGS)
        log.warning(
            "config_scoped_settings_skipped", actor_name=actor_name, actor_id=user_id,
            keys=keys, posture_keys=result["posture_skipped"], rule=SCOPED_SETTINGS_RULE,
        )
    if restore:
        result["restore_skipped"] = 1
        log.warning("config_scoped_restore_skipped", actor_name=actor_name, actor_id=user_id,
                    rule=SCOPED_OWNERSHIP_RULE)
    if acknowledge_posture:
        result["posture_ack_skipped"] = 1
        log.warning("config_scoped_posture_ack_skipped", actor_name=actor_name, actor_id=user_id,
                    rule=SCOPED_SETTINGS_RULE)

    async with factory() as db:
        server_owners = await _server_owners(db)
        profile_owners = await _profile_owners(db)
        foreign: list[dict[str, Any]] = []

        servers_in = _keep_owned(cfg.get("servers"), section="servers", key="name",
                                 user_id=user_id, owners=server_owners, foreign=foreign)
        # Profiles are per-owner, so the test is the pair: apply the caller's own row, skip a name
        # only somebody else owns, and let a name nobody owns be created as the caller's.
        profile_in = _keep_owned(
            cfg.get("virtual_profiles"), section="virtual_profiles", key="name",
            user_id=user_id, owners=_foreign_profile_names(profile_owners, user_id),
            foreign=foreign,
        )
        costs_in = _keep_owned(cfg.get("model_costs"), section="model_costs", key="server",
                               user_id=user_id, owners=server_owners, foreign=foreign)
        caps_in = _keep_owned(cfg.get("model_capabilities"), section="model_capabilities",
                              key="server", user_id=user_id, owners=server_owners, foreign=foreign)

        result["foreign_rows_skipped"] = len(foreign)
        result["foreign_rows"] = foreign
        for row in foreign:
            log.warning("config_scoped_row_skipped", actor_name=actor_name, actor_id=user_id,
                        rule=SCOPED_OWNERSHIP_RULE, **row)

        # The same appliers, with the caller as the actor and neither permission flag: every row
        # still in these sections is theirs or new, so no authority rule is being crossed here.
        await _apply_servers(db, servers_in, user_id, result, restore=False)
        await _apply_virtual(db, profile_in, user_id, result)
        await _apply_costs(db, costs_in, result, actor_id=user_id, restore=False)
        await _apply_capabilities(db, caps_in, result, actor_id=user_id, restore=False)

    if foreign or result["settings_skipped"] or result["restore_skipped"]:
        # One line for the call as well as one per refused row: what a scoped import refused is the
        # fact an operator wants in the log, and the per-row lines say which entry.
        log.warning(
            "config_scoped_import_refusals", actor_name=actor_name, actor_id=user_id,
            foreign_rows_skipped=result["foreign_rows_skipped"],
            settings_skipped=result["settings_skipped"],
            restore_skipped=result["restore_skipped"],
            posture_ack_skipped=result["posture_ack_skipped"],
            settings_rule=SCOPED_SETTINGS_RULE, ownership_rule=SCOPED_OWNERSHIP_RULE,
        )
    return result


# --------------------------------------------------------------------------- first-boot seed
async def _first_admin_id() -> int | None:
    factory = get_session_factory()
    async with factory() as db:
        admin = (
            await db.exec(select(User).where(User.is_admin == True).order_by(User.id))  # noqa: E712
        ).first()
        return admin.id if admin else None


async def _table_empty(model) -> bool:
    factory = get_session_factory()
    async with factory() as db:
        return not (await db.exec(select(model))).all()


async def seed_config_from_yaml() -> dict[str, Any]:
    """Seed settings/servers/virtual models from ``data/config.yaml`` on first boot only.

    The seed gets no posture acknowledgement (#279): this file is written on the machine it seeds,
    by whoever owns that machine, so refusing a row that would take a protection off is the right
    answer rather than an obstacle — and the environment is that box's own statement of intent. A
    row whose value already matches the environment is not a move at all, so a normal seed of a
    fresh box still sets everything it names.

    A credential written in this file is applied rather than refused (#325): `apply_config`'s
    whole-document refusal exists because a config document travels between machines, and this one
    does not — it was written on the box it seeds, by whoever owns that box. The value is encrypted on
    the way in and masked on the way out like any other stored credential, so the seed file is the one
    place a token may be declared and the router keeps only its envelope afterwards.
    """
    cfg = _load_yaml(get_settings())
    if not cfg:
        return {}
    log = get_logger("config")
    # A section of the wrong shape is dropped here, and only that section (#656). `POST /config`
    # refuses such a document whole, which is right for an import a caller is watching; a seed file
    # has no caller to answer, and `_load_yaml`'s own rule for a file it cannot parse is that a
    # malformed seed must not block startup. Today it does: `settings: [ {key: ..., value: ...} ]`
    # raises `AttributeError` inside `_apply_settings`, which is `main.py`'s lifespan, and the box
    # stops booting — a file edit that cannot be walked back without shell access. Dropping the bad
    # section keeps the rest of the file seeding, says which section and what it found, and costs a
    # router nothing it would have done anyway: the applier raised before writing a single row.
    for name, expected, found in malformed_sections(cfg):
        log.warning(
            "config_seed_section_skipped", path=str(get_settings().config_yaml_path),
            section=name, expected=expected, found=found,
            rule="a malformed seed section is skipped so the box still boots",
        )
        cfg.pop(name)
    _drop_unparsable_seed_entries(cfg, log)
    # No price or capability counters: a first boot has no discovered rows to attach either to, so
    # both sections are skipped here by design and only round-trip through `POST /config`.
    result = import_result(model_sections=False)

    if cfg.get("settings") and await _table_empty(Setting):
        # Named as the seed file rather than as an account: this write has no caller in front of it,
        # and if it turns the private-engine URL switch off (#277) the guard's log line and
        # notifications have to say where the move came from.
        await _apply_settings(cfg["settings"], result, actor_name="the first-boot seed file")

    if cfg.get("servers") and await _table_empty(Server):
        admin_id = await _first_admin_id()
        if admin_id is not None:
            factory = get_session_factory()
            async with factory() as db:
                await _apply_servers(db, cfg["servers"], admin_id, result)

    # Neither model costs nor model capabilities are seeded: on a first boot there are no discovered
    # rows to attach either to. Both round-trip through `POST /admin/api/v1/config` once the fleet is
    # online, which is the same contract the price surface already has.
    if cfg.get("virtual_profiles") and await _table_empty(VirtualProfile):
        admin_id = await _first_admin_id()
        if admin_id is not None:
            factory = get_session_factory()
            async with factory() as db:
                await _apply_virtual(db, cfg["virtual_profiles"], admin_id, result)

    if any(result.values()):
        log.info("config_seeded", **result)
    return result
