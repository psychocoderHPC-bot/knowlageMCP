<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Changelog

All notable changes to this project are documented here. The format follows
Keep a Changelog and the project uses Semantic Versioning.

## [Unreleased]

### Added

- Memory v2 protocol surface: `memory_v2` capability, 20 feature flags from
  protocol discovery, config-derived limits, package skill and mentor digests,
  and the startup instruction block. `GET /v1/protocol` exposes the same
  discovery payload while `/v1/health` keeps its existing keys.
- Ten new MCP tools alongside the original 15 canonical names:
  `search_compact`, `changes_since`, `capture_checkpoint`, `save_task_note`,
  `get_task_notes`, `find_related`, `record_feedback`, `get_topic`,
  `review_consolidate`, and `get_memory_stats`. All transports share the single
  typed dispatcher.
- Immediate and verified `get_context` modes with compact results, watermark
  issuance, bounded pagination, pending-correction warnings, and topic
  restricting. Legacy calls without `mode` keep the published-only bundle.
- Schema migration 4 (current `MAX_VERSION = 4`): metadata, revision policy,
  discovery, change events and cursors, task notes, feedback, topics and
  revision links, summary lines and sources, outbox, aggregate counters,
  revision corroborations, quarantine records, page snapshots, derived entry
  identifiers, extended idempotency records, supplemental columns/view/indexes,
  and consistency triggers. Existing migrations 1 through 3 are unchanged.
- Deterministic memory-v2 ranking with applicability matching, three-state
  scope semantics, half-open validity checks, recency half-lives, family-deduped
  usefulness votes, RRF fusion, envelope-accurate byte budgets, and stable
  snapshots. Scope modes are `strict`, `applicable`, and `exploratory`.
- Durable change feed with grant-, epoch-, and expiry-bound watermarks. Cursor
  invalidation returns `CURSOR_RESTART` with restart details; stale snapshots
  return `STALE_SNAPSHOT`.
- Atomic checkpoint capture with server-derived task bindings, proposal
  semantics, intra-batch duplicate detection, mutation quotas, and strict
  idempotency on operation, principal, namespace, and canonical request hash.
- Private task notes bounded to 1000 UTF-8 bytes and 14 days, isolated from
  search, summaries, review, and export.
- Review upgrades: deterministic priority tiers, one-in-ten starvation
  reservation, optional capability routing, independent evidence rules,
  environment-compatible contradiction checks, compare-and-swap publication,
  exhaustion visibility, and audited operator requeue.
- Topic summaries inside one namespace with namespace-local slug and alias
  resolution, source revision links, read-time dependency checks, generation
  compare-and-swap rebuilds, and invalidation on revision changes.
- Mentor-only consolidation proposals for summary, duplicate, correction,
  specialization, and generalization operations. Every proposal remains a
  candidate for independent review.
- Aggregate memory statistics through `knowlageMCP-gatewayctl
  knowledge-stats --days 30 --format json`, the human formatter, admin socket,
  and operator-only `get_memory_stats`. Metrics cover capture coverage, write
  distribution, review health, retrieval funnel, cost, repeated investigation,
  and capture recall with small-group suppression and explicit `unknown`
  results.
- Backup manifest version 2 with schema, protocol, application, epoch, grant
  generation, evidence, and deletion-ledger metadata. Restore verifies the
  snapshot, applies the merged deletion ledger before serving, rotates the
  database epoch and grant generation, and invalidates sessions, leases, and
  cursors. Pre-upgrade backup runs before migration by default. Optional local
  off-host copy destination is supported without network transport.
- Hardened identity profile with fail-closed startup, verified trusted transport
  principals, anonymous enrollment denial, least-privilege mapping, and
  non-reversible principal digests. Default remains the trusted single-operator
  profile.
- Background worker lifecycle for outbox jobs, retries and dead-letter bounds,
  lease reclaim, summary rebuild, task-note expiry, change-event and cursor
  retention, and orphan evidence cleanup.
- Canonical packaged worker and mentor skills, deterministic sync script
  `scripts/sync_skills.py` with `--check`, packaged mentor resource
  `knowlageMCP://mentor`, digest advertisement, bridge discrepancy warning, and
  skill distribution tests.
- Tiered memory acceptance corpus generator (1,600, 10,000, 100,000 entries)
  and `benchmarks/run_memory_acceptance.py` with contract, visibility, trust,
  load, and query-plan checks.
- Configuration fields for storage retention and backup, hardened identity,
  task notes, change feed, review starvation and capability routing, and
  deterministic retrieval weights, half-lives, budgets, work ceilings, and
  cursor limits.

### Fixed

- `review_next` renewal now evaluates the held lease against the current
  namespace, kind, tag, and scope filters plus live capability compatibility.
  A non-matching lease is requeued before another candidate is selected, so a
  reconnecting session advances the queue and never holds two leases. Expired
  leases reopen without an attempt penalty, and `capability:cuda` declarations
  match both `requires:cuda` tags and `backend:cuda` scope requirements while
  expired or revoked mentor grants contribute no capabilities.
- Stale `submit_review` calls against a displaced or reopened unclaimed review
  job return `REVIEW_INELIGIBLE` without consuming attempts. A soft-incompatible
  held lease renews in place when no compatible alternative is eligible, so
  repeated same-filter calls keep the same `lease_id`. Capability declarations
  come from the current approved mentor-request scopes while the grant is live,
  so narrowed re-approvals drop earlier capabilities. Capability routing is now
  enabled by default, and `review.mentor_items_per_session` is enforced as a
  per-session distinct-item budget. Renewing a matching or soft-fallback lease
  is checked before the cap, while a non-matching held lease is requeued before
  budget evaluation.
- Legacy schema-version-1 JSONL imports apply the live and supplied deletion
  ledger inside the import transaction, so forgotten objects stay unimported
  and do not populate derived identifiers; admin import forwards the ledger for
  schema version 1 too.
- Verified change-feed watermarks gate removal events on publication history
  or recorded was-published state instead of evidence class, so retracted
  never-published candidates do not leak IDs while published removals still
  appear.
- Malformed or non-object cursor filter JSON returns `CURSOR_RESTART`.
- Worker orphan-upload finalization catches lock and filesystem errors, counts
  the error, logs a bounded warning, and retries on the next tick.
- Identifier maintenance during import propagates non-missing-table
  operational errors instead of silently swallowing them.

### Changed

- Operator export/import routes through the schema-version-2 transfer helpers:
  `service.admin_dispatch` export/import defaults to schema version 2, and
  `gatewayctl export`/`import` and `AdminClient` forward `--schema-version`
  and `--ledger`. The v2 format preserves revision policy, topics, feedback,
  and lifecycle metadata while excluding task notes, counters, change-feed
  state, cursors, idempotency, audit rows, and derived summaries; imports
  rebuild derived rows and respect the deletion ledger. Legacy schema-version-1
  service methods, `--schema-version 1`, and v1 file imports remain available.
- `scripts/check.sh` and CI run `python scripts/sync_skills.py --check`; CI
  package verification now expects 25 canonical tool names and both packaged
  resources.
- README, configuration, protocol, data model, operations, mentor, integration,
  security, testing, and troubleshooting documentation updated for the v2
  surface, schema 4, migration, and legacy client behavior.

### Validation

- The acceptance suite passes 50/50 on the current tree, and the full suite has
  712 tests (545 unit, 60 integration, 40 security, 10 quality, 7 skill
  distribution, 50 acceptance). `./scripts/check.sh` exits 0, including build
  and wheel smoke checks.

## [0.1.0] - 2026-11-11

### Added

- Host-canonical SQLite service with WAL mode, foreign keys, ordered
  migrations, an FTS5 index, and a single-writer lock.
- Python 3.14 support alongside 3.11, 3.12, and 3.13.
- Configuration and bootstrap wizard with interactive and non-interactive
  modes, XDG path resolution, atomic writes, validation, secret redaction, and
  a systemd user unit.
- Identity layer with self-registration, session expiry and revocation, actor
  multiplexing on one connection, one-time delegation tickets, cascading
  family revocation, and a restart policy that invalidates live sessions and
  leases while preserving durable state.
- Knowledge model with eight entry kinds, immutable revisions, provenance
  edges, deduplication, idempotency keys, and optimistic concurrency.
- Retrieval with ACL-first namespace filtering, scope applicability, BM25
  ranking, exact-phrase matching, byte budgets, opaque cursors, and a bounded
  `get_context` bundle.
- Review workflow with mentor enrollment and host approval, leases, attempt
  limits, priority ordering, publication rules, peer evidence, and disputed
  revisions.
- Evidence store with bounded objects, SHA-256 content hashes, deduplication,
  quota enforcement, atomic writes, and secret redaction.
- Operations surface with a peer-uid Unix admin socket, the `gatewayctl`
  command set, backup create, verify, and restore with a deletion ledger, JSONL
  export and import, forgetting, FTS index rebuild, and diagnostics.
- MCP surface with 15 canonical tools, the packaged skill resource, a bounded
  evidence upload helper, direct Streamable HTTP at `/mcp`, and the stdio
  bridge.
- Security boundaries and limits, including Host and Origin validation,
  request body caps, registration limits, per-session and global request rate
  limits, and write budgets.
- Tests for unit, integration, security, quality, and concurrency behavior,
  including 50-client concurrency and rate-limit coverage.
- Retrieval and fault benchmarks with a versioned synthetic corpus.
- Operator and protocol documentation, REUSE-compliant licensing metadata, and
  CI for linting, formatting, type checking, tests, package build, and a
  wheel-install smoke test.

#### Optional integrations

- Qdrant hybrid retrieval as a derived, rebuildable vector index: generation
  and collection lifecycle, deterministic UUID5 point ids, namespace and
  lifecycle filters, reciprocal rank fusion with the lexical FTS5 rank, and
  ACL/scope/lifecycle re-check against SQLite for every vector hit.
- OpenAI-compatible embeddings (`POST {base_url}/embeddings`) with batching,
  conditional `dimensions` for `text-embedding-3*` models, and hard
  dimension-mismatch errors; plus a deterministic offline `hash` provider for
  development and tests.
- Bounded rerankers over already-authorized candidates: offline `lexical`
  (deterministic token overlap) and `openai` (`POST {base_url}/rerank`),
  fail-open with a response warning.
- Proposal-only Graphiti and Mem0 extraction adapters (`extract`,
  `import-memories`, `proposals`) that never publish; acceptance goes through
  the normal candidate/review path.
- Feature flags off by default: `integrations.enabled = false` is the master
  switch, every adapter defaults to `none`/disabled, and no network I/O
  happens at import or while disabled.
- Contract tests over fake Qdrant/embeddings/reranker/Graphiti/Mem0 servers
  (ACL, scope, deletion, offline fallback) and one real-HTTP end-to-end test,
  with no external network access in CI.
- Real-HTTP contract tests against loopback fake Qdrant, embeddings, Graphiti,
  and Mem0 servers that drive the production configuration, registry, and
  adapter path over real sockets without external network access.
