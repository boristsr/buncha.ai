"""#228: what the admin pages weigh, and why that number is a prompt rather than a rule.

Measured while answering #221, the four heaviest admin pages spent 20-38% of their bytes on line breaks
followed by indentation (`/servers` measured 185 KB with 70 KB of it), and part of that is the Jinja
engine writing the template source's own block-tag lines into the HTML. `trim_blocks` + `lstrip_blocks`
stop the engine doing its part: on the fixture fleet below, `/servers` went from 142 KB to 124 KB,
`/model-costs` from 52 KB to 48 KB, and every line that was nothing but indentation disappeared. What
remains is this repo's own markup indentation — a source formatting choice, not something the engine
adds — so this file guards the part the engine is responsible for, and keeps page weight from drifting
back unnoticed so that a heavier page is a failed test rather than a felt pause.

**Read these numbers as a tripwire, not a limit.** Growing past a budget is a legitimate outcome whenever
the growth is content somebody asked for — a new section on a server card, a longer explanation, another
column in a table. The correct response to a failure here is to read the diff, confirm the growth is the
change that was intended, and **raise the constant in this file**. Do *not* shrink markup, shorten or
drop tooltips, or cut content to make a number pass: the tooltips carry the #140 / #165 / #216
explanations, which are worth more than the bytes they cost, and an assertion about bytes is a very poor
reason to remove an explanation. The guard exists to make page weight *visible*, not to cap it.

Two things are pinned, on the same render so the fixture is fixed:

- each page stays under its review budget;
- a page contains no line that is nothing but indentation — that is the residue `trim_blocks` +
  `lstrip_blocks` removes, and it is measured rather than assumed because a template can put those bytes
  back with perfectly reasonable-looking source. The other indentation in these pages is the templates'
  own markup formatting, which is a source decision rather than an engine one, so this guard tracks the
  part the engine writes.

The fleet below is a fixed fixture (six live servers with models, prices, capabilities and a bit of
history, plus deleted-server tombstones), seeded into the module's fresh schema, so the measured sizes
depend on the templates and not on whatever another test module left behind.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from base64 import b64encode
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.admin.web import templates
from buncha_ai.auth.tokens import generate_admin_token, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ConnectMode,
    ModelAccessMode,
    ModelStatus,
    NodeType,
    Peer,
    PeerState,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    utcnow,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59998"
KB = 1024

# --------------------------------------------------------------------------- review budgets
# Set from the measured payload of the fixture fleet below, with a few percent of headroom for the
# next small feature — and, deliberately, well under what the same pages measured *before* #228 trimmed
# template whitespace, so a regression that puts those bytes back trips here too. Raise a number when
# intended content pushes a page past it; see the module docstring for why that is the right fix.
# Measured on the fixture, after #228's trim and after #219 wrote an explanation into every column
# header: /servers 133 KB, /model-params 135 KB, /model-costs 52 KB, /settings 131 KB. Three of them
# grew past their old budget, and the growth is the prose the ticket asked for — the columns an
# operator on a tablet could not read — rather than markup churn. /model-params is unchanged: it
# already had its own tooltip copy (#170), which #219 folded into the shared one.
# It moved to 141 KB for #208 (the keyless body cap: one row, its tooltip, and the sentence in the
# general cap's tooltip pointing at it), and it is 143.5 KB (146,950 bytes) after #270 added three
# realtime bounds rows to the Queueing card — those tooltips are the ticket's own explanation of what a
# held-open socket costs the fleet, so the budget moves to 144 KB rather than the prose being shortened.
# #290 made it 145.5 KB (148,956 bytes): one more row in the Security card, whose tooltip is the whole
# explanation of why the sign-up cap charges before validating and refunds on success — the two facts an
# operator needs to judge whether to tighten it during a spam run.
# #279 made it 148.0 KB (151,518 bytes): the Security posture card. Three rows moved out of the
# deployment and security cards into it, so the growth is its own two paragraphs — the sentence that a
# config document cannot loosen these keys, and the sentence saying which key is currently running
# without its protection. Neither is expendable: a reader who cannot see the rule on the page where the
# knob lives will assume the knob is the whole story.
# /servers is 146.9 KB (150,468 bytes) after #219 commit 3: every server row gained one expand row — a
# `<details>` control, a hint line, and the five tablet-hidden figures as a definition list. That is one
# control per server the operator has to be able to find, and the fixture fleet renders six live
# servers, so the growth is the affordance itself. The budget moves to 148 KB; nothing was shortened to
# fit it, and the definitions are tooltips rather than paragraphs partly for this reason — prose inside
# a scrolling table costs more bytes and widens the table.
# /servers is 149.1 KB (152,655 bytes) after #197: every card gained the route matrix's read-only view —
# on this fixture no engine has been route-probed, so each row carries one `routes not probed` tag with
# the tooltip explaining what that state means, plus the settings sentence that says it in full. On a
# fleet whose engines *have* been probed the cost is per badge rather than per card (roughly a hundred
# bytes each, tooltip included), which is why the badges cover only the routes a probe decided and leave
# the undecided ones to a single tag naming them: nine badges per card would be a table in the tag line.
# The budget moves to 150 KB; the tooltips are the ticket's definition of the three verdicts, so they
# stay.
# /settings is 151.5 KB (155,161 bytes) after #322: one more runtime card — `cancel_inflight_on
# disconnect`, its label, its control and the tooltip that says what closing an abandoned attempt
# does and does not promise. That is the whole growth, and it is the knob itself rather than markup
# around it, so the budget moves to 155 KB and nothing was shortened to fit.
REVIEW_BUDGETS: dict[str, int] = {
    "/servers": 256 * KB,  # #346: the roll-name dice moved onto every card, not only a generated
    # name's, so each card now renders its public-id warning plus a new Name hint saying a slug may be
    # typed or a name rolled, and the collapsed register section gained a line saying the Name box
    # arrives pre-filled and Regenerate name rolls another. Both are the copy this ticket asked for; nothing else
    # grew, and the dice's own markup is unchanged. #346's second half adds a **label** dice beside
    # every card's Display name box and the register form's — its own regenerate button, a hint saying a label may be
    # rolled or typed, and a spaced placeholder in place of the slug suggestion: 164,478 bytes on the
    # fixture fleet before that, 168,674 after. The +4,196 bytes is the button and its copy on each
    # card; nothing was shortened to fit.
    #
    # #413 adds the **Measured** column to every owned card's model table: one `<th>`, and per model
    # row a figure cell (or the `run incomplete` badge, or three em dashes) plus the *Benchmark* form
    # that produced it — 167,732 bytes on the same fixture fleet without the column, 186,527 with it.
    # The +18,795 is the two tooltips that keep a measured cost from being read as an observed one
    # (`Tok/s avg` is what traffic paid; this is what the machine said with nothing waiting), once per
    # model row, which is the only way that distinction survives being pasted into a chat. Nothing was
    # shortened to fit; the column is stacked inside its cell rather than widening the table, which is
    # what `style.css`'s `.measured-cell` is for.
    #
    # #439 adds the residency control: a **Hold conversations here** checkbox on every owned card (with
    # the tooltip that says a hold spends this machine's other callers' waiting time, and the sentence
    # saying it does nothing until the fleet-wide switch is on too), the same state as a read-only line
    # on a foreign owner's card, a `residency` chip on each card and on the detail partial, and a tail
    # marker on the collapsed connection summary — 186,527 bytes before it, 193,945 after (+7,418). The
    # growth is one switch per card plus the copy that makes its two-halves condition impossible to
    # misread, and nothing was shortened to fit: an operator deciding whether to hold a machine's model
    # pair has to be able to see, from the card, that setting it is intent rather than behaviour.
    #
    # #671 puts the owner-only settings back on a foreign card, **disabled** rather than absent: the
    # engine URL with its stored value, and the single-model / residency / nested-router boxes
    # reflecting their stored state, each keeping the prose line that says the setting is the owner's
    # — 193,945 bytes before it, 195,138 after (+1,193). The growth is small because the fields were
    # already rendered on every *owned* card and this only adds them to the foreign ones, and nothing
    # was shortened to fit: #243 had stripped them out, which left an administrator reading the fleet
    # unable to see how the machines they administer are wired. 3,518 bytes of headroom left.
    #
    # #687 adds the two **sharing badges** to the card head — `shared` for a list the owner chose,
    # `shared with all` for the scope open to every account — each with an inline SVG icon and a tooltip
    # saying who can now reach the machine: 195,148 bytes before it, 197,202 after (+2,054 on a fixture
    # whose six servers are 2 `all`, 1 `specific` and 3 `owner`, so only three cards carry a badge).
    # Nothing was shortened to fit. The icon is inline SVG rather than a font glyph because the
    # app ships no third-party assets and loads no CDN, and a badge that depends on a network is a
    # badge that is missing exactly when the router's own machines are unreachable. 1,454 bytes of
    # headroom left, which is tight enough that the next card-head badge should be measured first.
    #
    # #796 replaces the 🎲 emoji that used to be typed inside the five regenerate buttons — it was in
    # each button's accessible name, so a screen reader said "dice regenerate name". The replacement is
    # an SVG die, `aria-hidden`, drawn once as a `<symbol>` at the top of this page and referenced by
    # `<use>` from each control: 198,067 bytes before it and 199,94x after (+~1,880 — 436 bytes for the
    # sprite, and ~72 for each reference on this fixture's twenty buttons). Inlining the drawing per
    # button instead, which is what `keys.html` does for its one copy icon, measured 203,631 bytes:
    # this page puts two of these buttons on **every server card**, so the sprite is what keeps an
    # accessibility fix from costing 5 KB of repeated markup. Nothing was shortened to fit.
    # 200 KB was 204,800 and left ~4.8 KB: the register form's suggested name is drawn afresh per run,
    # so this page drifts a handful of bytes and the headroom is quoted loosely.
    #
    # #752 adds the per-server table's **Failed chain reads** column — one `<th>` with its definition,
    # one cell per row, and the figure again inside each row's tablet expansion, which quotes the same
    # help macro the header does (#219's write-it-once rule, so the definition is paid for once per
    # row): 199,746 bytes before it, 205,655 after (+5,909 on this fixture's six cards). The legend
    # grows by the sentence saying the new column is a third thing and never part of the pair beside
    # it, which is the distinction the ruling exists to make visible. Nothing was shortened to fit: a
    # column whose whole job is to be noticed cannot be priced by hiding what it means.
    # 208 KB = 212,992 leaves ~7 KB.
    #
    # #434 adds the **stream-and-reassemble lever**: a three-way select on every owned card (Engine
    # family's default / On / Off — the third position is an answer and a checkbox cannot submit it), the
    # tooltip saying the caller cannot tell which happened and what does change, the sentence under it
    # naming *whose* verdict is in force (`your setting`, or the family's default stated as probed or
    # unprobed), the same setting as a disabled control plus `its owner's setting` on a foreign card
    # (#671's shape), and a `streams upstream` chip on the card head whenever the lever is in effect:
    # 206,244 bytes on this fixture before it, 214,282 after (+8,038). Nothing was shortened to fit. The
    # verdict sentence is the expensive part and the part that cannot go: a default that comes from an
    # engine family's probe result is invisible behaviour unless the card says where it came from, which
    # is #255's rule carried onto a flag with three positions.
    # 216 KB = 221,184 leaves ~7 KB.
    #
    # #693 adds the **sharing-hours builder** to the sharing section of every owned card: the checkbox
    # with the tooltip saying a window binds other accounts and not its owner, one hint line, and per
    # window a row of seven weekday checkboxes plus the two `HH:MM` inputs it runs between — and one spare
    # blank row, because that row is how a browser with no JavaScript adds a window at all. Measured on
    # this fixture: 214,053 bytes before it, 231,014 after (+16,961 on six cards, ~2,830 each), and the
    # cost is the fourteen checkboxes rather than the prose: #814 already holds every hint on this page to
    # one line, so the copy is two sentences and a tooltip. Nothing was shortened to fit. A `<select
    # multiple>` would be cheaper, and was not used because a schedule you cannot see the shape of is a
    # schedule you cannot trust, and the plain checkboxes are what make the form work with no script.
    # 232 KB = 237,568 leaves ~6.4 KB.
    #
    # Raised to 256 KB for #1203: the fixture fleet now carries a verified peer, so this page renders a
    # federated catalog row for the first time (#1177 §4.1 makes it a `Server` row). Measured 230,808
    # bytes without one against 254,956 with it: +24,148 is one card — its model table, its sharing
    # controls and the tooltips #219 requires on every column, the same weight an ordinary machine's card
    # costs. Nothing was shortened to fit. That card's Name, Engine URL and Delete controls are refused by
    # #1189's three guards when an operator actually uses them; the Peers page says the same thing on the
    # card instead, which is #1203's rule that a control never offers a write its route refuses. 256 KB =
    # 262,144 leaves ~7.2 KB.
    #
    # #1205 made that card **smaller**: 254,953 bytes before it, 254,126 after (-827). A federated row
    # loses the Name box with its dice, the public-id warning, the no-JavaScript roll-name fallback, the
    # Engine URL input and the Delete form, and gains one chip plus the three sentences naming who owns
    # each of those values instead. The budget stays at 256 KB, and the number is quoted because a page
    # getting lighter on a feature that adds copy is worth recording — the two read-only inputs print the
    # same values #671 requires an administrator to see, so nothing became invisible to save bytes.
    "/model-params": 139 * KB,
    "/model-costs": 56 * KB,
    "/settings": 311 * KB,  # #1203 raised this 303 → 311 KB: `base.html`'s nav gained a **Peers** link,
    # which is chrome on every signed-in page. Measured 310,252 bytes on this fixture without it against
    # 310,287 with it (+35). This is the page the ceiling caught — 303 KB = 310,272 left ~20 bytes, so a
    # nav line of any length crossed it. Nothing was shortened to fit; 311 KB = 318,464 leaves ~8 KB.
    #
    # #1132 raised this 302 → 303 KB: `trusted_proxy_cidrs`'s help
    # stopped telling a same-machine Caddy's operator to trust 127.0.0.1/32 — measured
    # 2026-12-24, a published-port router never sees loopback as the peer, because Docker's
    # userland proxy rewrites host-local connections to the bridge gateway — and now says the
    # address to name is where the proxy's connections arrive from, with the discovery command.
    # Measured 309,565 bytes on this fixture against 309,248 for #1124 (+317), the one help
    # string rendered twice (#543). Nothing was shortened to fit; 303 KB = 310,272 leaves
    # ~700 bytes.
    #
    # #1124 raised this 298 → 302 KB: the Advanced tier moved from one
    # page-level card to a collapsed section inside every card that holds a tuning constant — ten
    # routing groups plus the Notifications card, so the page now carries eleven `<details>` blocks
    # with their summaries and count labels instead of one — measured 308,825
    # bytes on this fixture against 305,152 before it (+3,673), the markup of the section
    # wrappers. The residency card's three controls also moved from inside the tier to the top of
    # their card, which is the same bytes in a different place. Nothing was shortened to fit; 302 KB
    # = 309,248 leaves ~420 bytes.
    #
    # #1039 raised this 296 → 298 KB on top of #1023 and #1034. Measured
    # 304,300 bytes on this fixture against 302,080 for #1023/#1034 (+2,220): two new runtime fields on
    # the tunnel card, `tunnel_memory_limit` and `tunnel_cpus`, each with its label, control and help
    # string (rendered twice, #543). Nothing was shortened to fit; 298 KB = 305,152 leaves ~850 bytes.
    #
    # #1023 and #1034 raised this 294 → 296 KB: the retention card field `pending_signup_expiry_days`
    # and the public-address posture line on the Security posture card, each with its label, control
    # and help string (rendered twice, #543). Measured 302,080 bytes on this fixture; 296 KB = 303,104
    # leaves ~1 KB. Both growths are the controls themselves, so the budget moves and nothing was
    # shortened to fit.
    #
    # #955 raised this 293 → 294 KB. Measured 300,253 bytes on this fixture
    # against the 298,825 #954 recorded (+1,428): two help strings grew, both saying the same rule from
    # its two ends — Gotify's URL cannot aim at the always-blocked set, and moving it to another host
    # has to carry the app token in the same save. Each is rendered twice (#543). Nothing was shortened
    # to fit: the sentence an operator needs before typing into either box is the one about the
    # credential they cannot see. 294 KB = 301,056 leaves ~800 bytes.
    #
    # #954 raised this 290 → 293 KB. Measured 298,825 bytes on this fixture
    # against the 295,633 #923 recorded (+3,192): one new runtime field on the guards card, and its
    # help is long for the reason #381's entry above states — an operator deciding whether to tighten
    # it during an incident has to read from the tooltip that the charge lands before the password
    # comparison, that a match pays the token back, and that a refused attempt never checks the
    # password at all. Rendered twice per #543. Nothing was shortened to fit. 293 KB = 300,032 leaves
    # ~1.2 KB, the same headroom #923 left, so this stays the tightest budget on the page.
    #
    # #923 raised this 288 → 290 KB. Measured 295,633 bytes on this fixture
    # against the 292,789 #381 recorded (+2,844), and no one ticket owns the growth: it is what shipped
    # between those two lines, #908's build-identity block among them (the commit, the image tag, the
    # build time, the dirty flag and the schema revision, each with the tooltip that says what a dash
    # there means). Re-measuring it was #923's own half of that ticket — the guard was red, the copy was
    # intended, and nothing on the page was cut to fit. 290 KB = 296,960 leaves ~1.3 KB, so this stays
    # the tightest budget on the page.
    #
    # #381 raised this 283 → 288 KB. One new runtime knob on the warm-handoff
    # card, and its help string is long because the switch moves a request onto the queue of a machine the
    # rotation cooldown used to pass over — an operator has to be able to read what that means here.
    # Measured 292,789 bytes on this fixture against the 289,216 #864 recorded (+3,573: one longer help
    # string, rendered twice per #543). 288 KB = 294,912 leaves ~2.1 KB, so this stays the tightest
    # budget on the page. Nothing was shortened to fit.
    #
    # #864 raised this 282 → 283 KB. One help string grew: `pin_flip_cooldown_s`
    # stopped routing an operator's choice to `suppressed_rate`, which is `None` forever on a fleet where
    # each model lives on one server, and now names the `no_alt` split the same report prints and what a
    # `None` means (the window never asked, not never used). Measured 289,216 bytes on this fixture
    # against the 287,852 #535 recorded (+1,364: one longer help string, rendered twice per #543).
    # 283 KB = 289,792 leaves ~576 bytes, so this stays the tightest budget on the page. Nothing was
    # shortened to fit.
    #
    # #535 raised this 281 → 282 KB. One sentence of operator copy
    # moved into two existing help strings — the queue wait window now says the wait is one fleet clock that
    # any machine the request may run on ends, and the per-key depth compares its refusal with the fleet depth
    # instead of with a full server, which no longer caps its own queue (#393's SPEC-R1). Measured 287,852
    # bytes on this fixture against the 287,744 this line carried (+108: two longer help strings, each
    # rendered twice, #543). 282 KB = 288,768 leaves ~900 bytes, so this stays the tightest budget here.
    # Nothing was shortened to fit.
    #
    # #896 raised this 280 → 281 KB. Two sentences of operator copy were added
    # after this line was set, and both are the copy the ruling asked for rather than weight that crept:
    # #896's slot rule ("a hold reserves **one execution slot** — the one the resident's prefix is parked
    # on — rather than the machine"), which is the sentence that tells an operator with several slots what
    # turning residency on actually costs, and #877's statement on `Total request timeout` that a realtime
    # turn takes the same ceiling once each. Measured on this fixture across the two: 286,998 bytes at
    # `04319555` (#896), 287,336 at `8a612d23` (#877's +338), and 287,322 here — this commit also takes
    # `(#896)` out of that help text, because #488/#496 rule ticket numbers out of copy a reader reads.
    # 281 KB = 287,744 leaves ~420 bytes, so this stays the tightest budget here. Nothing was shortened to
    # fit.
    # #466 raised this 279 → 280 KB: `conv_residency_enforce_ratio`'s help grew by
    # one sentence, and it is the sentence the operator turning that knob on needs — that the price test now
    # reads **every** class of hold, including one whose resident is still generating, and that a refusal in
    # that class sends the arrival to the queue behind the turn rather than cutting the turn off. Measured on
    # this fixture: 286,302 bytes against the 285,696 this line carried (+606, the longer help rendering
    # twice, #543). 280 KB = 286,720 leaves ~400 bytes, so this stays the tightest budget here. Nothing was
    # shortened to fit.
    # #633 raised this 278 → 279 KB: the chain reconstructability shadow's help
    # grew because the switch now writes two populations, and an operator who cannot tell them apart from
    # the tooltip reads the ledger wrong — a row with no parent verdict names an *inferred* holder rather
    # than a declared one, and its queue wait belongs to the caller rather than to the machine holding the
    # prefix. Measured on this fixture: 284,982 bytes against the 284,672 this line carried (+310, the
    # longer help rendering twice, #543). 279 KB = 285,696 leaves ~700 bytes, so this stays the tightest
    # budget here. Nothing was shortened to fit.
    # #616 raised this 275 → 278 KB: the queueing card gained `request_timeout_s`,
    # the ceiling over a request's whole life, whose help has to say what the knob bounds that
    # `queue_wait_timeout_s` does not — the sum of the queue wait and every engine attempt — and that it
    # is a backstop rather than a patience, because a client that sets a short one here is choosing to have
    # its own long waits refused. Measured on this fixture: 283,636 bytes against the 281,600 this line
    # carried (+3,478, the field's label and help rendering twice, #543). 278 KB = 284,672 leaves ~1 KB,
    # so this stays the tightest budget here. Nothing was shortened to fit.
    # #714 raised this 271 → 275 KB: the residency card gained one runtime field.
    # `conv_residency_owner_grace_s` renders its label and its help twice (#543's `title` and `data-tip`),
    # and the help cannot be shorter than it is: the knob is one of two numbers with the same job, so the
    # page has to say which side of the account boundary lengthens and which does not — otherwise an
    # operator reads a general grace increase and wonders why their own two conversations still evict each
    # other — and has to say what the waiting stranger pays. Measured on this fixture: 280,158 bytes
    # against the 277,504 this line carried (+2,654). 275 KB = 281,600 leaves ~1.4 KB, so this stays the
    # tightest budget here. Nothing was shortened to fit.
    # #718 raised this line 257 → 260 KB, for help prose its two commits added.
    # #668 raised it 270 → 271 KB, for a rename's copy. `conv_residency_slice_floor_replies` is
    # `conv_residency_min_replies`, because #664 retired the slice's other half and left a label asking
    # what the floor was the floor of: the label is one word longer, and the help now names the old
    # spelling so a reader who saved the knob under that name recognises the control in front of them.
    # Measured on this fixture: 276,581 bytes, against the 276,480 this line carried (+101).
    # 271 KB = 277,504 leaves ~920 bytes, so this stays the tightest budget here. Nothing was shortened
    # to fit — that one parenthetical is the only place the page says the old name and this control are
    # the same knob, which is the whole operator-facing half of the rename.
    # #793 raised it 268 → 270 KB: the guards card gained the identify door's per-account bound, whose
    # label and help render twice like every runtime field's (#543's `title` and `data-tip`). Measured on
    # this fixture: 275,575 bytes. 270 KB = 276,480 leaves ~900 bytes, so this stays the tightest budget
    # here. Nothing was shortened to fit.
    # #452 raised it 264 → 268 KB: the sign-up guard gained its second line — `signup_global_limit_per_min`
    # and `signup_backoff_max_s` — and each renders a label plus a help sentence twice (#543's `title` and
    # `data-tip`). Measured on this fixture: 273,423 bytes, against 269,963 as #443 recorded it (+3,460).
    # The help has to say what the budget is *for* — that it is keyed on no address, so changing address
    # does not widen it, and that the wait doubles — because that is the whole reason it sits beside the
    # per-address figure instead of replacing it. 268 KB = 274,432 leaves ~1 KB, so this stays the
    # tightest budget here. Nothing was shortened to fit.
    # #443 raised it 263 → 264 KB: the third posture key stopped being a switch. `trusted_proxy_cidrs`
    # renders a textarea instead of a checkbox, and its help has to say the two rules the ruling ruled —
    # the peer must be listed, and the chain is then read from the right — plus what an empty list means
    # and what one entry costs, because the ruling's second condition was that the setting be
    # explainable in one glance. Measured on this fixture: 269,963 bytes with the list, against
    # 269,312 under the switch it replaced (+651). Three other cards also now name
    # `trusted_proxy_cidrs` where they used to name the switch. Nothing was shortened to fit; 264 KB =
    # 270,336 leaves ~370 bytes, so this stays the tightest budget here.
    # #642's fixup raised it 260 → 261 KB: that commit wrote its per-key queue-depth sentence into this
    # page's generated table by hand instead of the catalogue, so the document said the refusal carries no
    # `Retry-After` and names which depth spoke while the Settings page said neither. Restoring the
    # sentence to `settings_catalog.py` costs 778 bytes (265,543 → 266,321).
    # #643 raised it 261 → 262 KB: the pin-flip window's help now says the window holds the pin too, and
    # names the cost the maintainer's ruling accepted — inside the window the pin can name a machine the
    # client is not being served on, until `pin_ttl_s` ages it out. 262 KB = 268,288 leaves ~1 KB.
    # #451 raised it 262 → 263 KB: the Account signup card now carries the warning the ruling asked for —
    # public signup open while private engine addresses are dialable is the combination that gives an
    # account you did not create a read on your private network, and the ruling's control is the operator
    # knowing that at the moment they open signup. Measured in this fixture world by moving the switch:
    # 267,553 bytes with signup closed (the warning absent) and 268,170 with it open (+617). That is 118
    # bytes under the old ceiling, so the line moves rather than the sentence being shortened; 263 KB =
    # 269,312 leaves ~1.1 KB and this stays the tightest budget here.
    # Commit 2 (69772bc) rewrote the five cooldown help strings to say that a refusal is attributed
    # from `admission_note` and what the cooldown report reads per machine: +253 words of prose, each
    # rendered twice per row (`title` and `data-tip`, #543), taking the page 261,865 → 265,189 bytes.
    # That commit left this guard and `locale_gaps`' word ceiling red and did not say so — the failure
    # is stated here rather than buried in the next commit's diff. Commit 3 moves the two windows with
    # no ledger row (`warm_busy_cooldown_s`, `notify_spike_cooldown_s`) from "nothing in the ledger" to
    # counters in the process: +26 more words, 265,543 bytes measured. Nothing was shortened to fit: an
    # operator tuning a window has to read on the card where its evidence comes from, and whether a
    # restart erases it. 260 KB = 266,240 leaves 697 bytes.
    # #716 raised this line 255 → 257 KB: one more field row in the Data
    # retention card — `db_vacuum_interval_s`, its label, its checkbox-and-number control, and the
    # catalog sentence saying the rewrite runs only while nothing is in flight and only when the freed
    # space is worth copying the file for. 260,607 bytes before it, 261,865 after (+1,258 on the same
    # fixture). Nothing was shortened to fit: an operator deciding whether the database file is allowed
    # to rewrite itself has to read that condition on the card, not in a guide.
    # 257 KB = 263,168 leaves 1,303 bytes.
    # #796 raised this line 254 → 255 KB: the same sprite (436 bytes) plus the
    # one regenerate button this page's Branding card references. 259,625 bytes before it, 260,149
    # after (+524, and this page does not drift).
    # #649 raised this line 250 → 254 KB, for a control and its copy.
    # #632 added `conv_residency_borrower_cap_s` — the borrower cap #570 ruled — which is one more switch
    # on the residency card: its label, its checkbox, the catalog entry saying the bound is the caller's
    # **cumulative** held-out time rather than one slice, and the meaning line telling a reader that the
    # cap reaches only the population where the conversation's holder is a *different known account*.
    # 255,403 bytes before the knob landed (#610's own measured figure, 597 bytes of headroom against the
    # 250 KB this line then carried), 255,817 with #432's `head_wait_timeout` copy beside it, and 259,452
    # with #632's (+3,635 for the knob and its copy). So **#632 left this page failing its own guard**, by
    # 3,452 bytes, and #649 is the ticket that says so out loud. The knob and its copy are what #632 asked
    # for — the cap's whole point is that an operator can see, from the card, that it is a bound on a
    # person and not on the machine — and nothing was shortened or dropped to fit, which is what this
    # guard's failure message tells an author not to do. 254 KB = 260,096 is the nearest ceiling above what
    # this tree measures, with 644 bytes of headroom: the tightest this line has ever been, tighter than
    # #446's 793. That is stated rather than smoothed over, because the residency card has now had four
    # consecutive tickets add prose to it and the ceiling is the only instrument that shows that trend. The
    # page is deterministic on this fixture fleet (259,452 bytes across nine runs), so the headroom is real
    # and not a flake margin.
    #
    # #610 raised this line 245 → 250 KB, for copy again rather than for a control.
    # Residency was specified, instrumented and priced in **caller seconds**, while the thing it is for is
    # the work a machine does — the maintainer's ruling of 2026-12-08, recorded on #610. Four meaning lines
    # and the residency card's blurb now carry that distinction: `conv_residency_enabled` says the trade is
    # output tokens per box-minute and tokens processed per token produced, with waiting as the bound, and
    # names the machine shape each verdict belongs to; `conv_residency_enforce_ratio` says both of its sides
    # are milliseconds and is therefore a patience bound rather than the decision; `conv_residency_credit_turns`
    # says the same of the weighing it scales; `conv_prefill_ms_per_kchar` says it prices time, not work, and
    # quotes what the reference fleet's engines actually measure (8 ms and 40 ms per 1,000 characters, and
    # ~10 ms under a controlled run) against the 250 ms that ships; and the card's blurb ends by telling a
    # reader that the verdicts on this page are priced in waiting until the re-pricing lands. 250,423 bytes
    # before those lines, 255,403 after (+4,980), against a 245 KB ceiling of 250,880 the copy crossed by
    # 4,523 — so this page was failing its own guard the moment the wording landed. 250 KB = 256,000 is the
    # nearest ceiling above what this tree measures, with 4,597 bytes of headroom, and nothing was shortened
    # to fit: an operator holding a machine's model pair against its other callers' waiting time has to be
    # able to read, from the knob, which of the two currencies they are being asked about.
    #
    # #407 raised this line 244 → 245 KB, for copy again rather than for a control.
    # `model_swap_cooldown_max_swaps` gained the sentence that says what its off value does — 332 characters
    # in `settings_catalog.SETTING_MEANINGS`, which renders once per knob as the field's tooltip and lands as
    # 631 bytes on the page: 250,487 against the 244 KB ceiling of 249,856 this line carried, so #407 left
    # the page failing its own guard. The off value and the sentence explaining it are what that ticket asked
    # for; only the ceiling had not been read. 245 KB = 250,880 is the nearest ceiling above what this tree
    # measures, with 393 bytes of headroom — still the tightest line here, which remains its own signal that
    # the residency and warm-guard cards carry a lot of prose per knob. Nothing was shortened to fit.
    #
    # #446 raised this line 243 → 244 KB, for copy rather than for a control.
    # Nothing new is switchable here: #446 rules contention to *end* a residency claim, and the four
    # meaning lines that explain the ruling are what the page now carries — `conv_residency_window_s`
    # saying the window is what an **uncontested** owner keeps, `conv_residency_min_replies`
    # saying the floor is the bound a queued pair ends a run at, `conv_residency_grace_s` saying one
    # think-gap is all a queue now has to outlast, and `conv_residency_hold_cap_s` saying the ceiling is
    # a starvation floor and never a service length, with the two ledger columns that tell a cap-length
    # wait with a queue behind it from one with nobody behind it. 245,331 bytes before those four lines,
    # 249,063 after (+3,732), against a 244 KB ceiling of 249,856 — 793 bytes of headroom, the tightest
    # this line has been, which is its own signal that the residency card is carrying a lot of prose per
    # knob. Nothing was shortened to fit; each of those four sentences is why the rule is readable from
    # the page instead of only from `docs/routing.md` §11.
    #
    # #513 raised this line, two commits after the growth that needed it.
    # `queue_displacement_enabled` — the rank ladder that lets an urgent arrival take a full queue's
    # weakest place — is one more control on the queueing card: its label, its switch, and the tooltip
    # naming what it displaces and what it refuses to do (drop a waiter, or spend a place the arrival's
    # own per-key bound already holds). The page measures 245,331 bytes on this fixture fleet — 2,643
    # over the 237 KB this line carried, so #513 left the page failing its own guard. The setting and its
    # copy were always the intended growth; only the ceiling had not been read. 243 KB = 248,832 is the
    # nearest ceiling above what this tree measures, with 3,501 bytes of headroom, and nothing was
    # shortened to fit.
    #
    # #475: the queueing card gained its second admission shadow,
    # `warm_wait_shadow_enabled` — label, checkbox, and the tooltip that says which two figures the
    # router now writes on a row where it chose a machine that could start now over one that already
    # holds the model, and why neither is a price. 234,496 bytes before it, 236,302 after (+1,806), so
    # the ceiling moves to the nearest KB above what this tree measures, with 1,139 bytes of headroom.
    # The growth is the knob and its copy, which is what the ticket asked for; nothing was shortened to
    # fit. #355: the pin-displacement card gained the chain-reconstructability shadow
    # — its label, its checkbox, and the tooltip that names the four body shapes, the NULL-versus-0
    # reading, and the privacy boundary that is why the columns describe a body rather than hold one.
    # 230,439 bytes before it, 233,865 after (+3,426), so the ceiling stands at 229 KB — the nearest
    # one above what this tree measures, with 631 bytes of headroom. Nothing was shortened to fit; the
    # copy is what #355 asked for, and the next control on this page raises it again.
    #
    # What #493 wrote when it raised this line to 226 KB, kept because a ceiling is a statement of what
    # the page carries and how it grew: the page had been over the *old* 222 KB ceiling since #480 put
    # the two slice knobs (`conv_residency_slice_replies`, `conv_residency_min_replies`) on the
    # residency card — a label, a control and the tooltip naming what each bounds, per knob — measuring
    # 232,018 bytes there against the 227,328 then written here. #493 was filed rather than quietly
    # absorbed, and it set the ceiling at 226 KB, the nearest one above the 230,439 then measured, with
    # 985 bytes of headroom. Two things moved that figure between #480's measurement and #493's, and
    # both were recorded rather than assumed: #342 added `queue_per_key_depth` to the queue card — the
    # bound on how much of the fleet's one line a single credential may hold, its label, control and the
    # tooltip that says it is not a rate limit — and SPEC-R1 (#393 comment 14939, 2026-11-27) *retired*
    # `queue_per_server_factor`, so the per-server waiting cap lost its card, its label and its meaning
    # line. The retirement is why that figure (230,439) sat below #480's (232,018) despite a card being
    # added since: the two changes nearly cancel, and the queue card was net one control shorter.
    #
    # Older history, kept for the same reason:
    # #390 adds the Notifications card's *Send a test*: the button, the form it
    # posts through, the sentence naming its four answers, the warning line a mis-pointed Gotify URL
    # earns, and a longer tooltip on `notify_gotify_url` saying why a trailing fragment delivers
    # nothing. 198,272 bytes with all of that on the fixture, against the 192 KB this line used to
    # carry. The growth is the affordance and the copy that explains it, which is what the ticket asked
    # for, and nothing was shortened to fit. #353: one more control on the Branding card — `ui_locale`, a select whose
    # options are the languages this build ships catalogs for, its tooltip, and the sentence saying what
    # outranks this default (the account's own choice, then `?lang=`). 175,104 bytes at #352, 177,204
    # after that card, 179,353 here, 182,095 after #344's `model_evict_shadow_enabled` on the residency
    # card, 189,478 after #334's four pre-warm fields — the switch on the warm card and its three tuning
    # knobs inside that card's Advanced section. Each step is the field, its label, its control and the
    # tooltip that says what it does — the growth is the knob and its copy, and nothing was shortened to
    # fit. #346 adds one more control to that card: the regenerate button beside the instance name, the only Branding
    # field that is a label rather than a language code — 194,089 bytes before it, 194,440 after (+351).
    # #378 turns the `ui_locale` text box into the select this comment already described, and states the
    # whole chain the default sits at the end of: 195,947 bytes before that, 196,323 after (+376). The
    # budget stands, so the guard is now 0.1 % from its ceiling — the next control on this page raises it.
    #
    # It did, and nobody raised it. With #413 stashed out of the tree this page measured 205,094 bytes
    # against the 204,800 ceiling above — 294 over, so the guard has been red on this machine since before
    # #413 and the suite has been carrying exactly that one failure. #413's three knobs on the Warm-handoff
    # guard card (`benchmark_prompt_chars`, `benchmark_output_tokens`, `benchmark_max_runs_per_day` — each
    # a label, a control and the tooltip that says what it does) add 5,105 on top, for 210,199 here. Raised
    # to 210 KB by #416, which is also the ticket that asks for what this comment stopped carrying after
    # #378: the figures for #393's, #400's and #409's controls, one of which is what actually crossed the
    # ceiling. Nothing was shortened to fit, and nothing should be — these are the knobs an operator reads
    # from a tablet in a container they cannot shell into.
    #
    # #439 raises it again, for three more fields on the residency card: `conv_residency_enabled` (the
    # switch that makes a hold real rather than recorded), `conv_residency_enforce_ratio` (how much a hold
    # must save, and why it moved to 0), and `conv_residency_credit_turns` (how many re-prefills one hold
    # is credited with) — 210,199 bytes before them, 221,589 after (+11,390). The three explanations are
    # long because each one carries a fact an operator cannot get from the label: that the switch does
    # nothing without the per-server checkbox (#438 measured the economics per box, so a fleet-wide "on"
    # would have held a machine that retains no prefix), that the old fixed 2.0 was unreachable on turns
    # costing tens of seconds, and that the horizon charges more turns than the saving claims. Nothing was
    # shortened to fit.
    #
    # The ceiling then sat crossed by #480, and #493 exists because nobody wanted a budget raise written
    # into somebody else's commit. #480 puts two slice knobs on that same residency card —
    # `conv_residency_slice_replies` (how many replies one conversation may take before its slice ends)
    # and `conv_residency_min_replies` (the fewest replies it is given before a slice may take
    # the machine away at all) — each its label, its control and the tooltip that says what it bounds:
    # 232,018 bytes on plain `origin/devnext` against the 227,328 this line carried, where 221,589 was
    # the last figure anyone measured. #488 then took 1,219 back off, for 230,799 here — the sweep that
    # removed ticket references from the catalogue copy these tooltips render. That is the only text on
    # this page that got shorter, and it got shorter because a `(#439)` is not an explanation to the
    # person reading a tooltip, not to make a number fit; the two knobs and both explanations are intact.
    # Raised to 226 KB, the nearest ceiling above what was measured, which is the convention every raise
    # above follows. It leaves 625 bytes of headroom, so the next control on this page moves it again —
    # as it should.
    "/tokens": 13 * KB,  # #347: a new page. Two tables and one mint card, and most of its weight is
    # the six column explanations #219 requires plus the shown-once advice — the budget is here to catch
    # tooltips growing, not rows: three tokens cost 9.1 KB on the fixture fleet, and a row adds about
    # 1 KB while a tooltip does not.
    #
    # Raised to 13 KB for #1145: the three favicon links in `base.html`'s head are chrome on every page, and
    # this is the smallest page, so it is the one a fixed 231 bytes of head markup pushes past a ceiling
    # chosen in whole kilobytes. Measured 12,419 bytes with them; the three lines are 231 of those, so
    # 12,188 without. Nothing was cut to fit.
    #
    # #1203: the Peers page. Measured 12,780 bytes on this fixture with two federations — one still
    # invited, one verified and active — so the number includes an identity block, a fingerprint, an
    # expiry stamp and five action forms per card rather than an empty list.
    #
    # #1204 measured it again at 13,068: the invited card gained its Pause button (holding an invite
    # whose other side is down is the act the page could not offer before), and a paused card renders
    # *Return to invited* where a verified one renders Resume.
    #
    # #1206 measured 14,033: **This router's identity** is the other half of §8's trust check, so it is
    # three labelled facts (instance id, fingerprint, minted stamp), a copy-friendly pair of `<code>`
    # values and the two sentences that say what to do with them — and the honest sentence saying the key
    # cannot be rotated yet (#1195). Nothing was cut to fit. 14 KB is the nearest ceiling above what was
    # measured, which leaves 303 bytes: the next control on this page moves it again, and that is the
    # point of a budget rather than a cap.
    "/peers": 14 * KB,
}

# Lines that hold nothing but spaces or tabs, as a share of the page. That is the specific residue of a
# `{% … %}` line written into the HTML, and after #228's trim it measures 0.0% on all four pages; the
# same pages measured 3.1-10.6% before. Content cannot push this number up by accident, so the limit
# stays tight — if it trips, the trim settings went backwards rather than the page gaining content.
BLANK_LINE_SHARE_LIMIT = 0.01

_NEWLINE_INDENT = re.compile(r"\n[ \t]+")


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _seed_fleet() -> None:
    """A fixed, representative fleet: live servers in the shapes the page renders, plus tombstones.

    Written directly rather than through discovery (#239: the engine probe is the only writer of the
    protocol verdict), because this fixture needs a page, not a working engine.
    """
    owner = _admin_id()

    async def _go() -> None:
        async with get_session_factory()() as s:
            live = [
                {"name": "gpu-one", "connect_mode": ConnectMode.direct,
                 "status": ServerStatus.online, "node_type": NodeType.fast, "engine_type": "lmstudio",
                 "engine_version": "0.9.1", "single_model_mode": True, "max_concurrent": 1,
                 "share_scope": ShareScope.owner, "display_name": "Studio on the 3090",
                 "protocols_json": '["openai", "anthropic"]'},
                {"name": "box-d", "connect_mode": ConnectMode.tunnel,
                 "status": ServerStatus.online, "node_type": NodeType.fast, "engine_type": "omlx",
                 "engine_version": "1.4.2", "single_model_mode": True, "max_concurrent": 2,
                 "share_scope": ShareScope.all, "display_name": "Mac Studio pool",
                 "protocols_json": '["openai"]'},
                {"name": "rack-3", "connect_mode": ConnectMode.direct,
                 "status": ServerStatus.degraded, "node_type": NodeType.slow, "engine_type": "vllm",
                 "engine_version": "0.6.3", "single_model_mode": False, "max_concurrent": 8,
                 "share_scope": ShareScope.specific, "display_name": None,
                 "protocols_json": '["openai", "anthropic"]'},
                {"name": "edge-ollama", "connect_mode": ConnectMode.tunnel,
                 "status": ServerStatus.offline, "node_type": NodeType.auto, "engine_type": "ollama",
                 "engine_version": "0.5.7", "single_model_mode": True, "max_concurrent": 1,
                 "share_scope": ShareScope.owner, "display_name": "Office box",
                 "protocols_json": "[]"},
                {"name": "legacy-closed", "connect_mode": ConnectMode.direct,
                 "status": ServerStatus.online, "node_type": NodeType.auto, "engine_type": "llamacpp",
                 "engine_version": "b3900", "single_model_mode": True, "max_concurrent": 1,
                 "share_scope": ShareScope.owner, "enabled": False, "display_name": "Kept for pricing",
                 "protocols_json": '["openai"]'},
                {"name": "hidden-some", "connect_mode": ConnectMode.direct,
                 "status": ServerStatus.online, "node_type": NodeType.fast, "engine_type": "custom",
                 "engine_version": None, "single_model_mode": False, "max_concurrent": 4,
                 "share_scope": ShareScope.all, "model_access_mode": ModelAccessMode.allowlist,
                 "model_selection_json": '["gpt-oss-20b"]', "display_name": "Selective gateway",
                 "protocols_json": '["openai"]'},
            ]
            servers: list[Server] = []
            for spec in live:
                srv = Server(owner_id=owner, engine_url=DEAD_ENGINE, **spec)
                s.add(srv)
                await s.flush()
                servers.append(srv)

            for srv in servers:
                for j in range(4):
                    model_id = f"model-{srv.name}-{j}"
                    s.add(ServerModel(
                        server_id=srv.id, model_id=model_id,
                        context_length=8192 + 4096 * j,
                        capabilities_json=json.dumps({
                            "chat": True, "streaming": True, "tools": j % 2 == 0,
                            "vision": j == 3,
                        }),
                        capability_overlay_json=json.dumps({"declared": {"json_mode": j % 3 == 0}}),
                        status=ModelStatus.ready if j else ModelStatus.unloaded,
                        cost_in_per_mtok=0.15 if j % 2 == 0 else None,
                        cost_out_per_mtok=0.60 if j % 2 == 0 else None,
                        cost_cached_in_per_mtok=0.05 if j == 0 else None,
                        params_json=json.dumps(
                            {"temperature": 0.7, "max_tokens": 512} if j % 2 == 0 else {}
                        ),
                        deleted_at=utcnow() if j == 3 else None,
                    ))

            # Deleted servers render as tombstone cards inside a collapsed <details>; the live fleet
            # this ticket measured had 49 of them against 6 live servers, so the section is part of the
            # page weight whether or not anyone opens it.
            for i in range(12):
                srv = Server(
                    owner_id=owner, name=f"retired-{i}", connect_mode=ConnectMode.direct,
                    engine_url="", status=ServerStatus.offline, deleted_at=utcnow(),
                )
                s.add(srv)
                await s.flush()
                s.add(ServerModel(server_id=srv.id, model_id=f"model-retired-{i}"))

            for i in range(12):
                s.add(RequestLog(
                    ts=utcnow(), model_requested=f"model-gpu-one-{i % 4}", status=200,
                    server_id=servers[0].id, prompt_tokens=320, completion_tokens=180,
                ))
            # #347: the Tokens page renders two tables — live credentials and expired ones — and both
            # are weight a reviewer of the tablet layout has to see. Two rows of each shape, with one
            # used and one not, so the "never" of an unused token and the "never" of a token with no
            # expiry both appear as the page serves them.
            s.add(AdminApiToken(user_id=owner, created_by=owner, name="agent-live",
                                token_hash=hash_token(generate_admin_token()),
                                last_used_at=utcnow(),
                                expires_at=utcnow() + timedelta(days=30)))
            s.add(AdminApiToken(user_id=owner, created_by=owner, name="agent-open",
                                token_hash=hash_token(generate_admin_token())))
            s.add(AdminApiToken(user_id=owner, created_by=owner, name="agent-stale",
                                token_hash=hash_token(generate_admin_token()),
                                expires_at=utcnow() - timedelta(days=2)))
            # #1203: two federations, so the Peers page is measured with rows rather than with an empty
            # list. One is still invited — its card carries the code's expiry and no identity block — and
            # one is verified and active, which is the only shape that renders their instance id, the
            # key fingerprint, the verified stamp and the Resume control.
            s.add(Peer(owner_id=owner, handle="peer-invited", display_name="Second hand",
                       base_url="https://peer-invited.invalid", state=PeerState.invited,
                       peering_code_hash=hash_token("payload-peer-code-1"),
                       peering_code_expires_at=utcnow() + timedelta(days=7)))
            s.add(Peer(owner_id=owner, handle="peer-active", display_name="Proven",
                       base_url="https://peer-active.invalid", state=PeerState.active,
                       peering_code_hash=hash_token("payload-peer-code-2"),
                       peering_code_expires_at=utcnow() + timedelta(days=7),
                       remote_code_enc="payload-remote-envelope",
                       remote_instance_id="payload-peer-instance",
                       remote_public_key=b64encode(b"payload key material, 32 bytes.").decode(),
                       verified_at=utcnow()))
            await s.commit()

    asyncio.run(_go())


def _rendered_pages() -> dict[str, str]:
    with TestClient(app) as c:
        _login(c)
        return {path: c.get(path).text for path in REVIEW_BUDGETS}


def _whitespace_share(html: str) -> float:
    """Share of bytes that are a line break followed by indentation (#228's metric)."""
    return sum(len(m.group(0)) for m in _NEWLINE_INDENT.finditer(html)) / max(len(html), 1)


def _blank_line_share(html: str) -> float:
    """Share of bytes on lines that hold nothing but spaces or tabs — the engine's block-tag residue."""
    lines = html.split("\n")
    blank = sum(len(line) for line in lines if line and not line.strip())
    return blank / max(len(html), 1)


def _report(pages: dict[str, str]) -> None:
    for path, html in pages.items():
        print(f"{path}: {len(html):,} bytes, newline+indent {_whitespace_share(html):.1%}, "
              f"blank-line residue {_blank_line_share(html):.1%}")


# --------------------------------------------------------------------------- the engine's whitespace
def test_the_jinja_environment_trims_template_whitespace():
    """`trim_blocks` + `lstrip_blocks` are on (#228), and they actually trim.

    Reverting either flag costs roughly a third of every admin page, so this is pinned on the
    environment the pages render through rather than only inferred from payload sizes.
    """
    assert templates.env.trim_blocks, "trim_blocks off: the newline after every block tag is served again"
    assert templates.env.lstrip_blocks, "lstrip_blocks off: template indentation is served again"

    rendered = templates.env.from_string(
        "<div>\n  {% if shown %}\n  <b>content</b>\n  {% endif %}\n</div>"
    ).render(shown=True)
    assert rendered == "<div>\n  <b>content</b>\n</div>", rendered


# --------------------------------------------------------------------------- page weight
def test_admin_page_payload_within_review_budget():
    """The four heaviest admin pages stay inside their review budgets — a prompt to double-check, not
    a cap to obey at all costs.

    A failure here means one of these pages got heavier. Read the diff and ask whether that growth is the
    content you meant to add. If it is, **raise `REVIEW_BUDGETS[...]` in this file** — do not shrink
    markup, drop or shorten tooltips, or cut explanations to get the number back under: the tooltips carry
    the #140 / #165 / #216 prose and are worth more than the bytes. If the growth is *not* intended, the
    diff is the answer, and #228's whitespace regression is the first thing to look for.
    """
    _seed_fleet()
    pages = _rendered_pages()
    _report(pages)

    over = [
        f"{path}: {len(pages[path]):,} bytes, budget {REVIEW_BUDGETS[path]:,} bytes"
        for path in REVIEW_BUDGETS
        if len(pages[path]) > REVIEW_BUDGETS[path]
    ]
    assert not over, (
        "Admin page(s) grew past their review budget:\n" + "\n".join(over)
        + "\nRaise `REVIEW_BUDGETS[...]` in this file if this growth is intended — this guard exists to"
        " make page weight visible, not to cap it. Do not shrink markup, drop tooltips, or cut content to"
        " pass it. If the growth was not intended, check whether template whitespace came back (#228)."
    )

    # The specific #228 regression: the engine writing a block tag's own line into the HTML.
    leaky = [
        f"{path}: {_blank_line_share(pages[path]):.1%} of its bytes are lines holding only indentation"
        for path in REVIEW_BUDGETS
        if _blank_line_share(pages[path]) > BLANK_LINE_SHARE_LIMIT
    ]
    assert not leaky, (
        "Admin page(s) are shipping engine whitespace again:\n" + "\n".join(leaky)
        + f"\nThe limit is {BLANK_LINE_SHARE_LIMIT:.0%}, and real content does not move this number. Check"
        " that `trim_blocks` and `lstrip_blocks` are still set on the Jinja environment in `admin/web.py`"
        " before changing anything else."
    )
