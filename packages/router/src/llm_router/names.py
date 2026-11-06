"""Model-id namespacing + slug validation (§6.5).

Concrete models are presented to clients as ``<server-name>/<engine-model-id>`` and virtual
profiles as ``<username>/<profile-name>``. The prefix makes a public model id unambiguous
across servers and users, so two servers hosting the same engine model no longer collapse into
one entry in ``/v1/models``.

The prefix is a *router-facing* namespace only: when a request is proxied the router rewrites
the outgoing ``model`` field back to the engine's own bare id (see ``proxy.router``), so an
upstream engine never sees ``apoc/…``.

Server names, usernames, and profile names are the router-controlled prefixes, so they are
restricted to a slug charset that can never contain the ``/`` separator. The engine-reported
model id (the part after the first slash) keeps whatever the engine reports, including dots
and further slashes; we always split on the FIRST slash only.

Because a blank server name used to become the literal ``server`` — and so collided on the
second registration — a new server with no name is given a generated ``<Verb>-<Creature>``
prefix instead (#207). ``suggested_server_name`` below produces it; it is joined with a dash
rather than a space precisely because ``SLUG_RE`` forbids spaces.

The same pair in a **space-joined** form serves the fields that are labels rather than ids
(#346): ``suggested_display_name``. The instance name on the Settings page and a server's
display name accept spaces, are never a public-id prefix, and are read by a person — handing
``Galloping-Goliath`` to a box whose own hint says "spaces are fine, e.g. Studio Mac" made the
generator look like a hostname generator, which is what the maintainer reported.
"""
from __future__ import annotations

import random
import re

# Letters, digits, dot, dash, underscore. No slash (the separator), no spaces, no other symbols.
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
SLUG_HINT = "Letters, numbers, dot, dash, or underscore only — no spaces or slashes."

# Minimum username length (#237). It used to be a bare `len(username) < 3` in the signup handler,
# `min_length=3` in the REST schema and `minlength="3"` in three templates — four sources for one
# rule, three of which the browser enforced before the server ever saw the form. The signup form,
# the admin's create-user form and `UserCreate` all read this constant now, and the templates
# render it, so they cannot drift. Nothing grandfather: an account whose stored name is shorter
# than this stays readable until someone edits it, and there is no compatibility branch for it.
MIN_USERNAME_LEN = 5


def is_slug(value: str) -> bool:
    """True when ``value`` is safe to use as a namespace prefix (server name / username / profile name)."""
    return bool(value) and SLUG_RE.match(value) is not None


def public_id(prefix: str, rest: str) -> str:
    """Compose the public model id ``prefix/rest``."""
    return f"{prefix}/{rest}"


def split_prefixed(requested: str) -> tuple[str, str] | None:
    """Split a requested model id on the FIRST slash → ``(prefix, rest)``.

    Returns ``None`` when there is no slash (a bare model id). ``rest`` may itself contain
    slashes, so an engine id like ``meta-llama/Llama-3`` stays intact after a server prefix.
    """
    idx = requested.find("/")
    if idx == -1:
        return None
    return requested[:idx], requested[idx + 1:]


# --------------------------------------------------------------------------- generated names (#207)
# A `<Verb>-<Creature>` pair (Galloping-Goliath, Jumping-Dragon, Leaping-Unicorn) is the default
# server name: it is readable, and unlike the old `"server"` fallback it does not collide with the
# next registration. Dash-joined because `SLUG_RE` forbids spaces, so the generated name is
# slug-safe by construction and can go straight into `public_id` as the `<server>/` prefix.
NAME_SEPARATOR = "-"

VERBS: tuple[str, ...] = (
    "Bouncing", "Capering", "Cantering", "Creeping", "Cruising", "Dashing", "Drifting",
    "Flickering", "Fluttering", "Flying", "Frolicking", "Galloping", "Gliding", "Growling",
    "Hovering", "Howling", "Jumping", "Leaping", "Marching", "Nudging", "Prancing",
    "Prowling", "Racing", "Roaming", "Scampering", "Skipping", "Skittering", "Slithering",
    "Soaring", "Striding", "Swirling", "Tumbling", "Trotting", "Vaulting", "Wandering",
    "Zooming",
)

CREATURES: tuple[str, ...] = (
    "Axolotl", "Basilisk", "Bison", "Catamount", "Cormorant", "Dragon", "Dragonfly", "Echidna",
    "Elk", "Fennec", "Gecko", "Gazelle", "Goliath", "Hedgehog", "Ibex", "Jackalope", "Jaguar",
    "Kangaroo", "Lemur", "Lynx", "Magpie", "Manatee", "Narwhal", "Octopus", "Okapi", "Osprey",
    "Ostrich", "Pangolin", "Platypus", "Quokka", "Raccoon", "Roadrunner", "Sloth", "Tamandua",
    "Tapir", "Tarantula", "Toucan", "Unicorn", "Vulture", "Walrus", "Warthog", "Wombat", "Yak",
    "Zebu",
)

_VERB_SET = frozenset(v.lower() for v in VERBS)
_CREATURE_SET = frozenset(c.lower() for c in CREATURES)
# Not a security boundary (a name is not a secret), so the shared generator is fine here.
_RNG = random.Random()


def suggested_server_name(rng: random.Random | None = None) -> str:
    """A fresh ``<Verb>-<Creature>`` server name, e.g. ``Galloping-Goliath`` (#207).

    Never uniqueness-checked: uniqueness is global across owners and must be resolved against the
    database, which ``admin.name_checks.free_server_name`` does. ``rng`` is injectable so tests can
    pin a specific suggestion.
    """
    source = rng if rng is not None else _RNG
    return f"{source.choice(VERBS)}{NAME_SEPARATOR}{source.choice(CREATURES)}"


def countered(name: str, n: int) -> str:
    """``name`` with a collision counter appended: ``Galloping-Goliath`` → ``Galloping-Goliath-2``."""
    return f"{name}{NAME_SEPARATOR}{n}"


# --------------------------------------------------------------------------- generated labels (#346)
# The same `<Verb> <Creature>` pair, joined with a space, for the fields a person reads rather than
# a client addresses: the instance name (Settings → Branding, `server_name`) and a server's
# `display_name`. Neither is slug-checked and neither can collide — they are not namespace prefixes,
# so there is no `-2` walk and no database question to ask. `NAME_SEPARATOR` stays a dash: it is what
# makes a *server* name slug-safe, and `is_generated_name` below reads that dashed shape to decide
# whether a slug is still a suggestion the router may rename (#207). Turning it into a space would
# break both, so the label form is a second function over the same word lists rather than a change to
# the one constant.
LABEL_SEPARATOR = " "


def suggested_display_name(rng: random.Random | None = None) -> str:
    """A fresh ``<Verb> <Creature>`` label, e.g. ``Galloping Goliath`` (#346).

    No uniqueness check, because nothing is addressed by it: a display name is decoration beside the
    name that is the public-id prefix (#207), and the instance name only appears in the page header
    and on the landing page. ``rng`` is injectable for the same reason as ``suggested_server_name``.
    """
    source = rng if rng is not None else _RNG
    return f"{source.choice(VERBS)}{LABEL_SEPARATOR}{source.choice(CREATURES)}"


def is_generated_name(value: str) -> bool:
    """True when ``value`` has the generated shape, ``<Verb>-<Creature>`` or ``<Verb>-<Creature>-N``.

    Case-insensitive, so an operator who rewrites the suggestion's casing is still recognised as
    holding a suggestion rather than a name they chose deliberately. Anything else — including a
    hand-typed name that merely looks cute — counts as chosen, and a collision on it stays an error
    the operator has to resolve instead of a silent rename.
    """
    parts = value.split(NAME_SEPARATOR)
    if len(parts) == 3 and not parts[2].isdigit():
        return False
    if len(parts) not in (2, 3):
        return False
    return parts[0].lower() in _VERB_SET and parts[1].lower() in _CREATURE_SET
