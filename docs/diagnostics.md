<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Diagnostics and measurement

This page covers operator diagnostics, the `knowledge-stats` command, the
operator-only `get_memory_stats` tool, the aggregate counter schema, and the
measurement method for memory quality.

## Operator diagnostics

```bash
knowlageMCP-gatewayctl status [--json]
knowlageMCP-gatewayctl doctor [--json]
knowlageMCP-gatewayctl smoke-test [--json]
knowlageMCP-gatewayctl watch
```

`status` reports version, protocol version, schema version against the target
(4), uptime, listener, counts for agents, sessions, namespaces, entries,
revisions, reviews, queued review jobs, pending enrollments, audit events,
deletion ledger rows, database bytes, evidence bytes, and event subscribers.

`doctor` returns named checks with `ok` flags and short details. It validates
configuration, verifies schema version and integrity, checks FTS5, foreign
keys, free disk space, listener reachability, admin socket mode and ownership,
integration readiness, and host/container connection hints. It never returns
claims, token values, or host secrets. Operator diagnostics also expose:

| Area | Fields |
|---|---|
| Schema and migration | `schema_version`, `schema_version_target`, `schema_up_to_date`, `migration_quarantine`, `quarantine_records` |
| Background work | `outbox` counts by state, `jobs` summary with pending and exhausted review counts |
| Retention state | `expired_task_notes`, `deletion_ledger_entries`, `open_cursors` |
| State rotation | `db_epoch`, `grant_generation` |
| Identity | `hardened_identity` / `identity` status with provider support and anonymous-enrollment state |
| Integrations | enabled state, provider names, remote embedding/reranking flags, external-processing permission |
| Backup | configured state, off-host flag, latest snapshot name and time, manifest version, verify status |
| Disk and socket | free bytes and fraction, admin socket presence, mode, and ownership check |

The report is redacted: it carries counts, booleans, modes, and configured
labels only. `--json` prints the structured object; human output prints one
line per doctor check.

## Knowledge statistics

```bash
knowlageMCP-gatewayctl knowledge-stats --days 30 --format json
knowlageMCP-gatewayctl knowledge-stats --days 30
knowlageMCP-gatewayctl knowledge-stats --days 30 --namespace shared --format human
```

`--days` accepts 1 through 365 (default 30). `--namespace` is repeatable and
restricts the report to existing namespaces; an unknown namespace returns
`NOT_FOUND` (exit 4). `--format json` prints the data object directly, matching
`--json`. Human output is the default and prints the same data as sections.
The admin socket command is `knowledge.stats` with `{days, namespaces}`.

An operator agent session can call `get_memory_stats` with `days` and
`namespaces`. Normal agents receive `FORBIDDEN`, even when the statistics
backend is missing. The report contains no raw queries, claims, tokens, or task
labels.

### Report shape

The response carries `window_days`, `generated_at`, `namespaces`, `metrics`,
`breakdowns`, `suppressed_groups`, `client_labels_unverified`, `labels_note`,
and `warnings`. `metrics` has seven stable keys:

| Metric | Content and interpretation |
|---|---|
| `capture_coverage` | Completed task families with a substantive create, correction, or evidence addition divided by completed task families (success or failure outcome). Unfinished families are reported separately. |
| `write_distribution` | Median and p95 unique observations per task, kind histogram, exact duplicates, corrections, budget failures, and permission failures. |
| `review_health` | Pending jobs by age and importance, oldest eligible age, exhausted queue size, publication delay summary, and contributor independence ratio. |
| `retrieval_funnel` | Reads, matches, filtered reasons, returned, expanded, used, helpful, misleading, never returned, feedback total, and separate exposure and use blocks. |
| `cost` | Estimated serialized bytes, estimated tokens, measured tokens (unknown unless a labelled tokenizer feed exists), calls per task, p50/p95/p99 latency estimates, index lag, stale generations, and error rate. |
| `repeated_investigation` | Operator-labelled fraction where a sufficiently applicable prior revision existed but the task repeated the work. Reports `unknown` without supplied authorized labels. |
| `capture_recall` | Independently identified reusable discoveries represented in storage divided by total identified discoveries in a sampled task set. Reports `unknown` without authorized artifacts or labels. |

`breakdowns` includes per-namespace entry and revision counts, client model and
provider labels marked `unverified_client_reported`, and per-task-pseudonym
activity. Small cross-user groups below `limits.effective_vote_min_group`
(default 5) are suppressed and counted in `suppressed_groups`. Operator-requested
namespace totals remain visible.

### Counter storage and bounds

Counters are aggregate rows keyed by UTC day, namespace, operation, status,
latency bucket, byte bucket, and a keyed HMAC task pseudonym. Latency and byte
values land in deterministic buckets; the cost report labels its figures as
bucket-midpoint estimates. `cost.serialized_bytes_estimated` is `true`, and
`measured_tokens` is `"unknown"` with `token_estimate_method =
"ceil(utf8_bytes/4)"`. Replayed checkpoints, outcomes, and feedback count once
by operation and canonical key, and feedback utility takes the larger of
counter and distinct feedback values so the two paths never double count.

No raw task, query, claim, or prompt text enters `counters`, audit details,
exception traces, or statistics responses. Client model, provider, and task
class labels are recorded only when explicitly supplied and stay labeled
unverified.

### Interpreting results

- Distinguish exposure (reads, matches, returned) from use (expanded, used,
  helpful, misleading). A high return count with low use points at ranking or
  budget issues, not proof of useful memory.
- Treat repeated investigation and capture recall as `unknown` unless an
  operator labels authorized artifacts. Do not backfill invented impressions.
- Suppressed groups mean the cross-user breakdown is incomplete by design.
  Report the suppression count beside any label conclusion.
- Cost numbers are estimates from buckets unless a labelled measurement path
  provides exact values.
- Compare skill revisions against a baseline with matching scripted tasks and
  model settings. Never optimize for facts per day alone.

## Measurement workflow

Start with read-only aggregates over the current store. Select 30 to 50
authorized completed tasks stratified by project and difficulty. Independently
label relevant discoveries from permitted artifacts. Compare missing writes,
writes invisible to retrieval, irrelevant retrieval, and unused correct
retrieval. Evaluate a new worker skill against the previous baseline with
matching tasks and model settings. Report each gate as passed, failed, or
untested; never present simulated adapters as deployment checks.

Retrieval and load benchmarks are documented in [testing.md](testing.md).
Diagnostic symptoms and fixes are documented in
[troubleshooting.md](troubleshooting.md).
