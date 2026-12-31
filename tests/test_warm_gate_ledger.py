"""#211: the warm-handoff load window as a ledger column, end to end on the read surfaces.

`proxy/router.py` stamps `RequestLog.warm_gate_ms` on each engine attempt (the capture tests are in
`tests/test_warm_guard.py`). This file pins what the number has to *do* once it exists:

* the column is nullable with no default, so rows written before #211 stay NULL — "no gate ran" — and a
  router that has not been upgraded yet keeps inserting without it;
* the migration chain stays single-headed, so a new revision cannot fork the schema;
* the request-log page renders absent and zero differently, which is the #66 discipline the ticket's
  decision 2 requires (`NULL` = no gate on this attempt, `0` = the gate ran and the model was resident);
* `GET /analytics/requests` carries the field on every row, so a cost model can sum the three
  consecutive windows — queue wait, load window, engine time — instead of pricing a swap at zero.

The file has since become where the ledger's **column migrations** are pinned: the single-head chain check
names whichever revision is head today, and #446's two residency columns (`residency_wait_bound`,
`residency_pair_waiters`) are held to the same discipline as the gate window above — nullable with no
default, a batch ALTER an older row survives as NULL through, and the same `0`-against-NULL difference
carried into the admin listing that `scripts/queue_guard.py` reads its SPEC-H1 verdict from. #532's two
residency machine ids (`residency_asked_server_id`, `residency_reask_server_id`) join them, with one ruling
of their own: a machine id on a ledger row is a bare integer with no foreign key, so it keeps naming a box
a later removal has taken out of the table (#206).
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import re
import uuid

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Boolean, Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, ConnectMode, RequestLog, Server, User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
# The #211 revision and the head it extends (`docs/development.md`: one linear chain).
GATE_REVISION = "b8d2f7a4c1e6"
GATE_REVISION_FILE = "b8d2f7a4c1e6_warm_gate_ledger_column.py"
PREVIOUS_HEAD = "a9c4e6b2d8f3"
# #208's `auth_source` column, #234 Part 2's `gap_reason` on top of it, #276's
# `user.sessions_invalidated_at` above those, #288's `credentials_invalidated_at` plus the
# `accountedit` table above that, #284's `server.insecure_transport` above that, #285's
# `serveredit.source` above that, #255's single-model provenance columns above that, #292's
# `accountedit.kind` above that, and #277's `server.disabled_by_guard` above that. The check below is
# about staying single-headed, not about which ticket wrote the last revision, so it names the head it
# expects.
AUTH_SOURCE_REVISION = "e7b2d5a8c3f1"
GAP_REVISION = "f8a2c5d9b3e1"
SESSION_REVISION = "f9b4d6e0a2c3"
REVOCATION_REVISION = "fa7b2c9e4d15"
TRANSPORT_REVISION = "a4c8e2f7d1b5"
EDIT_SOURCE_REVISION = "b7d2f1a8c3e6"
# #255: `server.single_model_human_set_at` / `_inferred_at` / `_evidence`, and `serveredit.actor_id`
# made nullable so a router-authored verdict row can name the router rather than a person.
INFERENCE_REVISION = "c9e4a2f6d8b3"
# #292: `accountedit.kind`, nullable, so the three administrator acts a history row can record are
# readable as three sentences instead of being guessed at.
ACCOUNT_KIND_REVISION = "d1f4a9c7b2e8"
# #277: `server.disabled_by_guard`, nullable, so lifting the private-engine URL switch can put back
# exactly the rows it stopped and leave a server its owner had already turned off.
GUARD_REVISION = "e3b7d1c9a4f2"
# #197: the durable route matrix (#192's shape one dimension wider), first stored as
# `server.route_matrix_json`.
ROUTE_MATRIX_REVISION = "ab6d3f7c2e91"
# #293: `deletionvault`, the encrypted identity an erasure destroys. A new table rather than a column,
# which is why its revision creates a table through the skew-tolerant helpers (#257) instead of an
# `add_column` — and why an upgrade onto it starts empty: nothing is kept until the next erasure.
DELETION_VAULT_REVISION = "b7c1e4a9d2f5"
# #332: `route_verdict`, one row per (server, route), replacing #197's JSON document (#308's answer). This
# revision both creates the table and drops the column it backfilled from, so `downgrade` has to rebuild
# the documents — the reason it is the one revision in this chain that carries a two-way data migration.
ROUTE_VERDICT_REVISION = "c7e2b9d5a8f3"
# #289: `server.guard_reason`, nullable — the sentence a guard produced when it took a row out, so the
# card and the API can name the address without a lookup at render time. The marker says who did it;
# this says what it saw.
GUARD_REASON_REVISION = "d4a8f2c6b9e1"
# #341: `requestlog.admission_note`, the bounded `server_id:reason` pairs saying which hosts admission
# ruled out on a refusal. A plain nullable column with no backfill, so it rides the same batch-ALTER
# path as the timing columns above.
ADMISSION_NOTE_REVISION = "c9e5a1b7d3f2"
# #352: the three `requestlog` columns the pin-displacement shadow writes — `flip_verdict`,
# `flip_pinned_server_id`, `flip_cost_ms`. The pinned-server id is deliberately a bare integer with
# no foreign key: a shadow row must survive the machine it names being deleted, because the row is
# evidence about a server that no longer exists rather than a claim about one that does.
PIN_FLIP_REVISION = "d8f3b2e7a1c6"
# #353: `user.locale`, the account's own UI language. Nullable, because "no choice yet" has to mean
# follow the operator's `ui_locale` default rather than freeze every existing account on English.
USER_LOCALE_REVISION = "e1c7a9f4b2d8"
# #344: the five `requestlog` columns the resident-model eviction shadow writes — `shadow_evict_verdict`,
# `shadow_evict_model`, `shadow_evict_cost_ms`, `shadow_evict_saved_ms`, `shadow_evict_waiters`. Like
# #352's pinned-server id, `shadow_evict_model` is a plain string with no foreign key: it names a model
# this machine may no longer even list, and the row is evidence about a cache rather than a reference to
# a row that has to exist.
EVICTION_SHADOW_REVISION = "a3f8d2c6b9e1"
# #315: the five `requestlog` columns the shared-backlog shadow writes — `backlog_verdict`,
# `backlog_alt_rank`, `backlog_alt_wait_ms`, `backlog_alt_model`, `backlog_alt_count`. Like #344's
# `shadow_evict_model`, the model and the rank are plain values with no foreign key: they describe a
# candidate for one slot at one instant, and the row is evidence about a dispatch rather than a
# reference to a key or a server that has to keep existing.
SHARED_BACKLOG_REVISION = "b4d7e1c9a2f6"
# #397: `backlog_alt_startable`, the one column this revision adds. It carries what the shared-backlog
# shadow could ask but never answer — whether this machine could have *begun* the model it is being
# said to have deserved the slot for — and it is nullable with no backfill for the same reason #315's
# five are: a row written by a router that could not see load state must read as "not asked", never as
# a claim about a machine nobody checked.
STARTABILITY_REVISION = "c7a4f1d8e2b9"
# #413: `modelbenchmark`, a new table rather than ledger columns — a benchmark run is a measurement the
# router took deliberately, and it must not be reachable from any traffic aggregate. The revision adds
# the table and no column to `requestlog`, which is the point: nothing in §10's readers can pick it up.
BENCHMARK_REVISION = "d5a9c2f7b1e8"
# #381 Phase 1: the six `requestlog` columns the rotation-lease shadow writes — `shadow_lease_verdict`,
# `shadow_lease_owner`, `shadow_lease_hold_ms`, `shadow_lease_wait_ms`, `shadow_lease_waiters`,
# `shadow_lease_age_ms`. Nullable with no default and no backfill, like every shadow's columns before
# them: a row written by a router that never asked the question must read as "not asked", never as a
# rule that declined. `shadow_lease_owner` carries a model name and no foreign key for the same reason
# #344's `shadow_evict_model` does — it describes one machine at one instant.
LEASE_SHADOW_REVISION = "e7b3c4a8d1f5"
# #439 Phase 3: the acting half of the residency rule. One column on `server` — `residency_enabled`,
# the machine's own switch, because #438 measured the economics per box rather than per engine family —
# and the three nullable `requestlog` columns the hold writes: `residency_wait_ms` (the wait taken
# *before* a slot, so 0 answers "asked and admitted" and NULL answers "never asked"),
# `residency_saved_ms` (the re-prefill the hold was buying) and `residency_declined_by` (the rule that
# refused a hold that was considered). Same discipline as every shadow's columns above: no default, no
# backfill, and a row written by a router with neither switch on reads as "not asked", never as a rule
# that declined.
RESIDENCY_ENFORCE_REVISION = "f2c8a4e6b7d1"
# #342's one nullable column on `clientkey` — `waiting_bound`, the exception an admin names for one
# credential beside the router-wide `queue_per_key_depth`. Nullable because "no exception" is a real
# answer a key minted before the column has to keep.
KEY_WAITING_BOUND_REVISION = "b7d3f0a6c2e4"
# #355's four nullable `requestlog` columns — `chain_reconstructable`, `chain_replay_cost_ms`,
# `chain_alt_startable`, `chain_alt_count`. They describe the **shape of a request body** the router
# held in memory and threw away, and hold none of it, which is the privacy half of the ruling these
# columns exist to test. Nullable with no default and no backfill like every shadow before them: a row
# written by a router that never asked — or a chained turn whose own machine could take it, where no
# counterfactual was needed — must read as "not asked", never as "this chain could not move".
CHAIN_SHADOW_REVISION = "d8e4b2a9c1f7"
# #491's two nullable integer columns on `servermetrics` — `ok_1h` and `bad_1h`, the counts
# `error_rate_1h` was computed from. The ratio alone cannot rebuild the rolling 1 h error window after
# a restart (it has no denominator), so SPEC-S1's remaining half stores the measurement behind it.
# Nullable with no default and no backfill like every column before them: a row written before the
# column cannot describe a window nobody counted, and an empty window is "not measured", not zero.
ERROR_WINDOW_REVISION = "e4c7a9d2b5f8"
# #475's five nullable columns on `requestlog` — `warm_wait_verdict`, `warm_wait_spared_server_id`,
# `warm_wait_ms`, `warm_wait_cost_ms`, `warm_wait_drain_measured`. They put both sides of one admission
# decision on the row that made it: how long the machine with the model already resident was projected to
# free up, and what rebuilding the prompt on the machine actually chosen was expected to cost. Nullable
# with no default and no backfill like every shadow before them: a row written by a router that never
# asked this question cannot describe a trade nobody weighed, and "the order gave nothing up" has to stay
# distinguishable from "the order was right" (#66).
WARM_WAIT_REVISION = "a7d4e6c9b2f8"
# #514's one nullable column on `requestlog` — `conv_parent_verdict`, what the `previous_response_id`
# the caller supplied contributed to the identity the row already names — and the two nullable columns
# on `responsestate` that make a parent readable: `conversation_id` and `conv_turn_no`, the identity the
# turn that minted the id resolved to. A chain written before this revision has NULL in both, which is
# "not recorded" rather than an identity of turn 0, and its hard route works untouched. Nullable with no
# default and no backfill like every instrument before them: a row whose caller named no parent must read
# as "not asked", never as a verdict the router never reached (#66).
PARENT_EVIDENCE_REVISION = "b3e8d1c7a4f2"
# #355's two nullable `requestlog` columns — `chain_rehome_server_id`, `chain_rehome_reason`. They are
# the first pair in this chain that records a routing rule **acted on** rather than a counterfactual
# considered: which server a chained turn left, and which of the three ways that server could not serve
# it. Nullable with no default and no backfill like every instrument before them: a router that never had
# the behaviour never made the decision, and a pinned chain must read "did not move", never "could not
# have moved" (#66). The id is a bare integer with no foreign key, as `flip_pinned_server_id` is, so a
# row outlives a deleted machine and still names it.
CHAIN_REHOME_REVISION = "c4f9a2e6b7d1"
# #513's three nullable `requestlog` columns — `queue_displacements`, `queue_times_displaced`,
# `queue_pushed_by_rank`. They are the first pair of columns in this chain that record what one
# request's admission *did to another's place*, in both directions, and the third names the rank that
# did it: a count alone could not show whether the pushes ran down the priority ladder as ruled.
# Nullable with no default and no backfill like every instrument before them — a request that took a
# free slot or queued below the bound was never asked either question, and writing 0 would make
# "not asked" and "asked and nothing happened" the same number (#66).
DISPLACEMENT_REVISION = "d7a4c9f2e8b3"
# #446's two nullable `requestlog` columns — `residency_wait_bound`, `residency_pair_waiters`. They are
# the first pair that describe a residency hold *from the inside*: until now a row said how long a
# caller was held and, since #473 item 2, how the holding ended, but nothing said whether anything
# shorter than the ceiling was ever in front of it, nor whether anyone else was waiting for the pair.
# Nullable like every instrument before them: a request residency never evaluated was never asked either
# question, and 0 on the count is an answer ("alone behind the owner") that NULL must not imitate (#66).
HOLD_BOUND_REVISION = "e8b3d5a1c9f4"
HOLD_BOUND_REVISION_FILE = "e8b3d5a1c9f4_residency_wait_bound_columns.py"
# #523's one non-nullable `servermodel` column — `source`, `advertised` or `inferred`. It is the first
# column in this chain that records **who made a claim** rather than what a request measured: model rows
# had exactly one writer (the body of `GET /v1/models`), and #523 lets a detected engine family write one
# from its native endpoint, so the two kinds can no longer look identical. Not nullable with a
# `server_default` of `advertised` and an explicit backfill — unlike the instruments above, "unknown" is
# not a third answer for a row that either came from the engine or did not, and every row this router had
# ever written came from the engine's own list. Discovery rewrites it on every cycle.
MODEL_PROVENANCE_REVISION = "e5b7d3a9c4f2"
# #532's two nullable `requestlog` columns — `residency_asked_server_id`, `residency_reask_server_id`. They
# answer the question #531's fix left unanswered: a residency hold is priced against **one** machine, but the
# acting gate is asked per candidate and SPEC-Q1's fleet award (#497) lets a different machine hand out the
# slot, so `residency_wait_ms` alone cannot say whether those seconds defended the box that served the request
# or one it walked away from. Each id is NULL exactly where that question was never asked (#66), and each is a
# bare integer with no foreign key for the same reason `flip_pinned_server_id` and `chain_rehome_server_id`
# are: the row outlives the machine, and an instrument column must not become a link a server removal has to
# maintain (#206).
RESIDENCY_ASKED_REVISION = "c9d5e7b1a3f6"
RESIDENCY_ASKED_REVISION_FILE = "c9d5e7b1a3f6_residency_asked_server_columns.py"
# #609's `requestlog.queue_full_skipped_ids`: the machine a #314 hop walked past, on the row the hop
# *saved*. Before it, the hop was the only routing decision of its size this ledger could not count —
# #587's witness had to prove the hop from the refusing engine's own log, and `scripts/queue_guard.py`
# could not report a hop rate at all, because a served row carried no trace of the refusal it walked past.
# Ids, never names, keeping #341's discipline for a string a caller may see.
QUEUE_FULL_HOP_REVISION = "fb3c8d2a6e41"
QUEUE_FULL_HOP_REVISION_FILE = "fb3c8d2a6e41_queue_full_hop_ledger_column.py"
# #569's two `requestlog` relations — whose warm claim a residency hold was defending. A residency hold
# is owner-blind by #570's ruling, and that ruling's 20 s cap was sized by *deriving* who held each pair,
# because nothing on a row could say: the conversation id is a hash folding in the key that made it, and
# `caller_is_owner` relates the row to the *serving* machine's owner, which is the wrong box for a hold
# paid against another. These columns make it a read. Relations rather than account ids, inheriting
# #471's ruling for the same #206 reason: this ledger is read by grantees.
HOLDER_RELATION_REVISION = "d3a8c6f2b9e4"
HOLDER_RELATION_REVISION_FILE = "d3a8c6f2b9e4_residency_holder_relation_columns.py"
# #645's `user.hide_from_leaderboard`: the account's own answer to whether it is ranked. The column
# rather than a filter in Python, because a board that dropped opted-out rows after the `LIMIT` would
# return a short list whose head it had already decided was visible.
LEADERBOARD_OPT_OUT_REVISION = "b7d4e2a9c158"
LEADERBOARD_OPT_OUT_REVISION_FILE = "b7d4e2a9c158_user_leaderboard_opt_out.py"
# #765's `requestlog.residency_caller_owns_asked`: the **caller's** relation to the machine a residency
# question was asked about. #569's two holder relations cannot identify #632's capped population on
# their own — `holder_owns_asked is False` is equally a stranger waiting behind another stranger, which
# #570's ruling leaves alone — and `caller_is_owner` relates the row to the *serving* box, which since
# #531 need not be the box the seconds were paid against. The population is three relations, and this is
# the third one.
CALLER_OWNED_ASKED_REVISION = "c4e7a1b9d5f2"
CALLER_OWNED_ASKED_REVISION_FILE = "c4e7a1b9d5f2_residency_caller_ownership_relation.py"
# #716's `requestdaystats`: the day the retention job prunes is summed before it goes, so an operator
# who keeps 30 days of rows still has every day the router has served. The first table whose purpose is
# to outlive `requestlog`, and the reason it carries no account, key or conversation column.
DAY_SUMMARY_REVISION = "d8f3a1c6b2e9"
DAY_SUMMARY_REVISION_FILE = "d8f3a1c6b2e9_request_day_stats.py"
# #642's `requestlog.queue_bound`: which depth spoke on a `queue_full` refusal, `fleet` or `per_key`,
# NULL on every row that was not refused for depth. Added late — the commit landed the migration without
# moving this pin, which left the chain assertion red for the next author, the exact failure mode this
# file exists to catch (#502's note below).
QUEUE_BOUND_REVISION = "e6a2b4c8d173"
QUEUE_BOUND_REVISION_FILE = "e6a2b4c8d173_queue_bound_ledger_column.py"
# #691's `userblacklist`: the caller's routing opt-out — one row per exclusion, of one server or of
# one owner's whole fleet, present and future servers alike.
BLACKLIST_REVISION = "d4f8a2c6e913"
BLACKLIST_REVISION_FILE = "d4f8a2c6e913_user_blacklist.py"
# #752's `requestlog.relay_server_id`: the machine a Responses-API state-door refusal was about, on a
# row that is deliberately null-server under #133. The column is what lets a per-server view show a
# route-level failure without charging it to the machine's error rate, which is the half option 2 would
# have reversed.
RELAY_TARGET_REVISION = "f3b6d8a2c4e1"
RELAY_TARGET_REVISION_FILE = "f3b6d8a2c4e1_relay_target_ledger_column.py"
# #434's `server.stream_to_upstream`: the per-server lever that asks an engine to stream an answer its
# caller asked for in one piece. Nullable with no server default, because NULL is a real state — it means
# the engine family's statement decides — and backfilling existing rows to either boolean would turn the
# mechanism on or off for every server registered before this column existed.
STREAM_LEVER_REVISION = "b4e7d2a9c6f1"
STREAM_LEVER_REVISION_FILE = "b4e7d2a9c6f1_server_stream_to_upstream.py"
# #839's `cacheepoch`: the one-row generation that bounds how long a second worker may answer admission
# from #630's cached read-set. A table rather than a `Setting` row for the same reason as `sessionepoch`
# beside it — `reset_runtime_settings()` deletes every setting — and the first migration whose payload is
# a row it has to seed, since a generation nobody can read is worse than no mechanism.
CACHE_EPOCH_REVISION = "e5c9a7b3d6f2"
CACHE_EPOCH_REVISION_FILE = "e5c9a7b3d6f2_admission_cache_epoch.py"
# #673's `requestlog.flip_outranking`: the outranking count a pin-flip verdict was weighed against,
# which until now existed only on a log line. The verdict stays as it is — a new enum name would
# reinterpret rows already written — so the number that separates "late" from "outranked and stuck"
# rides beside it, on #315's `backlog_alt_count` precedent.
FLIP_OUTRANKING_REVISION = "f7a2c5d8e3b1"
FLIP_OUTRANKING_REVISION_FILE = "f7a2c5d8e3b1_flip_outranking_ledger_column.py"
# #668's data-only revision: `conv_residency_slice_floor_replies` became
# `conv_residency_min_replies`, and the row moves with the name because the stored value still
# means something (#480's minimum, which #664 made the run's floor). No column is added or
# dropped — the JSON is copied by the database, so an override an operator chose survives the
# rename instead of reverting to 3.
MIN_REPLIES_NAME_REVISION = "a6c1e4f8b2d7"
MIN_REPLIES_NAME_REVISION_FILE = "a6c1e4f8b2d7_rename_residency_min_replies_setting.py"
# #693's `servers.share_windows_json`: the weekly sharing schedule, a text column holding the UTC window
# list because a schedule is read whole at admission and never queried by part. It adds no setting, so the
# settings guards stay where they are and only this chain moves.
SHARE_WINDOWS_REVISION = "c7d3a5f1e9b4"
SHARE_WINDOWS_REVISION_FILE = "c7d3a5f1e9b4_share_windows_json.py"
# #868's `connection_pin` re-key: `(conversation_id, model)` replaces `(key_id, model)` as the primary
# key. The revision **replaces the table** rather than converting it, which no revision here did before:
# a pin expires on `pin_ttl_s`, and a `(key_id, model)` row says nothing about which of that key's
# conversations it was about, so the ruling's "start fresh" is a drop rather than a guess. It is in the
# chain like any other revision, and named here like any other, because the chain pin is what catches a
# revision written off a head that has already been superseded.
PIN_CONVERSATION_KEY_REVISION = "b8d4f1a6c3e2"
PIN_CONVERSATION_KEY_REVISION_FILE = "b8d4f1a6c3e2_conversation_keyed_pins.py"
# #532's build ruling (2026-12-20), on the two questions its record half left open. Two nullable
# `requestlog` columns: `residency_reask_wait_ms` — the second ask's wait, which reverses #531's summed
# `residency_wait_ms` and makes that column the first ask's — and `shadow_residency_server_id`, the
# machine the residency shadow priced, the acting columns' attribution copied to the counterfactual.
# Nullable with no default and no backfill like every instrument before them, and the split's meaning
# change is the one thing in this chain a reader cannot infer from the column names: a row written
# before this revision holds a sum in a column that now holds one term, which is exactly why no backfill
# pretends otherwise (#66).
SPLIT_WAIT_REVISION = "d2a6f4c8b3e1"
SPLIT_WAIT_REVISION_FILE = "d2a6f4c8b3e1_residency_reask_wait_and_shadow_asked.py"
# #683's `notify_channel`: the alert destination an account adds for itself — a Discord webhook or a
# Gotify server — under the ruling of 2026-12-20 (comment 27451). A table rather than two more
# `Setting` rows, because a setting is deployment-wide and this is per account, and because
# `reset_runtime_settings()` deletes every setting. Both secret columns are ciphertext under #247's
# envelope, which is the same reason neither is ever read back by a route.
NOTIFY_CHANNEL_REVISION = "e7b3c9d04a12"
NOTIFY_CHANNEL_REVISION_FILE = "e7b3c9d04a12_notify_channel_per_account_alerts.py"
# #978's stamp that clears a server card's administrator-edit line: one nullable column on `server`,
# not a seen-row per viewer, because the card builds that line from `s.owner_id == user.id` and there
# is therefore exactly one viewer of it.
EDITS_ACK_REVISION = "b6d1f3a9c2e4"
EDITS_ACK_REVISION_FILE = "b6d1f3a9c2e4_server_edits_acknowledged_at.py"
# #913's one sentence per route row, written by a caller's request rather than by the battery: a
# structured-decision door that refused with a logprobs complaint is a fact the machine's card should
# carry, and `route_verdict` is the only place a per-route fact lives. One non-nullable `Text` column
# with a `""` default, because "nothing to report" is the state of nearly every row.
ROUTE_NOTE_REVISION = "c7e2f4a0b3d5"
ROUTE_NOTE_REVISION_FILE = "c7e2f4a0b3d5_route_verdict_note.py"
# #992's virtual-profile generation defaults: one non-nullable `Text` column on `virtual_profile`
# holding the profile's JSON-object defaults, with `{}` as the server default.
VIRTUAL_PARAMS_REVISION = "c4f2a8b6d1e3"
VIRTUAL_PARAMS_REVISION_FILE = "c4f2a8b6d1e3_virtual_profile_params.py"
# #985's singleton worker lease table, re-parented on #992's head so the chain stays single-headed.
WORKER_LEASE_REVISION = "d9b3e7a1c5f2"
WORKER_LEASE_REVISION_FILE = "d9b3e7a1c5f2_worker_lease.py"
# #1037's public-address verdict column, re-parented after #985's worker lease so the chain stays one head.
ENGINE_PUBLIC_REVISION = "f1c8d4a7b2e6"
ENGINE_PUBLIC_REVISION_FILE = "f1c8d4a7b2e6_engine_address_public.py"
# #988: the `best` → `preferred_order` strategy rename data migration, re-parented onto #992's head.
PREFERRED_ORDER_REVISION = "d4f1a7c2e9b3"
PREFERRED_ORDER_REVISION_FILE = "d4f1a7c2e9b3_preferred_order_strategy.py"
# #1071: operator-declared context length on a model row, re-parented after #988's migration.
DECLARED_CONTEXT_REVISION = "e9a1c4b7d2f6"
DECLARED_CONTEXT_REVISION_FILE = "e9a1c4b7d2f6_declared_context_length.py"
# #1102: the gate-less router-derived load instrument columns on `requestlog`, re-parented above #1071's migration.
ROUTER_GATE_REVISION = "b2e4f6a8c1d3"
ROUTER_GATE_REVISION_FILE = "b2e4f6a8c1d3_router_gate_estimate_ledger_columns.py"
# #1176 stage 1: the worker registry (`workernode`) and the named fleet-loop leases (`leaderlease`).
# Two tables in one revision because they answer the one question #985 parked: what a second process
# may know about the others.
WORKER_COORDINATION_REVISION = "c8e3a5f1d7b2"
WORKER_COORDINATION_REVISION_FILE = "c8e3a5f1d7b2_worker_registry_and_leader_leases.py"
# #1177 stage 1: the instance identity row (`instanceidentity`) and the peer registry (`peer`). One
# revision because the two tables answer one question — who this box is, and who it is talking to —
# and a peer row is meaningless without the identity that proves the other side.
PEERING_REVISION = "e4b7d2f9a1c6"
PEERING_REVISION_FILE = "e4b7d2f9a1c6_peering_identity_and_peers.py"
# #1177 stage 1, part 2: the four columns a handshake needs on `peer` — the code the other router minted
# for us, the nonce we issued them and when, and the last failure's reason. One revision because they
# belong to the same exchange, and none of them is meaningful on a row that has no relationship yet.
HANDSHAKE_COLUMNS_REVISION = "b6d8e2f4a9c3"
HANDSHAKE_COLUMNS_REVISION_FILE = "b6d8e2f4a9c3_peer_handshake_columns.py"
# #1177 stage 1, part 3: the marker that says a `server` row is a peer's catalog rather than a machine.
# One column, because it is the only fact that survives a peer's tombstone — the handle is reusable
# afterwards, so a name cannot tell a pseudo-server from an ordinary box registered with the same name.
PEER_SERVER_LINK_REVISION = "d7a4c2e8b5f1"
PEER_SERVER_LINK_REVISION_FILE = "d7a4c2e8b5f1_server_peer_link.py"
# #1015's folded account name: an expression unique index on `lower(user.username)`, partial on
# `deleted_at IS NULL`, so two live case variants cannot both commit and a tombstoned name stays
# reusable. It adds no column, so the revision carries index DDL through `schema_migrations` rather than an ALTER.
FOLDED_NAME_REVISION = "c3e8a1f4b6d2"
FOLDED_NAME_REVISION_FILE = "c3e8a1f4b6d2_folded_username_index.py"
# The chain head, which every new revision has to move. It was stale here once — #502 landed
# `b7e2c4a9d135` without updating it and left this test red — so it is named from the revision file that
# is actually the head rather than from whichever ticket happened to add it last. #693 repeated #502's
# mistake exactly: `7710929f` added `c7d3a5f1e9b4` and left this pin where it was, which reddened this
# test in the **quick** set, which is the least painful place for that particular mistake to be found.
# #691's blacklist was written off `e6a2b4c8d173` while `f3b6d8a2c4e1` and `b4e7d2a9c6f1` landed on
# devnext, so the merge re-parents it onto the stream lever — the fork this pin exists to catch, resolved
# by moving the branch's revision rather than by forking the chain.
SETTINGS_EPOCH_REVISION = "a7d3e5b8c2f4"
SETTINGS_EPOCH_REVISION_FILE = "a7d3e5b8c2f4_settings_epoch.py"
# #1230's deployment-wide notification channels extended the chain off the settings epoch and did not
# move this pin — the same omission the note above records for #502 and #693 (#1238).
DEPLOYMENT_CHANNELS_REVISION = "b8d2f4a6c9e1"
# #1199's peer tenant link: the nullable `peer.tenant_user_id` the federation-key mint anchors, with
# its index. Off the deployment-channels head, and it moves the pin here.
PEER_TENANT_USER_REVISION = "d3f8a1c6e9b2"
PEER_TENANT_USER_REVISION_FILE = "d3f8a1c6e9b2_peer_tenant_user.py"
# #1176 stage 3's fleet queue rows (#1219's ruled option 1): `queueentry` carries waiting waiters as
# rows with the B1 ordering columns, `slotreserve` the per-worker shares of the fleet cap. Dormant
# behind #985's guard until the guard-lift ticket; it moves the pin here.
FLEET_QUEUE_REVISION = "e4a9c2f7b1d6"
FLEET_QUEUE_REVISION_FILE = "e4a9c2f7b1d6_fleet_queue_rows.py"
HEAD_REVISION = FLEET_QUEUE_REVISION


def _login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed_gate_rows() -> dict[str, str]:
    """Three rows under one dedicated key: no gate (`NULL`), resident (`0`), and a real load window.

    The three share every other timing column, so the only difference between the rendered rows is the
    load window itself — the pair the ticket says must stay distinguishable, plus a seconds-scale value
    of the kind B13 measured on `2080ti`.
    """
    tag = uuid.uuid4().hex[:10]
    models_by_gate = {
        "none": f"gate-none-{tag}",
        "zero": f"gate-zero-{tag}",
        "load": f"gate-load-{tag}",
    }

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:
                # A file that seeds before app startup must create the bootstrap admin itself
                # (see test_admin_number_format): startup skips it once any user exists.
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            else:
                await session.refresh(admin)
            key = ClientKey(
                user_id=admin.id, name=f"gate-key-{tag}",
                key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-gate",
            )
            session.add(key)
            await session.commit()
            await session.refresh(key)
            common = {
                "user_id": admin.id, "key_id": key.id, "status": 200,
                "latency_ms": 222, "ttft_ms": 11, "queue_wait_ms": 5,
            }
            for gate in ("none", "zero", "load"):
                session.add(RequestLog(
                    ts=utcnow(), model_requested=models_by_gate[gate],
                    model_resolved=models_by_gate[gate],
                    prompt_tokens=1, completion_tokens=1,
                    warm_gate_ms=None if gate == "none" else (0 if gate == "zero" else 4212),
                    **common,
                ))
            await session.commit()

    asyncio.run(_go())
    return models_by_gate


def _timing_cells(html: str, model: str, gate_cell: str) -> bool:
    """True when the row for `model` shows queue wait 5, the given load cell, then TTFT 11.

    Scoping to the row keeps the assertion independent of anything else the shared test log holds, and
    naming the three cells in order is what proves the columns are consecutive rather than overlapping.
    The search starts at the request-log table: #764's Model dropdown lists every model in the window
    as an `<option>` before the table does, so scanning the whole page would read a dropdown entry.
    """
    row = html[html.index(model, html.index('class="data request-log"')):]
    return re.search(rf"<td>5</td>\s*<td>{re.escape(gate_cell)}</td>\s*<td>11</td>", row) is not None


# --------------------------------------------------------------------------- schema
def test_the_ledger_column_is_nullable_with_no_default():
    """Existing rows must mean "no gate ran", never a 0 nobody earned (#66)."""
    column = models.RequestLog.__table__.columns["warm_gate_ms"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


def test_the_migration_is_the_single_head_of_the_chain():
    """The new revision extends the chain rather than forking it.

    Read straight off the revision files: a second head would make `alembic upgrade head` refuse to pick
    a branch, which is exactly what two migrations written off the same head produces.
    """
    revisions: dict[str, str | None] = {}
    for name in sorted(os.listdir(VERSIONS_DIR)):
        if not name.endswith(".py"):
            continue
        source = pathlib.Path(VERSIONS_DIR, name).read_text(encoding="utf-8")
        revision = re.search(r"^revision = ['\"](.+?)['\"]", source, re.M)
        down = re.search(r"^down_revision = ['\"](.+?)['\"]", source, re.M)
        assert revision is not None, name
        revisions[revision.group(1)] = down.group(1) if down else None

    known = set(revisions)
    assert all(parent in known for parent in revisions.values() if parent), "a revision points off-chain"
    heads = [rev for rev in revisions if rev not in revisions.values()]
    assert heads == [HEAD_REVISION], f"expected one head, got {heads}"
    assert revisions[GATE_REVISION] == PREVIOUS_HEAD
    assert revisions[AUTH_SOURCE_REVISION] == GATE_REVISION, "#208 did not extend #211's revision"
    assert revisions[GAP_REVISION] == AUTH_SOURCE_REVISION, "#234 did not extend #208's revision"
    assert revisions[SESSION_REVISION] == GAP_REVISION, "#276 did not extend #234's revision"
    assert revisions[REVOCATION_REVISION] == SESSION_REVISION, "#288 did not extend #276's revision"
    assert revisions[TRANSPORT_REVISION] == REVOCATION_REVISION, "#284 did not extend #288's revision"
    assert revisions[EDIT_SOURCE_REVISION] == TRANSPORT_REVISION, "#285 did not extend #284's revision"
    assert revisions[INFERENCE_REVISION] == EDIT_SOURCE_REVISION, "#255 did not extend #285's revision"
    assert revisions[ACCOUNT_KIND_REVISION] == INFERENCE_REVISION, \
        "#292 did not extend #255's revision"
    assert revisions[GUARD_REVISION] == ACCOUNT_KIND_REVISION, \
        "#277 did not extend #292's revision"
    assert revisions[ROUTE_MATRIX_REVISION] == GUARD_REVISION, \
        "#197 did not extend #277's revision"
    assert revisions[DELETION_VAULT_REVISION] == ROUTE_MATRIX_REVISION, \
        "#293 did not extend #197's revision"
    assert revisions[ROUTE_VERDICT_REVISION] == DELETION_VAULT_REVISION, \
        "#332 did not extend #293's revision"
    assert revisions[GUARD_REASON_REVISION] == ROUTE_VERDICT_REVISION, \
        "#289 did not extend #332's revision"
    assert revisions[ADMISSION_NOTE_REVISION] == GUARD_REASON_REVISION, \
        "#341 did not extend #289's revision"
    assert revisions[PIN_FLIP_REVISION] == ADMISSION_NOTE_REVISION, \
        "#352 did not extend #341's revision"
    assert revisions[USER_LOCALE_REVISION] == PIN_FLIP_REVISION, \
        "#353 did not extend #352's revision"
    assert revisions[EVICTION_SHADOW_REVISION] == USER_LOCALE_REVISION, \
        "#344 did not extend #353's revision"
    assert revisions[SHARED_BACKLOG_REVISION] == EVICTION_SHADOW_REVISION, \
        "#315 did not extend #344's revision"
    assert revisions[STARTABILITY_REVISION] == SHARED_BACKLOG_REVISION, \
        "#397 did not extend #315's revision"
    assert revisions[BENCHMARK_REVISION] == STARTABILITY_REVISION, \
        "#413 did not extend #397's revision"
    assert revisions[LEASE_SHADOW_REVISION] == BENCHMARK_REVISION, \
        "#381 did not extend #413's revision"
    assert revisions[RESIDENCY_ENFORCE_REVISION] == LEASE_SHADOW_REVISION, \
        "#439 did not extend #381's revision"
    assert revisions[KEY_WAITING_BOUND_REVISION] == RESIDENCY_ENFORCE_REVISION, \
        "#342 did not extend #439's revision"
    assert revisions[CHAIN_SHADOW_REVISION] == KEY_WAITING_BOUND_REVISION, \
        "#355 did not extend #342's revision"
    assert revisions[ERROR_WINDOW_REVISION] == CHAIN_SHADOW_REVISION, \
        "#491 did not extend #355's revision"
    assert revisions[WARM_WAIT_REVISION] == ERROR_WINDOW_REVISION, \
        "#475 did not extend #491's revision"
    assert revisions[PARENT_EVIDENCE_REVISION] == WARM_WAIT_REVISION, \
        "#514 did not extend #475's revision"
    assert revisions[CHAIN_REHOME_REVISION] == PARENT_EVIDENCE_REVISION, \
        "#355's re-home columns did not extend #514's revision"
    assert revisions[DISPLACEMENT_REVISION] == CHAIN_REHOME_REVISION, \
        "#513's displacement columns did not extend #355's revision"
    assert revisions[HOLD_BOUND_REVISION] == DISPLACEMENT_REVISION, \
        "#446's residency bound columns did not extend #513's revision"
    assert revisions[MODEL_PROVENANCE_REVISION] == HOLD_BOUND_REVISION, \
        "#523's provenance column did not extend #446's revision"
    assert revisions[RESIDENCY_ASKED_REVISION] == MODEL_PROVENANCE_REVISION, \
        "#532's residency attribution columns did not extend #523's revision"
    assert revisions[QUEUE_FULL_HOP_REVISION] == RESIDENCY_ASKED_REVISION, \
        "#609's hop column did not extend #532's revision"
    # Named even though nothing between #609 and here is checked: this is the assertion that catches a
    # new revision written off a head that was already superseded, which is the fork this test exists for.
    assert revisions[CALLER_OWNED_ASKED_REVISION] == LEADERBOARD_OPT_OUT_REVISION, \
        "#765's caller-ownership column did not extend #645's revision"
    assert revisions[QUEUE_BOUND_REVISION] == DAY_SUMMARY_REVISION, \
        "#642's refusal-bound column did not extend #716's revision"
    assert revisions[MIN_REPLIES_NAME_REVISION] == FLIP_OUTRANKING_REVISION, \
        "#668's row rename did not extend #673's revision"
    assert revisions[RELAY_TARGET_REVISION] == QUEUE_BOUND_REVISION, \
        "#752's route-level target column did not extend #642's revision"
    assert revisions[STREAM_LEVER_REVISION] == RELAY_TARGET_REVISION, \
        "#434's per-server stream lever did not extend #752's revision"
    assert revisions[BLACKLIST_REVISION] == STREAM_LEVER_REVISION, \
        "#691's routing blacklist did not extend #434's revision (re-parented onto the stream lever " \
        "by the devnext merge; it was written off #642's)"
    assert revisions[CACHE_EPOCH_REVISION] == BLACKLIST_REVISION, \
        "#839's shared admission epoch did not extend #691's revision"
    assert revisions[FLIP_OUTRANKING_REVISION] == CACHE_EPOCH_REVISION, \
        "#673's outranking column did not extend #839's revision"
    assert revisions[SHARE_WINDOWS_REVISION] == MIN_REPLIES_NAME_REVISION, \
        "#693's sharing-schedule column did not extend #668's revision"
    assert revisions[PIN_CONVERSATION_KEY_REVISION] == SHARE_WINDOWS_REVISION, \
        "#868's conversation-keyed pin table did not extend #693's revision"
    assert revisions[SPLIT_WAIT_REVISION] == PIN_CONVERSATION_KEY_REVISION, \
        "#532's split wait and shadow machine columns did not extend #868's revision"
    assert revisions[NOTIFY_CHANNEL_REVISION] == SPLIT_WAIT_REVISION, \
        "#683's per-account notification channels did not extend #532's revision"
    # #1015 is the head, and its parent is #992's, not the revision that was head when the branch was
    # written: this migration first declared `b6d1f3a9c2e4` beside #992's, which forked the chain and
    # made the instance refuse to start (#1015's review).
    assert revisions[FOLDED_NAME_REVISION] == ENGINE_PUBLIC_REVISION, \
        "#1015's folded name index did not extend #992's revision"
    assert revisions[PREFERRED_ORDER_REVISION] == FOLDED_NAME_REVISION, \
        "#988's preferred_order migration did not extend #1015's folded-name index"
    assert revisions[DECLARED_CONTEXT_REVISION] == PREFERRED_ORDER_REVISION, \
        "#1071's declared_context_length migration did not extend #988's migration"
    assert revisions[ROUTER_GATE_REVISION] == DECLARED_CONTEXT_REVISION, \
        "#1102's router gate estimate columns did not extend #1071's declared_context_length migration"
    assert revisions[WORKER_COORDINATION_REVISION] == ROUTER_GATE_REVISION, \
        "#1176's worker registry did not extend #1102's gate-estimate columns"
    assert revisions[PEERING_REVISION] == WORKER_COORDINATION_REVISION, \
        "#1177's instance identity did not extend #1176's worker registry"
    assert revisions[HANDSHAKE_COLUMNS_REVISION] == PEERING_REVISION, \
        "#1177 part 2's handshake columns did not extend #1177's peer registry"
    assert revisions[PEER_SERVER_LINK_REVISION] == HANDSHAKE_COLUMNS_REVISION, \
        "#1177 part 3's peer marker did not extend part 2's handshake columns"


def test_a_database_written_before_the_column_upgrades_to_rows_that_read_null(tmp_path):
    """Round-trip on the migration's own operation: a `requestlog` without the column.

    The migration is a batch ALTER (`docs/development.md`), so applying it to a schema that predates
    #211 is the case that matters — an old row must come back as absent, never as a 0 the engine never
    earned, and a new row must be able to store a meaningful 0.
    """
    spec = importlib.util.spec_from_file_location(
        "warm_gate_migration", os.path.join(VERSIONS_DIR, GATE_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("queue_wait_ms", Integer, nullable=True),
        Column("latency_ms", Integer, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200))

    with engine.connect() as conn:
        # The revision's own `upgrade()`, run against the pre-#211 table. `batch_alter_table` is what
        # SQLite needs to add a column at all, so this exercises the migration body, not a hand-written
        # ALTER.
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        gate = [c for c in inspect(conn).get_columns("requestlog") if c["name"] == "warm_gate_ms"]
        assert gate and gate[0]["nullable"] is True, "the column is missing or NOT NULL"
        assert conn.execute(sa.text(
            "SELECT warm_gate_ms FROM requestlog WHERE id = 1"
        )).scalar() is None, "a pre-#211 row read back as a number"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, warm_gate_ms)"
            " VALUES (2, 'new/row', 200, 0)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT warm_gate_ms FROM requestlog WHERE id = 2"
        )).scalar() == 0, "a resident model's 0 is not distinguishable from absent"
    engine.dispose()


# --------------------------------------------------------------------------- #446's two residency columns
def test_the_residency_bound_columns_are_nullable_with_no_default():
    """"Never asked" and "asked, and nobody else was waiting" are two different facts (#66).

    `residency_pair_waiters` is the column where the difference carries the whole verdict: `0` is the case
    the ruling says is *right* — the caller stood alone behind one owner, so the full slice applies — while
    NULL means residency never reached the contention question (nothing resident, a continuation, the
    resident below the floor, the global switch off). A default of `0` would read every non-residency row
    in the ledger as a fleet with no traffic waiting, which is the opposite of what the column is for.
    """
    for name in ("residency_wait_bound", "residency_pair_waiters"):
        column = models.RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, name


def test_a_database_written_before_the_residency_columns_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on #446's own operation: a `requestlog` with neither column.

    Same reason the #211 round trip above exists — the migration is a batch ALTER, so the case that matters
    is a schema that predates it: an old row must come back as absent rather than as a `0` waiters or an
    empty bound the engine never wrote, and a new row must be able to store the meaningful `0`.
    """
    spec = importlib.util.spec_from_file_location(
        "hold_bound_migration", os.path.join(VERSIONS_DIR, HOLD_BOUND_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'hold-ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("residency_wait_ms", Integer, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200,
                                            residency_wait_ms=4_500))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        for name in ("residency_wait_bound", "residency_pair_waiters"):
            assert name in columns, f"{name} missing after the migration"
            assert columns[name]["nullable"] is True, f"{name} is NOT NULL"
        row = conn.execute(sa.text(
            "SELECT residency_wait_bound, residency_pair_waiters FROM requestlog WHERE id = 1"
        )).one()
        assert row == (None, None), f"an older row read as an answer it never gave: {row}"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, residency_wait_bound,"
            " residency_pair_waiters) VALUES (2, 'new/row', 200, 'grace', 0)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT residency_wait_bound, residency_pair_waiters FROM requestlog WHERE id = 2"
        )).one() == ("grace", 0), "an uncontested pair's 0 is not distinguishable from absent"
    engine.dispose()


# --------------------------------------------------------------------------- #532's two attribution columns
def test_the_residency_attribution_columns_are_nullable_with_no_default():
    """"Never asked about any machine" and "asked about a machine that owes nothing" stay two facts (#66).

    The shape that decides whether these columns are readable at all is the pair, not either id on its own:
    a row with a residency wait and no `residency_asked_server_id` was written by a router that predates the
    record, and a row with a `residency_reask_server_id` was moved by SPEC-Q1's fleet award. A default of `0`
    would name a machine (id 0, no such server) on every row residency never consulted, which is the opposite
    of what the pair is for.

    The bare-id half is the other ruling these columns inherit: no foreign key, because the row has to outlive
    the machine it names — a hold priced against a box a later removal deletes must still say which box it
    was, exactly as `chain_rehome_server_id` and `flip_pinned_server_id` do (#206).
    """
    for name in ("residency_asked_server_id", "residency_reask_server_id"):
        column = models.RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, name
        assert not column.foreign_keys, f"{name} must stay a bare id, not a link a server removal maintains"


def test_a_database_written_before_the_attribution_columns_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on #532's own operation: a `requestlog` that has #446's columns but not these two.

    The old rows must come back as "no machine was recorded", not as machine 0, and a new row must be able to
    name the two machines separately — including the shape #532 exists to count, where the machine the hold was
    priced against is not the machine that served.
    """
    spec = importlib.util.spec_from_file_location(
        "residency_asked_migration", os.path.join(VERSIONS_DIR, RESIDENCY_ASKED_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'attribution-ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("server_id", Integer, nullable=True),
        Column("residency_wait_ms", Integer, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200,
                                            server_id=4, residency_wait_ms=2_700))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        for name in ("residency_asked_server_id", "residency_reask_server_id"):
            assert name in columns, f"{name} missing after the migration"
            assert columns[name]["nullable"] is True, f"{name} is NOT NULL"
        # No foreign key on either, checked the way a schema inspection reports them: the row has to keep
        # naming a machine that a later removal takes out of the table (#206).
        linked = {fk["constrained_columns"][0] for fk in inspect(engine).get_foreign_keys("requestlog")}
        assert not ({"residency_asked_server_id", "residency_reask_server_id"} & linked), \
            f"a residency attribution column gained a foreign key: {linked}"
        row = conn.execute(sa.text(
            "SELECT residency_asked_server_id, residency_reask_server_id FROM requestlog WHERE id = 1"
        )).one()
        assert row == (None, None), f"an older row read as a machine it never named: {row}"
        # The moved dispatch: parked and held at 9, served by 4, and both facts on the row.
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, server_id, residency_wait_ms,"
            " residency_asked_server_id, residency_reask_server_id)"
            " VALUES (2, 'moved/row', 200, 4, 3_100, 9, 4)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT residency_asked_server_id, residency_reask_server_id FROM requestlog WHERE id = 2"
        )).one() == (9, 4), "a hold priced against a box other than the serving one is not recorded as such"
    engine.dispose()


def test_the_split_wait_and_shadow_machine_columns_are_nullable_with_no_default():
    """Each ask's wait, and the shadow's machine, must keep "never happened" from "owed nothing" (#66).

    #532's Q1 ruling made `residency_wait_ms` the **first** ask's wait and added a second column for the
    second, so the pair is read the way the two machine ids were: `residency_reask_wait_ms` NULL means
    there was no second ask — every row that was not moved, and every row written before the split — and
    `0` means the granting box was asked and owed nothing. A default of `0` would put a free second ask on
    every row residency never consulted, which is the same mistake the ids above were written to avoid, one
    column over.

    `shadow_residency_server_id` follows the ids exactly: a bare integer, no foreign key, because the row
    has to outlive the machine the counterfactual was priced against (#206), and NULL because a deployment
    with the shadow switch off never asked the question (#66).
    """
    for name in ("residency_reask_wait_ms", "shadow_residency_server_id"):
        column = models.RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, (
            f"{name} defaults, which answers a question its rows were never asked")
        assert not column.foreign_keys, f"{name} must stay a bare id, not a link a server removal maintains"


def test_a_database_written_before_the_split_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on #532's build: a `requestlog` with the summed wait and the ids, but not the split.

    The half that matters is what an old row must *not* claim. Its `residency_wait_ms` may be the sum of
    two asks and may be one ask — the router that wrote it never said which — so the second term has to
    come back NULL, and a reader can tell a row whose second ask was free from a row whose second ask was
    never measured. A backfilled `0` here would report every pre-split move as having owed nothing twice.

    A new row must keep the three states apart on both columns at once, including the shape the split
    exists for: a wait paid to a box the request did not serve (`residency_wait_ms` non-NULL, its id not
    `server_id`) beside a granting box that asked and owed nothing (`0`, not NULL).
    """
    spec = importlib.util.spec_from_file_location(
        "residency_split_migration", os.path.join(VERSIONS_DIR, SPLIT_WAIT_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'split-ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("server_id", Integer, nullable=True),
        Column("residency_wait_ms", Integer, nullable=True),
        Column("residency_asked_server_id", Integer, nullable=True),
        Column("residency_reask_server_id", Integer, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/moved", status=200,
                                            server_id=4, residency_wait_ms=3_100,
                                            residency_asked_server_id=9, residency_reask_server_id=4))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        for name in ("residency_reask_wait_ms", "shadow_residency_server_id"):
            assert name in columns, f"{name} missing after the migration"
            assert columns[name]["nullable"] is True, f"{name} is NOT NULL"
        linked = {fk["constrained_columns"][0] for fk in inspect(engine).get_foreign_keys("requestlog")}
        assert not ({"residency_reask_wait_ms", "shadow_residency_server_id"} & linked), \
            f"a split column gained a foreign key: {linked}"
        row = conn.execute(sa.text(
            "SELECT residency_reask_wait_ms, shadow_residency_server_id FROM requestlog WHERE id = 1"
        )).one()
        assert row == (None, None), f"a pre-split row reads as an answer it never gave: {row}"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, server_id, residency_wait_ms,"
            " residency_asked_server_id, residency_reask_server_id, residency_reask_wait_ms,"
            " shadow_residency_server_id)"
            " VALUES (2, 'moved/row', 200, 4, 3_100, 9, 4, 0, 9)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT residency_reask_wait_ms, shadow_residency_server_id FROM requestlog WHERE id = 2"
        )).one() == (0, 9), (
            "a granting box that owed nothing, or a shadow priced against the parking box, is not storable"
        )
    engine.dispose()


def test_the_holder_relation_columns_are_nullable_booleans_with_no_default():
    """"Unknown holder" and "stranger holder" stay two facts (#66), so neither may default to False.

    #570's ruled 20 s cap applies to a *different* account's warm claim against the machine's owner — a
    share computed from `residency_holder_owns_asked`. Three of the four ways a row can have no value
    here are ordinary and none of them means "a stranger": nothing was resident, the resident was first
    recorded by a router that did not note accounts, and the caller was a keyless request under #208
    whose account does not exist. A default of `False` would fold all three into the capped population,
    and on any deployment older than #569 that would report *every* hold as a stranger's — the exact
    reading error #66 exists to prevent, in the column whose whole purpose is to stop a reading error.

    No foreign key is the other half, and it is inherited rather than chosen: these relate an account to
    a machine that is itself named by `residency_asked_server_id`, a bare id for the same #206 reason —
    the row outlives both.
    """
    for name in ("residency_holder_same_account", "residency_holder_owns_asked"):
        column = models.RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, (
            f"{name} defaults, which invents a holder relation on every row residency never answered")
        assert not column.foreign_keys, f"{name} must stay a relation, not a link to maintain"


def test_a_database_written_before_the_holder_relation_columns_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on #569's own operation: a `requestlog` with #532's machine ids but not these two.

    The old rows must come back as "nobody recorded who held the pair" rather than as a stranger — which
    is the reading #570's cap would be sized from, and a `False` leaking through here would make the
    capped population the whole of it on any window spanning the upgrade. A new row must be able to hold
    each of the three states the two columns can genuinely disagree about, including the one the cap
    targets: another account's claim against the box's owner, and the machine's own claim on itself,
    which the ruled cap must leave alone.
    """
    spec = importlib.util.spec_from_file_location(
        "holder_relation_migration", os.path.join(VERSIONS_DIR, HOLDER_RELATION_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'holder-relation-ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("server_id", Integer, nullable=True),
        Column("residency_wait_ms", Integer, nullable=True),
        Column("residency_asked_server_id", Integer, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200,
                                            server_id=4, residency_wait_ms=2_700,
                                            residency_asked_server_id=4))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        for name in ("residency_holder_same_account", "residency_holder_owns_asked"):
            assert name in columns, f"{name} missing after the migration"
            assert columns[name]["nullable"] is True, f"{name} is NOT NULL"
        linked = {fk["constrained_columns"][0] for fk in inspect(engine).get_foreign_keys("requestlog")}
        assert not ({"residency_holder_same_account", "residency_holder_owns_asked"} & linked), \
            f"a holder relation column gained a foreign key: {linked}"
        # The pre-#569 row: both NULL, which is "not recorded", never "a stranger".
        assert conn.execute(sa.text(
            "SELECT residency_holder_same_account, residency_holder_owns_asked FROM requestlog WHERE id = 1"
        )).one() == (None, None), "an older row read as a holder relation it never recorded"
        # Three states the cap reads differently: a stranger's claim on the owner's box (the capped
        # population), the owner's own claim (left alone), and a caller waiting behind its own other
        # conversation on a machine somebody else owns (also not capped).
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, server_id, residency_wait_ms,"
            " residency_asked_server_id, residency_holder_same_account, residency_holder_owns_asked)"
            " VALUES (2, 'stranger/holds', 200, 4, 3_100, 4, 0, 0),"
            " (3, 'owner/holds', 200, 4, 1_200, 4, 0, 1),"
            " (4, 'own/other/turn', 200, 7, 900, 7, 1, 0)"
        ))
        conn.commit()
        rows = conn.execute(sa.text(
            "SELECT residency_holder_same_account, residency_holder_owns_asked FROM requestlog"
            " WHERE id IN (2, 3, 4) ORDER BY id"
        )).all()
        assert [tuple(int(v) for v in r) for r in rows] == [(0, 0), (0, 1), (1, 0)], (
            f"the holder relations did not round trip: {rows}")
    engine.dispose()


def test_the_caller_ownership_column_round_trips_on_a_database_that_predates_it(tmp_path):
    """#765's column on a `requestlog` that already has #569's two holder relations.

    Three readings matter and all three are about NULL, not about True/False. A row written before this
    revision must come back as "not recorded" — the population is then unclassifiable for that row, which
    is a different statement from "the caller was not the owner", and collapsing the two is what would
    make a historical window report every hold as a stranger's (#66). The column must be able to say each
    of the three states on a new row, including the pair that used to be indistinguishable: the same two
    holder relations, one row where the caller owns the box (the capped population) and one where it does
    not (a stranger behind a stranger, which #570 leaves alone).

    No foreign key is checked because none is wanted: the relation is to a machine id that is itself a
    bare `residency_asked_server_id`, and #206 keeps both out of the way of a server removal.
    """
    spec = importlib.util.spec_from_file_location(
        "caller_ownership_migration", os.path.join(VERSIONS_DIR, CALLER_OWNED_ASKED_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'caller-ownership-ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("server_id", Integer, nullable=True),
        Column("residency_wait_ms", Integer, nullable=True),
        Column("residency_asked_server_id", Integer, nullable=True),
        Column("residency_holder_same_account", Boolean, nullable=True),
        Column("residency_holder_owns_asked", Boolean, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(
            id=1, model_requested="old/row", status=200, server_id=4, residency_wait_ms=4_100,
            residency_asked_server_id=4, residency_holder_same_account=False,
            residency_holder_owns_asked=False))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        assert "residency_caller_owns_asked" in columns, "the column is missing after the migration"
        assert columns["residency_caller_owns_asked"]["nullable"] is True
        declared = models.RequestLog.__table__.columns["residency_caller_owns_asked"]
        assert declared.default is None and declared.server_default is None, (
            "the model defaults, which invents a caller relation on every row residency never answered")
        linked = {fk["constrained_columns"][0] for fk in inspect(engine).get_foreign_keys("requestlog")}
        assert "residency_caller_owns_asked" not in linked, \
            "a relation column gained a foreign key to maintain"
        # A pre-revision row: NULL, which is "this build did not record whose box it was", never False.
        assert conn.execute(sa.text(
            "SELECT residency_caller_owns_asked FROM requestlog WHERE id = 1"
        )).one() == (None,), "an older row reads as a caller relation it never recorded"
        # The two rows that used to be identical: same wait, same box, same two holder relations, and
        # only the caller's own relation tells the capped population from the one #570 leaves alone.
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, server_id, residency_wait_ms,"
            " residency_asked_server_id, residency_holder_same_account,"
            " residency_holder_owns_asked, residency_caller_owns_asked)"
            " VALUES (2, 'capped/population', 200, 4, 20_000, 4, 0, 0, 1),"
            " (3, 'look/alike', 200, 4, 20_000, 4, 0, 0, 0)"
        ))
        conn.commit()
        rows = conn.execute(sa.text(
            "SELECT residency_holder_same_account, residency_holder_owns_asked,"
            " residency_caller_owns_asked FROM requestlog WHERE id IN (2, 3) ORDER BY id"
        )).all()
        assert [tuple(int(v) for v in r) for r in rows] == [(0, 0, 1), (0, 0, 0)], (
            f"the three relations did not round trip: {rows}")
    engine.dispose()


def test_the_migration_downgrade_leaves_the_other_two_relations_alone(tmp_path):
    """Rolling #765 back removes one column and keeps #569's pair, with their values.

    A downgrade is run on a live database, and the thing an operator notices afterwards is whether the
    residency read still works at all. Dropping the cap's third relation has to leave the two holder
    relations exactly as they were, rather than rebuilding the table and quietly nulling them.
    """
    spec = importlib.util.spec_from_file_location(
        "caller_ownership_migration_down", os.path.join(VERSIONS_DIR, CALLER_OWNED_ASKED_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'caller-ownership-down.db'}"))
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE requestlog (id INTEGER PRIMARY KEY, model_requested TEXT NOT NULL,"
            " status INTEGER NOT NULL, residency_holder_same_account BOOLEAN,"
            " residency_holder_owns_asked BOOLEAN, residency_caller_owns_asked BOOLEAN)"
        ))
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, residency_holder_same_account,"
            " residency_holder_owns_asked, residency_caller_owns_asked)"
            " VALUES (1, 'kept', 200, 0, 1, 1)"
        ))
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"] for c in inspect(conn).get_columns("requestlog")}
        assert "residency_caller_owns_asked" not in columns
        assert {"residency_holder_same_account", "residency_holder_owns_asked"} <= columns
        assert conn.execute(sa.text(
            "SELECT residency_holder_same_account, residency_holder_owns_asked FROM requestlog"
            " WHERE id = 1"
        )).one() == (0, 1), "the downgrade disturbed #569's relations"
    engine.dispose()

def test_the_opt_out_column_round_trips_on_a_database_that_predates_it(tmp_path):
    """#645's column on a `user` table that has never heard of it.

    The migration adds one nullable-with-a-default boolean, and the failure worth pinning is not the
    add — it is the **default on the rows already there**. An account created before this column
    existed has to come back as *visible*, because the alternative is that upgrading the router
    silently opts every existing account out of a board they never asked to be on, and the reverse
    reading would make the column's default a matter of migration order rather than of intent. The
    downgrade has to give the column back too, or a rollback leaves a database the next upgrade
    refuses to migrate.
    """
    spec = importlib.util.spec_from_file_location(
        "leaderboard_opt_out_migration", os.path.join(VERSIONS_DIR, LEADERBOARD_OPT_OUT_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'opt-out.db'}"))
    legacy = Table(
        "user", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("username", String, nullable=False),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        # Two accounts that existed before the column: one that will opt out afterwards, one that
        # never will. Both must read as visible immediately after the upgrade.
        conn.execute(legacy.insert().values(id=1, username="already-here"))
        conn.execute(legacy.insert().values(id=2, username="another"))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("user")}
        assert "hide_from_leaderboard" in columns, "the column is missing after the migration"
        # NOT NULL with a server default, not a nullable boolean: a NULL here would be a third state
        # the boards' `IS TRUE` filter reads as "not opted out", which happens to be right but for the
        # wrong reason, and it would let a partial write leave an account's visibility undecided.
        assert columns["hide_from_leaderboard"]["nullable"] is False, \
            "the column is nullable, so an account's visibility could be undecided"
        rows = conn.execute(sa.text(
            "SELECT username, hide_from_leaderboard FROM user ORDER BY id"
        )).all()
        assert [tuple(r) for r in rows] == [("already-here", 0), ("another", 0)], (
            f"an account that predates the column did not come back visible: {rows}")
        # And it round trips down and back up: the rollback removes the column, the upgrade adds it
        # again, and the accounts are still both here and still both visible.
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert "hide_from_leaderboard" not in {
            c["name"] for c in inspect(conn).get_columns("user")
        }, "the downgrade left the column behind"
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        rows = conn.execute(sa.text(
            "SELECT username, hide_from_leaderboard FROM user ORDER BY id"
        )).all()
        assert [tuple(r) for r in rows] == [("already-here", 0), ("another", 0)], (
            f"the column did not survive a round trip: {rows}")
    engine.dispose()


# --------------------------------------------------------------------------- the surfaces that read it
def _seed_hold_rows() -> dict[str, str]:
    """Three rows under one dedicated key, in the three shapes #446 could not tell apart before it.

    * **never asked** (`NULL` on both): residency did not evaluate this arrival, so there was no wait to
      bound and nobody to count;
    * **alone** (`0` waiters, `grace`): the caller waited behind one owner that had nobody else asking, so
      the full slice applied and the wait was the think-gap — the mechanism working;
    * **contended** (3 waiters, `hold-cap`): the same pair with a line behind the caller, and the wait ran
      to the ceiling — which on the old ledger is the same number and the same nothing-written as a hold
      nobody was starved by.

    The three share every other timing column so the only differences between the rendered rows are the
    two new ones.

    Since #532 each row also names the machine its residency verdicts are about, because that is the fact
    `residency_wait_ms` could not carry: the `alone` row is the ordinary shape, held at the box its own
    candidate walk chose, and the `contended` row is the shape #532 was opened to count — held at one box and
    then granted a slot by another, so the machine its seconds were spent predicting is not the machine that
    served it. The `unasked` row names neither. The ids are literals rather than real `server` rows on purpose:
    the ledger keeps a bare id precisely so a row can outlive and still name a machine that is no longer in the
    table (#206).
    """
    tag = uuid.uuid4().hex[:10]
    models_by_shape = {
        "unasked": f"hold-unasked-{tag}",
        "alone": f"hold-alone-{tag}",
        "contended": f"hold-contended-{tag}",
    }
    shapes = {
        "unasked": (None, None, None, None),
        "alone": (63_000, "grace", 0, None),
        # The moved dispatch waits twice, so its two terms arrive separately: 300 s priced against the
        # parking box, 40 s more against the granting box (#532's Q1 ruling).
        "contended": (300_000, "hold-cap", 3, 40_000),
    }
    # (asked, re-asked): the two machines this row's residency answers describe.
    machines = {
        "unasked": (None, None),
        "alone": (41_001, None),
        "contended": (41_001, 41_002),
    }

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            else:
                await session.refresh(admin)
            key = ClientKey(
                user_id=admin.id, name=f"hold-key-{tag}",
                key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-hold",
            )
            session.add(key)
            await session.commit()
            await session.refresh(key)
            common = {
                "user_id": admin.id, "key_id": key.id, "status": 200,
                "latency_ms": 222, "ttft_ms": 11, "queue_wait_ms": 5,
            }
            for shape, (wait_ms, bound, waiters, reask_wait_ms) in shapes.items():
                asked, reasked = machines[shape]
                session.add(RequestLog(
                    ts=utcnow(), model_requested=models_by_shape[shape],
                    model_resolved=models_by_shape[shape],
                    prompt_tokens=1, completion_tokens=1,
                    residency_wait_ms=wait_ms, residency_wait_bound=bound,
                    residency_pair_waiters=waiters,
                    residency_reask_wait_ms=reask_wait_ms,
                    residency_asked_server_id=asked, residency_reask_server_id=reasked,
                    **common,
                ))
            await session.commit()

    asyncio.run(_go())
    return models_by_shape


def test_the_request_page_shows_no_gate_and_a_resident_model_differently():
    rows = _seed_gate_rows()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/requests?window=1").text

    assert "Load wait (ms)" in page
    # The header explains the column, because the number is meaningless without the slot-held rule.
    assert "milliseconds between getting a slot and dispatching" in page
    assert _timing_cells(page, rows["none"], "—"), "NULL renders as a number instead of a dash"
    assert _timing_cells(page, rows["zero"], "0"), "a resident model lost its 0"
    assert _timing_cells(page, rows["load"], "4,212"), "the load window is not on the row"
    assert not _timing_cells(page, rows["none"], "0"), "absent and zero collapse into each other"


def test_the_analytics_api_carries_the_window_on_every_row():
    rows = _seed_gate_rows()
    with TestClient(app) as c:
        _login(c)
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    by_model = {row["model"]: row for row in payload}
    assert set(rows.values()) <= set(by_model), "a seeded row is missing from the listing"
    assert by_model[rows["none"]]["warm_gate_ms"] is None
    assert by_model[rows["zero"]]["warm_gate_ms"] == 0
    assert by_model[rows["load"]]["warm_gate_ms"] == 4212
    # The three windows the ticket made additive are all present on the same row.
    row = by_model[rows["load"]]
    assert (row["queue_wait_ms"], row["latency_ms"]) == (5, 222)


def test_the_requests_listing_keeps_which_bound_ran_apart_from_who_was_waiting():
    """#446's live check is read from this endpoint, so a `0` that arrives as absent is a false pass.

    `scripts/queue_guard.py`'s SPEC-H1 check splits cap-length holds by the waiter count: waiters present
    means the residency rule held a queue off longer than the ruling allows, waiters absent means it
    defended a warm prefix from one patient caller, which is what the mechanism is for. Both readings come
    from these two fields on this listing, so the shape that matters is the one between `alone` and
    `contended` — same ceiling, same wait, different verdict — and the shape that must not collapse is `0`
    against NULL, because a listing that turned "nobody waiting" into "nothing recorded" would let a
    contested fleet report the guard's *nodata* answer instead of its gap answer.
    """
    rows = _seed_hold_rows()
    with TestClient(app) as c:
        _login(c)
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    by_model = {row["model"]: row for row in payload}
    assert set(rows.values()) <= set(by_model), "a seeded hold row is missing from the listing"
    assert (by_model[rows["unasked"]]["residency_wait_bound"],
            by_model[rows["unasked"]]["residency_pair_waiters"]) == (None, None)
    assert (by_model[rows["alone"]]["residency_wait_bound"],
            by_model[rows["alone"]]["residency_pair_waiters"]) == ("grace", 0)
    assert (by_model[rows["contended"]]["residency_wait_bound"],
            by_model[rows["contended"]]["residency_pair_waiters"]) == ("hold-cap", 3)
    # The number the ruling is read against is the caller's own ceiling, so the wait has to ride along:
    # `residency_wait_ms` is what a cap-length hold looks like in the ledger, and `residency_pair_waiters`
    # is what says whether anyone was made to wait it. And the two new fields cannot disagree with it — a
    # bound is recorded exactly where a wait was imposed, which is why the unasked row carries neither.
    assert by_model[rows["unasked"]]["residency_wait_ms"] is None
    assert (by_model[rows["alone"]]["residency_wait_ms"],
            by_model[rows["contended"]]["residency_wait_ms"]) == (63_000, 300_000)


def test_the_requests_listing_names_the_machine_each_residency_hold_was_priced_against():
    """#532's record has to survive the read, or the guard cannot count it.

    `scripts/queue_guard.py`'s SPEC-H4 live check is a window scan over these fields, so the shape that matters
    is the difference between the two attributed rows: `alone` names one machine and no second ask, `contended`
    names the box its wait was priced against *and* the box that granted the slot. The pair is the whole point —
    a wait with no machine on the row is exactly the reading #531 left open, and a listing that dropped the ids
    would leave that gap countable only from log lines.
    """
    rows = _seed_hold_rows()
    with TestClient(app) as c:
        _login(c)
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    by_model = {row["model"]: row for row in payload}
    assert (by_model[rows["unasked"]]["residency_asked_server_id"],
            by_model[rows["unasked"]]["residency_reask_server_id"]) == (None, None), (
        "a row residency never consulted arrived naming a machine it was never asked about"
    )
    assert (by_model[rows["alone"]]["residency_asked_server_id"],
            by_model[rows["alone"]]["residency_reask_server_id"]) == (41_001, None), (
        "the ordinary shape lost its machine, or invented a second ask it never made"
    )
    moved = by_model[rows["contended"]]
    assert (moved["residency_asked_server_id"], moved["residency_reask_server_id"]) == (41_001, 41_002), (
        "the moved dispatch lost the pair #532 exists to record"
    )
    assert moved["residency_asked_server_id"] != moved["residency_reask_server_id"], (
        "the two asks collapsed onto one machine, so a hold priced against a box the request did not serve "
        "is not distinguishable from one that defended the box it served on"
    )


def test_the_requests_listing_keeps_each_residency_ask_in_its_own_column():
    """#532's Q1 ruling is only measurable if the read keeps the two terms apart.

    The wait column is now the **first** ask's, so a listing that added the second term back in — or dropped
    it — would put the reader back exactly where #531's summed column left them: 340 s on a moved row, and
    no way to say how much of it defended the box that served. `alone` is the control: one ask, so its
    second term stays NULL rather than becoming a free 0.
    """
    rows = _seed_hold_rows()
    with TestClient(app) as c:
        _login(c)
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    by_model = {row["model"]: row for row in payload}
    assert (by_model[rows["unasked"]]["residency_wait_ms"],
            by_model[rows["unasked"]]["residency_reask_wait_ms"]) == (None, None), (
        "a row residency never consulted answers both asks as though they happened"
    )
    assert (by_model[rows["alone"]]["residency_wait_ms"],
            by_model[rows["alone"]]["residency_reask_wait_ms"]) == (63_000, None), (
        "a row with one ask invented a second term, or lost the one it had"
    )
    moved = by_model[rows["contended"]]
    assert (moved["residency_wait_ms"], moved["residency_reask_wait_ms"]) == (300_000, 40_000), (
        "the two asks are not separable on the read, which is the summing this ruling reversed"
    )
    # The waste #532 asked to be able to count: the first term, on a row whose first id is not `server_id`,
    # is seconds spent defending a machine this request never entered. It has to be readable on its own.
    assert moved["residency_asked_server_id"] != moved["server_id"], (
        "the moved dispatch stopped being the moved dispatch, so its first term is no longer the waste"
    )


def test_the_listing_withholds_a_strangers_residency_machines_and_keeps_the_wait():
    """Which box a stranger's conversation was defending is that account's map, not the machine owner's (#206).

    The viewer here is the owner of the box the traffic ran on, not an admin: an admin audits the whole ledger,
    while an operator sees a stranger's load on their own machine — the waits, the bound, the machine that
    served — and nothing of that stranger's routing map. `residency_asked_server_id` and
    `residency_reask_server_id` name machines the viewer has no claim on, so they are withheld exactly as
    `flip_pinned_server_id` and `chain_rehome_server_id` are.
    """
    tag = uuid.uuid4().hex[:10]

    async def _seed_foreign_rows() -> dict[str, object]:
        async with get_session_factory()() as s:
            owner = User(username=f"hold-owner-{tag}", password_hash=hash_password("holdpass123"),
                         is_admin=False, is_active=True)
            theirs = User(username=f"hold-stranger-{tag}", password_hash=hash_password("holdpass123"),
                          is_admin=False, is_active=True)
            s.add_all([owner, theirs])
            await s.commit()
            await s.refresh(owner)
            await s.refresh(theirs)
            machine = Server(owner_id=owner.id, name=f"hold-owned-{tag}",
                             connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:59995")
            s.add(machine)
            await s.commit()
            await s.refresh(machine)
            common = {
                "server_id": machine.id, "status": 200, "latency_ms": 300, "queue_wait_ms": 800,
                "residency_wait_ms": 1_400, "residency_wait_bound": "grace", "residency_pair_waiters": 0,
                "residency_asked_server_id": machine.id, "residency_reask_server_id": machine.id,
                # #532's Q2 column: the machine the residency *shadow* priced. Same disclosure class as the
                # two ids above — a box in the caller's routing map — so it rides the same rule here.
                "shadow_residency_server_id": machine.id,
            }
            s.add(RequestLog(ts=utcnow(), user_id=owner.id, model_requested=f"hold-mine-{tag}", **common))
            s.add(RequestLog(ts=utcnow(), user_id=theirs.id, model_requested=f"hold-foreign-{tag}", **common))
            await s.commit()
            return {"owner_name": owner.username, "machine_id": machine.id,
                    "stranger_name": theirs.username}

    seed = asyncio.run(_seed_foreign_rows())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], "holdpass123")
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    by_model = {row["model"]: row for row in payload}
    assert {f"hold-mine-{tag}", f"hold-foreign-{tag}"} <= set(by_model), \
        "the box owner could not see the traffic that ran on their own machine"
    # The owner's own held row on their own box: both ids, because it is their map.
    mine = by_model[f"hold-mine-{tag}"]
    assert mine["masked"] is False
    assert (mine["residency_asked_server_id"], mine["residency_reask_server_id"]) == (
        seed["machine_id"], seed["machine_id"],
    )
    assert mine["shadow_residency_server_id"] == seed["machine_id"], (
        "the machine the caller's own residency shadow was priced against was withheld from them"
    )
    # Another account's row on the same box: the wait and its bound describe this router's own admission
    # decision on the machine the viewer owns, so they stay; the machines that decision was about do not.
    foreign = by_model[f"hold-foreign-{tag}"]
    assert foreign["masked"] is True and foreign["username"] != seed["stranger_name"]
    assert foreign["server_id"] == seed["machine_id"], "the viewer lost their own machine"
    assert (foreign["residency_wait_ms"], foreign["residency_wait_bound"]) == (1_400, "grace")
    assert foreign["residency_asked_server_id"] is None, "a stranger's residency machine was published"
    assert foreign["residency_reask_server_id"] is None, "a stranger's residency machine was published"
    assert foreign["shadow_residency_server_id"] is None, (
        "a stranger's residency shadow machine was published, which names the same box by another route"
    )
    assert seed["stranger_name"] not in str(payload)


def test_the_outranking_column_round_trips_on_a_database_that_predates_it(tmp_path):
    """#673's column on a `requestlog` full of rows that were written without it.

    The property worth pinning is not the ALTER, it is what the old rows read as afterwards. For most
    ledger columns a default is harmless; here `0` is a *finding* — "the shadow asked whether anyone
    outranked this request and found nobody" — so backfilling or defaulting the existing rows to 0 would
    rewrite every pre-#673 dispatch as an answer it never gave, on a fleet where (per #672) almost every
    verdict-bearing row is `no_alt`. The whole ticket is the difference between 0 and absent, which makes
    this the one column in the table whose default is the thing under test.
    """
    spec = importlib.util.spec_from_file_location(
        "flip_outranking_migration",
        os.path.join(VERSIONS_DIR, FLIP_OUTRANKING_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'flip-outranking.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("flip_verdict", String),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        # Two rows from before the column: a `no_alt` refusal of the kind the ticket counted by the
        # hundred, and a row the shadow never weighed at all.
        conn.execute(legacy.insert().values(id=1, model_requested="wide", status=503,
                                            flip_verdict="no_alt"))
        conn.execute(legacy.insert().values(id=2, model_requested="wide", status=200,
                                            flip_verdict=None))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        assert "flip_outranking" in columns, "the column is missing after the migration"
        assert columns["flip_outranking"]["nullable"] is True, (
            "a NOT NULL count would have to default the rows already here, which is the reading "
            "this ticket exists to avoid")
        assert [tuple(r) for r in conn.execute(sa.text(
            "SELECT id, flip_outranking FROM requestlog ORDER BY id"
        )).all()] == [(1, None), (2, None)], (
            "a row that predates the column came back with an answer it never gave")
        # Down and back up, as §6's rollback does: the column goes, the rows and their verdicts stay,
        # and the next upgrade puts the column back without touching either.
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert "flip_outranking" not in {
            c["name"] for c in inspect(conn).get_columns("requestlog")
        }, "the downgrade left the column behind"
        assert [tuple(r) for r in conn.execute(sa.text(
            "SELECT id, flip_verdict FROM requestlog ORDER BY id"
        )).all()] == [(1, "no_alt"), (2, None)], "the downgrade disturbed the verdicts it kept"
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        assert [tuple(r) for r in conn.execute(sa.text(
            "SELECT id, flip_outranking FROM requestlog ORDER BY id"
        )).all()] == [(1, None), (2, None)], "the re-upgrade invented a count on the old rows"
    engine.dispose()


def test_the_sharing_schedule_column_round_trips_on_a_database_that_predates_it(tmp_path):
    """#693's column on a `server` table full of machines that never had a schedule.

    The stored `'[]'` is the migration's whole safety argument, so that byte-for-byte value is what this
    pins. The column is NOT NULL, which means the upgrade has to write *something* into every server row a
    deployed instance already holds, and `'[]'` is the one value that reads as **no schedule** — shared
    whenever the scope allows. Had the default been NULL or an empty string instead, what a machine from
    before the feature does would fall out of `parse_windows`' corrupt-value fallback rather than out of
    the ruling, and the promise that a fleet keeps routing exactly as it did before would depend on which
    fallback a reader happened to choose. That the value *means* always-shared is pinned beside the reader
    itself, in `test_share_windows.py::test_no_schedule_means_always_shared_and_an_unreadable_blob_does_too`.
    """
    spec = importlib.util.spec_from_file_location(
        "share_windows_migration",
        os.path.join(VERSIONS_DIR, SHARE_WINDOWS_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'share-windows.db'}"))
    legacy = Table(
        "server", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("name", String, nullable=False),
        Column("share_scope", String, nullable=False),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        # Two servers from before the schedule existed: one shared with nobody, one with everyone. Both
        # must come out still sharing exactly as they were shared.
        conn.execute(legacy.insert().values(id=1, name="mine", share_scope="owner"))
        conn.execute(legacy.insert().values(id=2, name="public", share_scope="all"))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("server")}
        assert "share_windows_json" in columns, "the column is missing after the migration"
        assert [tuple(r) for r in conn.execute(sa.text(
            "SELECT id, share_windows_json FROM server ORDER BY id"
        )).all()] == [(1, "[]"), (2, "[]")], (
            "a server that never had a schedule did not get the stored value that means 'no schedule'")
        # Down and back up, as §6's rollback does: the column goes, the servers stay.
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert "share_windows_json" not in {
            c["name"] for c in inspect(conn).get_columns("server")
        }, "the downgrade left the column behind"
        assert [tuple(r) for r in conn.execute(sa.text(
            "SELECT id, share_scope FROM server ORDER BY id"
        )).all()] == [(1, "owner"), (2, "all")], "the downgrade disturbed the servers it kept"
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        assert [tuple(r) for r in conn.execute(sa.text(
            "SELECT id, share_windows_json FROM server ORDER BY id"
        )).all()] == [(1, "[]"), (2, "[]")], "the re-upgrade left the old servers without a schedule"
    engine.dispose()


def test_the_channel_table_round_trips_on_a_database_that_predates_it(tmp_path):
    """#683's `notify_channel` on a schema with no per-account channels at all.

    Unlike every column migration in this file, this one adds a relation and touches nothing else, so
    what is worth pinning is the two ends of the round trip rather than the value in a new column:

    * `upgrade()` creates the table **as the model describes it**, because a column the router does not
      name is a column the router never writes, and a NOT NULL column the migration invented would make
      every insert fail at runtime instead of here;
    * `downgrade()` drops that table and only it — a rollback that rebuilt a neighbouring relation
      would quietly delete accounts' webhook targets along with the table it was asked to remove.

    The re-`upgrade()` after the downgrade is the same step a §6 rollback-and-return takes, and the
    migration's helpers are what make it land twice on one file.
    """
    spec = importlib.util.spec_from_file_location(
        "notify_channel_migration",
        os.path.join(VERSIONS_DIR, NOTIFY_CHANNEL_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'notify-channel.db'}"))
    legacy = Table(
        "user", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("username", String, nullable=False),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, username="someone"))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

        described = set(models.NotifyChannel.__table__.columns.keys())
        columns = {c["name"]: c for c in inspect(conn).get_columns("notify_channel")}
        assert set(columns) == described, (
            f"the table does not match the model: only-migration {set(columns) - described}, "
            f"only-model {described - set(columns)}")
        # Which column is nullable is the whole at-rest contract: a channel cannot exist without its
        # (encrypted) target, and Gotify's optional app token is the only absence the shape allows.
        assert columns["target_enc"]["nullable"] is False
        assert columns["token_enc"]["nullable"] is True
        assert {i["name"] for i in inspect(conn).get_indexes("notify_channel")} == {
            "ix_notify_channel_user_id"}, "the owner lookup has no index"

        # Down and back up: only this table moves, and the account that owns channels survives.
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert "notify_channel" not in inspect(conn).get_table_names(), (
            "the downgrade left the channel table behind")
        assert "user" in inspect(conn).get_table_names(), "the downgrade dropped a relation it kept"
        assert conn.execute(sa.text("SELECT username FROM user WHERE id = 1")).one() == ("someone",)

        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        assert "notify_channel" in inspect(conn).get_table_names(), (
            "a rollback-and-return left the feature without its table")
    engine.dispose()
