<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Migration and rollout to memory v2

This guide covers an upgrade from the schema-3 release to the memory-v2 tree
(schema 4, protocol 1.0 additive fields, `memory_v2` capability). The default
configuration targets one trusted operator. Read [operations.md](operations.md)
for day-to-day operation and [data-model.md](data-model.md) for schema details.

## What changes

- Database schema moves from 3 to 4. Migration 4 creates `metadata`,
  `revision_policy`, `discovery`, `change_events`, `change_cursors`,
  `task_notes`, `feedback`, `topics`, `revision_topics`, `summary_lines`,
  `summary_sources`, `outbox`, `counters`, `revision_corroborations`,
  `quarantine_records`, `page_snapshots`, and `entry_identifiers`, extends
  `idempotency_records`, adds supplemental columns (`discovery.claim_norm`,
  `topics.parent_topic_id`, `topics.generation`), the `migration_quarantine`
  view, and consistency triggers plus performance/identifier indexes.
  Migrations 1 through 3 remain historical and are not edited.
- The migration runs a rollback-safe Python backfill in the same transaction.
  It preserves IDs, trust labels, evidence hashes, timestamps, provenance, and
  pending history, and backfills `entry_identifiers` for every existing
  revision with the retrieval tokenizer (conditions < claim < title field
  precedence). Ambiguous history moves to `quarantine_records` and stays out
  of publication. Re-running migrate/backfill keeps counts and identifier rows
  stable. `Database.migrate()` heals schema-4 databases missing supplemental
  migration-4 objects and repairs missing or empty identifier rows without
  changing the schema version.
- Protocol discovery adds `capabilities`, `features`, `limits`, `skill_digest`,
  `mentor_uri`, `mentor_digest`, and `startup_instructions`. `GET /v1/protocol`
  serves this payload; `/v1/health` keeps its original keys.
- New tools and `get_context` modes are additive. Legacy calls without `mode`
  keep their published-only response shape.
- Optional hardened identity, backup manifest version 2, pre-upgrade backup,
  aggregate statistics, topic summaries, review consolidation, and background
  workers are available without changing default behavior.

## Before upgrading

1. Stop new writes. Stop the gateway cleanly so the WAL is quiescent.
2. Take a consistent backup with the existing tooling:

```bash
knowlageMCP-gatewayctl backup create
knowlageMCP-gatewayctl backup verify SNAPSHOT
```

3. Verify the backup restores into an isolated empty directory and measure the
   restore time:

```bash
knowlageMCP-gatewayctl backup restore SNAPSHOT --destination /tmp/knowlage-restore
```

4. Copy the snapshot or configure `storage.offhost_backup_dir` before the
   upgrade when the same disk is not sufficient protection. The off-host copy
   is a local directory copy; mount or transfer it with host tooling if it must
   leave the machine. Record the backup expiry and replay limits you accept.
5. Confirm free disk space for the database growth, evidence, and the pre-upgrade
   snapshot. Check `knowlageMCP-gatewayctl doctor` for the current baseline.
6. Install the new package revision or pinned wheel in the host environment.
   Run `python scripts/sync_skills.py --check` from the checkout or verify the
   packaged skill digests reported by the installed version.

## Upgrade steps

1. Start the new gateway or run bootstrap. When the database schema is older
   than 4 and `storage.migration_backup_before_upgrade` is true (default),
   bootstrap creates a pre-upgrade snapshot before applying pending migrations
   and aborts if that snapshot fails.
2. Confirm the schema target and result:

```bash
knowlageMCP-gatewayctl status
knowlageMCP-gatewayctl doctor
```

`status` and `doctor` must report schema version 4. `doctor` reports
`migration_quarantine` and `quarantine_records`; inspect non-zero quarantine
through the operator surface before assuming all old proposals are reviewable.

3. Rebuild derived indexes:

```bash
knowlageMCP-gatewayctl index rebuild
knowlageMCP-gatewayctl integrations reindex
```

The second command is only needed when integrations are enabled. Derived
vector state and `entry_identifiers` are rebuildable at any time and are not
authoritative; migration 4 already backfills identifiers, so the rebuild is a
verification and repair path rather than a required upgrade step.

4. Run the smoke test:

```bash
knowlageMCP-gatewayctl smoke-test
```

5. Verify protocol discovery from a host or container client:

```bash
curl -sS http://127.0.0.1:2230/v1/protocol
```

Confirm `schema_version` is 4, `capabilities` includes `memory_v2`, `limits`
match the configured bounds, and `skill_digest` and `mentor_digest` match the
installed package. Inspect the aggregate report:

```bash
knowlageMCP-gatewayctl knowledge-stats --days 30 --format json
```

6. Upgrade the bridge package in containers and restart stale bridge processes.
   Fetch the worker skill once per changed digest, or rely on a matching local
   copy. A gateway upgrade alone does not replace locally installed skill text.

## Rollback rules

- Never run an old binary against a schema-4 database. The old binary refuses
  a newer schema, and manual schema edits are unsupported.
- If the upgrade fails, stop new writes, keep the failed state for inspection,
  and roll back only to a matched binary and a tested backup after reconciling
  any newer acknowledged writes. Data acknowledged after the snapshot is not in
  that snapshot; export it or capture it before rollback when possible.
- Never merge an old snapshot over newer canonical state. Restore into an
  isolated directory, verify it, then switch the service path deliberately.
- Restore applies the merged deletion ledger before serving, rotates the
  database epoch and grant generation, and invalidates sessions, leases, and
  cursors. Forgotten content does not resurrect from an older snapshot. Clients
  must refresh context and request a new watermark.
- Keep lexical retrieval available as a fallback at any time. Disabling the
  optional integration layer or rebuilding a failed vector index does not
  revert canonical writes.

## Staged rollout

1. Verify a restored copy first. Run `doctor`, `smoke-test`, and
   `knowledge-stats` against the restored copy.
2. Compare old and new rankings offline on representative queries under the
   same grants.
3. Shadow only authorized reads under the same grants. Inspect missing,
   irrelevant, and misleading results before expanding.
4. Enable immediate compact context for one pilot namespace with upgraded
   bridges. Confirm candidates appear labeled, pending corrections do not
   replace published bases, and `CURSOR_RESTART` forces safe refresh.
5. Expand namespace by namespace. Inspect the retrieval funnel, review health,
   and capture coverage before widening access.
6. Keep a switch back to the legacy read path. A client can call `get_context`
   without `mode` and `search` with its original arguments without losing newly
   committed data.

## Visibility tradeoff

Immediate mode makes unverified candidates and pending corrections visible at
task start so concurrent agents can see new facts without waiting for review.
Every candidate carries `lifecycle: candidate` and `evidence_class: unverified`
labels, and pending corrections stay alongside the published revision. Verified
mode returns published revisions only and warns about pending corrections on a
retained publication. Legacy `get_context` calls remain published-only.

Document this tradeoff for your operators: faster discovery of unverified leads
comes with a duty to check consequential claims against evidence or tests. A
candidate never grants permission or proves truth, and repetition never raises
trust.

## Legacy client behavior

- Protocol major 1 remains accepted; clients may omit `X-Knowlage-Protocol`.
- Old tools, arguments, envelopes, and response fields retain their shapes.
- `get_context` with only `task` and `scope` serves the original bundle.
  Supplying `format`, `max_bytes`, or `topic_ids` without `mode` is rejected
  with `INVALID_ARGUMENT`; upgrade the call together with the mode.
- Older bridges report only their supported feature set and use the documented
  fallback path in [skills.md](skills.md): focused search instead of compact
  search or change feed, `record` or `propose_revision` instead of checkpoints,
  and no task notes when the store is absent.

## Readiness status

Schema/contract and wiring reconciliation is complete: all 50 acceptance tests
pass, `./scripts/check.sh` exits 0 on the current tree, and the memory v2
acceptance benchmark is run separately on the documented reference host. See
[testing.md](testing.md#current-acceptance-status) for the current layer
counts and validation details. The 100,000-entry benchmark gates remain the
release-host check rather than an ordinary CI gate.
