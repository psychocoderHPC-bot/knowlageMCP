<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Data model

Schema version 4, tracked by `MAX_VERSION` in
`src/knowlage_mcp/migrations.py`. Snake-case tables, TEXT primary keys, ISO-8601
UTC timestamps. The FTS table is maintained by the knowledge layer, not by
SQLite triggers. A new schema change is a new ordered migration; applied
migrations are never edited.

Migration history:

| Version | Change |
|---|---|
| 1 | Initial identity, knowledge, evidence, review, audit, and FTS5 schema. |
| 2 | Optional vector index generations, derived index state, and extraction proposals. |
| 3 | `evidence_objects.name`. |
| 4 | Persistence v2: revision policy, discovery, change feed, task notes, feedback, topics, summaries, outbox, counters, corroboration, quarantine, extended idempotency records, and consistency triggers, plus supplemental schema-4 objects (`page_snapshots`, `entry_identifiers`, `migration_quarantine` view, discovery `claim_norm`, topics `parent_topic_id`/`generation`, and performance/identifier indexes). |

Migration 4 is additive. A database at version 3 upgrades in place; existing
rows receive legacy-compatible policy and discovery rows through a rollback-safe
Python backfill inside the migration transaction, and `entry_identifiers` is
backfilled for every existing revision using the retrieval tokenizer with
conditions < claim < title field precedence. Ambiguous history moves to
`quarantine_records` and does not publish. Repeated migrate/backfill runs keep
counts stable and leave identifier rows unchanged. `Database.migrate()` also
heals schema-4 databases that predate later migration-4 additions by recreating
missing supplemental tables, columns, views, and indexes and idempotently
repairing missing or empty identifier rows. Pre-upgrade backups are controlled
by `storage.migration_backup_before_upgrade`.

## Core tables

| Table | Purpose |
|---|---|
| `schema_migrations` | Applied migration versions and times. |
| `namespaces` | Named access domains (`name`, `kind`, `description`, `created_at`). |
| `agents` | Registered agents: `agent_id`, `root_agent_id`, `parent_agent_id?`, `label?`, `model?`, `provider?`, `task?`, `enrollment_mode`, `created_at`, `revoked_at?`. Client-declared model/label are unverified metadata. |
| `sessions` | Live sessions: `session_id`, `agent_id`, `root_agent_id`, `token_hash` (SHA-256, unique), `actor_handle`, `created_at`, `last_seen_at`, `idle_expires_at`, `absolute_expires_at`, `revoked_at?`. |
| `grants` | Namespace roles per agent: `grant_id`, `agent_id`, `namespace`, `role`, `created_at`, `expires_at?`, `revoked_at?`. |
| `delegation_tickets` | One-time parent-to-child tickets: `ticket_id`, `parent_agent_id`, `root_agent_id`, `created_at`, `expires_at`, `used_at?`. |
| `mentor_requests` | Enrollment requests: `request_id`, `agent_id`, `session_id`, `code`, `scopes`, `state`, `created_at`, `expires_at`, `decided_at?`, `decided_by?`. |
| `entries` | Stable entry identity: `entry_id`, `namespace`, `created_at`, `created_by_agent_id`, `current_revision_id?`. |
| `entry_revisions` | Immutable revision content (see below). |
| `sources` | Provenance per revision: `source_id`, `revision_id`, `kind`, `role`, `identity?`, `uri?`, `snapshot_hash?`, `trust`, `detail?`, `created_at`. |
| `evidence_objects` | Bounded hashed blobs: `evidence_id`, `sha256` (unique), `size_bytes`, `media_type`, `name?`, `storage_path`, `redacted`, `created_at`, `revision_id?`. |
| `provenance_edges` | Revision-to-revision relations: `edge_id`, `from_revision_id`, `to_revision_id`, `relation`, `created_at`. |
| `reviews` | Review outcomes: `review_id`, `entry_id`, `revision_id`, `reviewer_agent_id`, `reviewer_root_id`, `result`, `method`, `evidence?`, `conditions?`, `limitations?`, `lease_id?`, `created_at`. |
| `review_jobs` | Queue: `job_id`, `entry_id`, `revision_id`, `state`, `priority`, `created_at`, `attempts`, `lease_owner?`, `lease_id?`, `lease_expires_at?`. States include `queued`, `leased`, `done`, and `exhausted`. |
| `task_outcomes` | Observed task results: `outcome_id`, `agent_id`, `session_id`, `task_label?`, `outcome`, `revision_ids`, `notes?`, `created_at`. |
| `audit_events` | Append-only audit: `event_id`, `ts`, `actor_agent_id?`, `action`, `object_type?`, `object_id?`, `details?`. |
| `idempotency_records` | Replay protection: `key`, `scope`, `response`, `created_at`, plus migration-4 columns `request_hash?`, `operation?`, `namespace?`, `principal?`, `invalidated_at?`. |
| `deletion_ledger` | Forgetting tombstones: `object_type`, `object_id`, `deleted_at`, `reason?`. |
| `entry_fts` | FTS5 virtual table over `title`, `claim`, `conditions`, `tags` (`unicode61 remove_diacritics 2`), with `entry_id` and `revision_id` unindexed. |

## Optional integration tables (migration 2)

Migration 2 adds three tables for the optional integrations layer. All three
hold derived or proposal data, never canonical knowledge: they are rebuildable,
and they are never authoritative for ACL decisions or publication state.

| Table | Purpose |
|---|---|
| `index_generations` | `generation_id`, `backend`, `model`, `dimensions`, `state`, `created_at`, `updated_at`. `state` moves `building` -> `ready`, and to `stale` or `failed` when the embedding model or index health changes. `UNIQUE (backend, model, dimensions, state)` keeps one row per backend/model/dimension/state combination. |
| `entry_index_state` | Which revision a generation has indexed: `generation_id`, `revision_id`, `backend`, `content_hash`, `indexed_at`. Primary key `(generation_id, revision_id)`. Both foreign keys cascade on delete; a changed `content_hash` marks the indexed copy behind the revision. |
| `extraction_proposals` | Extractor output only: `proposal_id`, `entry_id`, `revision_id`, `extractor`, `relation?`, `subject?`, `object?`, `detail?`, `state` (default `proposed`), `created_at`. Foreign keys cascade from `entries` and `entry_revisions`. Extractor output never becomes a revision without an explicit write. |

## Persistence v2 tables (migration 4)

| Table | Columns and purpose |
|---|---|
| `metadata` | `key` primary key, `value`. Holds opaque `database_epoch`, keyed `pseudonym_key`, change-event purge floor, and topic generation counters. |
| `revision_policy` | `revision_id` primary key and foreign key, `applicability` JSON, `importance` 1..5, `scope_mode` `exact` or `explicit`, `review_after?`, `semantic_hash`, `schema_version`. Indexed on semantic hash and review-after. |
| `discovery` | `revision_id` primary key and foreign key, `entry_id`, `namespace`, `slot` `base` or `pending`, normalized `repository`, `project`, `version`, `commit_ref`, `compiler`, `backend`, `host`, `claim_norm` (normalized claim text for duplicate/ranking checks), `valid_from?`, `valid_until?`. A partial unique index allows one base row per entry. |
| `change_events` | `seq` autoincrement primary key, `namespace`, `entry_id?`, `revision_id?`, `action`, `committed_at`. Indexed by namespace and sequence. Stores no claim text. |
| `change_cursors` | `cursor_hash` primary key, `agent_id`, `root_id`, `session_id`, `filter_json`, `grant_generation`, `db_epoch`, `last_seq`, `created_at`, `expires_at`, `revoked_at?`. Watermarks are hashed server-side handles. |
| `task_notes` | `note_id` primary key, `root_id`, `task_binding`, `namespace`, `text` (at most 1000 bytes), `created_at`, `expires_at`. Expiry is checked on read and purge. |
| `feedback` | `feedback_id` primary key, `revision_id`, `namespace`, `task_binding`, `root_id`, `category`, `reason?`, `estimated_time_saved_minutes?`, `created_at`, `updated_at`. Unique per root, task binding, and revision. |
| `topics` | `topic_id` primary key, `namespace`, `slug`, `display_name`, `parent_id?`, `parent_topic_id?` (migration-4 alias constrained to the same namespace), `generation` (compare-and-swap summary rebuild counter), `aliases` JSON, `created_at`, `updated_at`. Unique namespace plus slug; triggers reject parent cycles and cross-namespace parents. |
| `revision_topics` | `revision_id`, `topic_id`, `assigned_at`, primary key `(revision_id, topic_id)`. Links revisions to namespace topics. |
| `summary_lines` | `line_id` primary key, `topic_id`, `namespace`, `generation`, `source_generation`, `statement`, `ordinal`, `scope` JSON, `conditions?`, `weakest_evidence_class?`, `lifetime_until?`, `status` (`current`, `stale`, `invalidated`, `draft`), `created_at`, `updated_at`. API views expose ready lines as `ready`. |
| `summary_sources` | `line_id`, `revision_id`, primary key `(line_id, revision_id)`. Reverse index on `revision_id` supports invalidation and read-time source checks. |
| `outbox` | `outbox_id` primary key, `operation`, `revision_id?`, `generation_id?`, `payload` JSON, `status` (`pending`, `leased`, `done`, `failed`, `dead`), `retry_count`, `next_attempt`, `lease_owner?`, `lease_expires_at?`, `created_at`, `updated_at`. Unique on operation plus target. |
| `counters` | `day` UTC date, `namespace`, `operation`, `status`, `latency_bucket`, `byte_bucket`, `task_pseudonym`, `count`. Primary key over the bucket dimensions. Aggregate only; no raw task, query, or claim text. |
| `revision_corroborations` | `corroboration_id` primary key, `revision_id`, `evidence_id?`, `sha256?`, `author_agent_id`, `author_root_id`, `detail_hash`, `provenance` JSON, `created_at`. Append-only new evidence; never raises trust by repetition. |
| `quarantine_records` | `quarantine_id` primary key, `object_type`, `object_id`, `reason`, `details` JSON, `created_at`, `resolved_at?`. Content-free operator inspection of ambiguous historical rows. |
| `page_snapshots` | `handle_id` primary key, `agent_id`, `session_id`, `query_hash`, `revision_ids` JSON, `offset`, `created_at`, `expires_at`, `db_epoch`, `grant_generation`, `filters_json`, `scope_match`, `lifecycles_json`, `namespaces_json`, `query_text`, `topic_ids_json`. Bounded cursor state for paged reads, indexed by expiry and agent. |
| `entry_identifiers` | Derived exact-identifier index: `token`, `revision_id`, `entry_id`, `field` (`conditions`, `claim`, or `title`), primary key `(token, revision_id)` `WITHOUT ROWID`. Maintained on writes and imports, backfilled during migration 4, and rebuildable with `index_rebuild`. |

The `migration_quarantine` view exposes `quarantine_records` rows as
`object_type`, `object_id`, `reason`, `details`, `created_at` for operator
inspection. `Database.migrate()` recreates it when missing on schema 4.

Migration 4 also adds consistency triggers:

- Revision insert creates the default policy row, discovery row, and a
  `created` change event.
- Lifecycle updates remove archived/superseded discovery rows, mark linked
  summary lines stale, and append lifecycle change events.
- Current-pointer updates enforce compare-and-swap successor rules and move
  discovery slots between `base` and `pending`.
- Topic triggers reject self-parents, cycles, cross-namespace parents, and
  namespace changes.

## Entry revisions

Each `entry_revisions` row is immutable and contains:

- Identity: `revision_id`, `entry_id`, `prev_revision_id?`, `created_at`.
- Content: `kind`, `title`, `claim`, `conditions?`, `expected_result?`,
  `limitations?`, `tags` (JSON array), `scope` (JSON object), `observed_at`,
  `valid_from?`, `valid_until?`, `last_verified_at?`.
- Attribution: `author_agent_id`, `author_root_id`, `contributors` (JSON
  array), `source_role`.
- Classification: `evidence_class`, `sensitivity` (default `normal`),
  `lifecycle`, `content_hash`.

`revision_policy` stores the normalized applicability and importance for the
revision. The seven scope dimensions are `repository`, `project`, `version`,
`commit`, `compiler`, `backend`, and `host`. `scope_mode = "exact"` is the
legacy-compatible mapping (concrete values, absent dimensions unknown);
`scope_mode = "explicit"` records at least one `applies_all` dimension.
Contradictory encodings (a dimension both concrete and in `applies_all`) are
rejected.

## Lifecycle states

`candidate` -> `published` is the normal promotion path, taken when an
eligible approved mentor (or the operator) accepts a specific revision with
adequate evidence. The full set:

| State | Meaning |
|---|---|
| `candidate` | Recorded but not independently verified. Default for agent writes. Immediately discoverable and labeled. |
| `published` | Accepted with explicit evidence classification and scope. |
| `disputed` | Credible conflicting evidence surfaced; mentor or operator resolves, history preserved. |
| `superseded` | Replaced by an accepted newer revision. Hidden from search by default, retrievable by authorized ID. |
| `archived` | Excluded from retrieval by operator decision, duplicate resolution, or out-of-scope rejection. |

## Evidence classes

Distinct from lifecycle: `unverified` (default), `source_checked`,
`reproduced`, `operator_confirmed`. An operator confirming a preference via
the CLI yields `operator_confirmed`. Mentors may assign `source_checked` after
source inspection or `reproduced` after independent matching reproduction with
conditions; copied reports, checksum equality, task success, and repeated model
agreement never suffice. No agent or mentor path assigns `operator_confirmed`.
Hashes on evidence detect byte changes; they do not prove truth.

## Kinds, feedback, and change actions

- `kind`: `preference`, `instruction`, `decision`, `observation`, `hypothesis`,
  `procedure`, `failure`, `task_summary`.
- Review `result`: `supports`, `contradicts`, `inconclusive`, `duplicate`,
  `out_of_scope`. Submissions require `method`, and may carry `evidence`,
  `conditions`, and `limitations`, always for an exact revision.
- Feedback categories: `essential`, `helpful`, `irrelevant`, `misleading`,
  `outdated`, `contradicted`. One effective vote per root agent, task binding,
  and revision; estimated savings never change ranking.
- Change actions: `created`, `updated`, `published`, `disputed`, `superseded`,
  `archived`, `removed`. Removal events carry IDs only for archived,
  superseded, hard-expired, or forgotten content.
- Consolidation operations: `summarize`, `duplicate`, `correction`,
  `specialization`, `generalization`. They create candidates or draft summary
  lines for independent review.
- Namespace roles: `reader`, `contributor`, `reviewer`, `mentor`, `operator`.

## Provenance

Original user messages, agent interpretations, and externally observed facts
are distinguishable. Each source records `role`, `identity`, `trust`
(default `agent_reported`), and `created_at`. An agent reporting "the user
said" is agent-reported unless it entered through the operator path. Related
revisions are connected by typed edges: `derived_from`, `contradicts`,
`supersedes`, `duplicates`, `duplicate_of`, `corrects`, `specializes`,
`generalizes`, `derives`, `tested_by`, `applies_to`. A chain of repetitions
shares one source lineage and is not independent corroboration.

## Revisions and immutability

There is no in-place update. Corrections create a new revision linked by
`prev_revision_id`; the previous published revision stays visible until the
replacement is accepted. `content_hash` detects legacy exact repeats.
`semantic_hash` is a versioned fingerprint over namespace, kind, normalized
title/claim/conditions/expected result/limitations, scope, applicability, and
validity, so distinct conditions survive and exact replays still deduplicate.
`revision_corroborations` adds new evidence to an existing revision without
raising its evidence class or trust.

## Optimistic concurrency and idempotency

- `propose_revision` carries `expected_revision`. A mismatch returns
  `REVISION_CONFLICT` with a structured error, never silent last-writer-wins.
- `capture_checkpoint` validates one to three items before any insert, commits
  them in one transaction, and rejects four or more items with
  `INVALID_ARGUMENT`.
- Publication updates the current pointer through a compare-and-swap trigger.
  A competing approval becomes a reviewable conflict and never overwrites a
  newer accepted base.
- Write operations accept an `idempotency_key` (max 256 chars). New paths bind
  the key to operation, principal, namespace, and canonical request hash. A
  replay with the same key and payload returns the stored result with
  `idempotent: true`; a changed payload returns `CONFLICT`. Cached responses
  are never returned after visibility loss, revocation, or forgetting.

## Validity, deletion, and restore

- Validity intervals are half-open `[valid_from, valid_until)` in UTC across
  search, context, feed hydration, topic reads, and detail labels.
- `memory_forget` purges canonical revisions, sources, evidence references and
  files, FTS and identifier rows, discovery, revision policy, provenance,
  reviews, jobs, summary lines and sources, topic links, feedback, change-event
  content with IDs-only removal events, idempotency responses, vector state,
  and pending items. It leaves content-free deletion-ledger tombstones and rotates the
  database epoch/cursor state. Task notes belong to the task family, not a
  revision; they expire after at most 14 days and are excluded from search,
  summaries, review, and export.
- Restore applies the merged deletion ledger before serving, purges forgotten
  objects across v2 tables (including FTS and `entry_identifiers` rows for
  purged entries and revisions), rotates `database_epoch` and
  `grant_generation`, and clears sessions, leases, and cursors. Restored sessions and watermarks never
  resume silently.

## Sensitivity and publication eligibility

`evidence_class` and `sensitivity` are stored per revision. Publication
eligibility requires: a matching namespace role, a current (non-revoked)
grant, a valid lease for review items, the exact revision, and the
author/contributor family restriction (no self- or family-approval). There is
no inferred promotion of personal data: `sensitivity` only ever moves when an
authenticated operator or the author explicitly changes it, and entries in
the `personal` namespace are never reachable by default grants.

## JSONL import/export snapshot

Operator export/import defaults to JSONL schema version 2 through
`transfer.py` and the admin/CLI path. Schema version 2 preserves revision
policy, topics, sanitized feedback, lifecycle, trust labels, evidence hashes,
and timestamps while excluding task notes, counters, change events, cursors,
watermark/page snapshots, idempotency, audit rows, and derived summaries;
import rebuilds discovery, policy, FTS, `entry_identifiers`, topics, and
summaries and refuses deletion-ledger objects; identifier maintenance for
imported revisions happens inside the same transaction using the retrieval
tokenizer and field precedence, so exact-identifier search and `index_rebuild`
agree. The legacy schema-version-1 service methods and
`--schema-version 1` remain available and keep the trust downgrade rules:
imported revisions land as `candidate`/`unverified` unless an operator path
explicitly confirms them. The schema-version-2 importer accepts v1 files with
those same downgrade rules. Both formats enforce the 32 MiB and
50,000-record bounds and refuse deletion-ledger objects on import.
