"""What an account's state means to the surfaces (#292).

The maintainer's rule, from #168's review: "It shouldn't be easy for an admin to lock out a user from
managing their own servers. If the user is disabled, their server is also disabled so it can't
endlessly be used without recourse from the user." Those two halves pull in opposite directions, and
this module is where the router decides how — enforcement moved out of authentication and into the
gates that *produce* work:

- **Authentication answers identity, not state.** A deactivated account still signs in and still sees
  the Servers, Keys, Virtual, Params, Costs and Profile pages for its own objects. Locking the door
  instead leaves an account that cannot see why its fleet stopped, cannot revoke the tunnel token
  still held by somebody's agent, and cannot delete its own data (#294 needs this to be reachable at
  all).
- **Writes answer state.** Anything that creates a new thing — a server, a client key, a virtual
  profile, an admin API token, a fresh tunnel credential — or puts a machine back into rotation
  refuses, with one sentence naming the account's state and what it may still do. A disabled account
  cannot re-enable itself either: only an administrator clears the flag.
- **Routing answers state, as a gate rather than a write.** See ``proxy.eligibility``: a server is
  routable while its owner is live *and* it is enabled. Nothing is flipped on the server rows, so
  reactivating the account restores exactly what its owner had enabled and leaves the servers they
  switched off alone.
- **Administrative authority answers state on every door, not only ``require_admin``.** See
  ``admin_authority_holds`` (#944): the owner-or-admin helpers and the fleet-scope guards ask it rather
  than reading ``user.is_admin``, so suspending an account takes away its reach over other accounts
  while leaving its own objects editable.

One predicate, ``account_may_route``, backs all of it: the row-level check (discovery, the enable
guard) and the bulk check (``eligibility.inactive_owner_ids``, one query per request) are the same
rule, and a third definition is how an account ends up routable in one path and not in another. The
dependency that applies the write posture lives in ``auth/deps.py`` beside the others, so this module
stays free of framework imports.
"""
from __future__ import annotations

from ..models import User

# What a refused write says. It has to answer three things at once, because the account holding it
# is locked out and confused rather than mistaken: what state the account is in, what that state
# stops, and who can change it. Naming the pages it can still use is the difference between "you are
# locked out" and "you can still look after your own machines".
DISABLED_ACCOUNT_REFUSAL = (
    "Your account is deactivated. You can still edit, hide, disable, revoke and delete what "
    "you own, but you cannot create servers, client keys, virtual profiles or admin API tokens, "
    "add a notification channel or a routing exclusion, issue a new tunnel credential, or put a "
    "server back into rotation — and you cannot reactivate "
    "the account: an administrator has to do that."
)

# The other half of the same suspension: administrative authority is the router's, not the
# account's, so a deactivated account does not keep it. Spelled separately from the sentence above
# because the reader needs a different fact — not "what may I still do to my own machines" but
# "this door is closed to you, and who can open it".
DISABLED_ADMIN_REFUSAL = (
    "Your account is deactivated, so administrative authority is suspended with it: an "
    "active administrator has to reactivate the account before you can act on other accounts, "
    "servers or settings."
)


def admin_authority_holds(user: User) -> bool:
    """Whether this account's administrative authority is in force (#944).

    #292 ruled this — "administrative authority is the router's, not the account's" — and
    ``require_admin`` enforced it. What it did not reach is the much larger surface that authenticates
    with ``require_user`` and then decides with the raw flag:

    ```python
    if server is None or (server.owner_id != user.id and not user.is_admin):   # admin/servers.py
    ```

    A suspended administrator keeps signing in with a still-valid cookie or bearer token, so every one
    of those predicates answered yes and an offboarded account kept another account's servers, keys,
    profiles, model rows and fleet-wide analytics while the operator believed the suspension had
    removed them. This is therefore the *only* place that question is asked, and the owner-or-admin
    helpers and the scope guards call it instead of reading the flag.

    The state half is ``account_may_route``: the same two facts, ``is_active`` and ``deleted_at``, that
    say an account is live. A tombstoned account is refused here too, because deletion clears
    ``is_admin`` anyway and a row anonymized by hand should not keep fleet scope. Reading the flag
    alone is what made authority a permanent fact rather than one the operator can withdraw.
    """
    return user.is_admin and account_may_route(user)


def account_may_route(user: User | None) -> bool:
    """Whether this account may have live servers and produce work (#292).

    A missing row answers False: every caller of this is deciding whether to *allow* something, and a
    row that cannot be read must not become an accidental yes. A tombstoned account is included
    because deletion also clears ``is_active`` — spelling both out is what keeps a row that was
    anonymized without the flag, or a future state that sets only one of them, from slipping through.
    """
    return user is not None and user.is_active and user.deleted_at is None


def write_refusal(user: User) -> str | None:
    """Why this account may not create or enable anything, or None when it may.

    Split from the predicate so each surface can word the same refusal its own way: a REST caller
    reads ``detail`` as a machine-facing sentence, a browser gets the same sentence as a page
    banner. Both say the thing that matters — a deactivation is a suspension, not an evaporation.
    """
    return None if account_may_route(user) else DISABLED_ACCOUNT_REFUSAL
