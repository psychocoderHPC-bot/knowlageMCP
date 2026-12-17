<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Release validation

## Memory v2 (schema 4), final commit d551f4cd

Scope: memory-v2 implementation on branch `feat/spec-v2` at final integrated
commit `d551f4cd21e4760f2786b06fe841b8af1697bb85` from base
`635081be03b6b78192e4806df4083c6b9467d133`. Commit `213d593` holds the code
validated by the full test suite, and `d551f4cd` adds the T10 documentation
commit. Package version 0.1.0, protocol version 1.0, schema version 4. The D1
completion-report gate is passed. No live host was migrated and no staged
rollout was performed; staged rollout requires operator authorization.

### Environment

| Item | Value |
|---|---|
| Local host | Python CPython 3.12.3, SQLite 3.45.1, Linux 6.17.0-1033-oem x86_64, glibc 2.39, Intel(R) Core(TM) Ultra 7 255U, 14 hardware threads, 30 GiB RAM |
| Build | hatchling; editable install with `.[dev]`; wheel smoke in a temporary venv outside the source tree |
| Benchmark reference host | fwk394: 28 CPUs, Intel(R) Xeon(R) W-2175 @ 2.50 GHz, 125 GiB RAM, 251 GiB free at start, CPython 3.12.3, SQLite 3.45.1, Linux 5.15.0-208-generic |
| fwk394 allocation caveat | Gateway reported `sharing=unknown`, plan `exclusive=false`; host idle at launch but not exclusive, so co-tenant load can affect timings |
| Optional integrations | Disabled by default or faked over loopback; no paid endpoints or external network access |

### Commands and results

```bash
./scripts/check.sh
.venv/bin/pytest -q tests/acceptance
.venv/bin/pytest -q tests/quality
.venv/bin/python benchmarks/run_memory_acceptance.py \
  --sizes 1600 10000 100000 --seed 1729 --readers 8 --writers 1 \
  --duration 600 --output memory-acceptance.json
```

| Check | Result |
|---|---|
| `ruff check .` | pass |
| `ruff format --check .` | pass, 158 files formatted |
| `mypy src/knowlage_mcp` | pass, 42 source files |
| `python scripts/sync_skills.py --check` | pass, `SKILL.md` and `mentor.md` hashes match |
| `pytest -q` (full suite at `213d593`) | 691 passed in 116.72 s |
| Test breakdown | 524 unit, 60 integration, 40 security, 10 quality, 7 skill distribution, 50 acceptance |
| `pytest tests/quality -q -s` | 10 passed; legacy corpus queries=69 recall@5=1.0000 precision@5=0.6401; context scenarios 17/17 rate=1.0000; no forbidden violations |
| `pytest -q tests/quality` on fwk394 | 10 passed in 4.59 s (`F6b-quality-fwk394.log`) |
| `reuse lint` | compliant with REUSE Specification 3.3 |
| `python -m build` | sdist and wheel built |
| Wheel smoke test | pass; 25 canonical tools, `memory_v2` capability, both packaged resources, console scripts 0.1.0 |
| `pytest -q tests/acceptance` | 50 passed in 10.78 s |
| Full memory acceptance benchmark on fwk394 | exit 0, `status=completed`, `tiers=3`, `gates passed=41 failed=0 untested=4`, elapsed 2,329.66 s |
| Logs | `T-merge6-check.log`, `T-merge6-acceptance.log`, `T-merge6-quality.log`, `memory-acceptance-final.json`, `memory-acceptance-final.log`, `F6b-parse.txt`, `F6b-quality-fwk394.log` under `/tmp/alpaka-orchestration/knowlageMCP/` |

Served skill hashes: `SKILL.md`
`d8fbe111329f4101c0343ce1b19dec7b226132e3a0e87992c3a405cbfab88e43`;
`mentor.md`
`e4a16a3759bb45f3c1fb3a3b0519f9cf55d61fc7cdc0f2ad0c80af458ac28363`.

The benchmark ran on fwk394 at SHA `f65077c64ed5c9ec3cab0532228a237a1f85081d`,
before the non-performance F8/F9/F10/T10 changes in final `d551f4cd`.
Performance paths are unchanged, and post-fix smaller-tier smoke runs at
`c9b0a91` and `213d593` are consistent with earlier results. The 2,329.66 s
run used the exact required CLI, with 100,000-entry seeding in 463.232 s
(45,941 batches, zero lifecycle mismatches or retries).

### Q1, Q2, and Q3 status

Q1 (quality, held-out split, seed 1729) passes at all three tiers:

| Tier | Held-out queries (answerable/unanswerable) | Recall@5 | Precision@5 avg / micro | Unanswerable FPR | Related hits | Missing pending conflict markers | Evaluation p95 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1,600 | 240 (180/60) | 1.0000 | 1.0000 / 1.0000 | 0.0000 (0/60) | 19 | 0 | 3.538 ms |
| 10,000 | 1,000 (750/250) | 1.0000 | 1.0000 / 1.0000 | 0.0000 (0/250) | 80 | 0 | 4.823 ms |
| 100,000 | 2,000 (1,500/500) | 1.0000 | 1.0000 / 1.0000 | 0.0000 (0/500) | 160 | 0 | 46.010 ms |

100,000 held-out unanswerable categories: `expired_entry` 0/160,
`unanswerable` 0/240, `verified_excludes_candidate` 0/100. Failure counts are
empty at all tiers, tuning matched held-out, and evaluation p95 at 100,000 was
46.010 ms (p50 7.268 ms, p99 46.487 ms). Evidence:
`memory-acceptance-final.json` (`gates`, `tiers.*.held_out`).

Q2 (load and latency) passes at all tiers. The 100,000-entry gates, which are
the only tier where p95 targets apply:

- p95 compact read **97.251 ms** (target ≤150 ms): pass; p50 42.849 ms,
  mean 47.866 ms, p99 126.719 ms.
- p95 acknowledged write **106.253 ms** (target ≤250 ms): pass; p50 44.325 ms,
  mean 50.643 ms, p99 133.944 ms.
- Interleaved operations **100,995** (89,153 read / 11,842 write) against the
  ≥1,000 requirement: pass. Zero retries, zero errors, 600.094 s measured.

Full benchmark table (8 readers, 1 writer, 600 s requested per tier):

| Tier | Measured duration | Interleaved ops | Throughput rd/wr per s | Compact read p50 / p95 / p99 (ms) | Context read p95 (ms) | Ack write p50 / p95 / p99 (ms) | Cold start rd / wr (ms) | Retries / errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,600 | 600.833 s | 44,230 | 71.49 / 2.12 | 104.749 / 136.530 / 151.798 | 196.695 | 181.091 / 1326.184 / 1358.599 | 2.516 / 1.640 | 576 / `{RATE_LIMITED: 288}` |
| 10,000 | 600.079 s | 45,937 | 70.63 / 5.92 | 103.892 / 139.283 / 156.985 | 220.077 | 165.517 / 229.887 / 263.043 | 3.255 / 2.164 | 0 / none |
| 100,000 | 600.094 s | 100,995 | 148.57 / 19.73 | 42.849 / 97.251 / 126.719 | 170.645 | 44.325 / 106.253 / 133.944 | 10.278 / 6.458 | 0 / none |

The four untested harness gates are the 1,600 and 10,000 p95 read/write entries;
their targets apply only at 100,000 entries. At 1,600 entries, 288
`RATE_LIMITED` errors and 576 retries came from the harness per-tier candidate
budget (`candidate_limit=size`, 1,600 writes/hour), while the top-level report
showed the 100,000 override; that tier is not gated on p95. At 100,000 the
actual and reported limit both equal 100,000 with zero retries and errors.
Post-fix smaller-tier smoke at `213d593` (`T-merge6-bench.json`, 30 s) passed
26 measured gates with compact read p95 65.335 ms (1,600) and 74.510 ms
(10,000), ack write p95 125.955 and 121.077 ms. fwk394 reported
`sharing=unknown` and `exclusive=false`; timings are not exclusive-host
measurements.

Q3 (recovery and safety) passes at all three tiers. Every tier measured zero
oversized successful envelopes, post-acknowledgement visibility misses, silent
trust upgrades, stale hard-expired results, unauthorized disclosures, forbidden
violations, missing trust labels, missing pending conflict markers, and
verified-mode candidates. Visibility probes covered 12 direct-ID cases and 5
(1,600), 10 (10,000), or 25 (100,000) watermark cycles with zero misses.
Acceptance tests O01-O03, V02, V05, V06, V08, M05, and C05 cover backup,
restore, and forgetting. The harness marks its operator backup/restore/forget
drill untested by design; no operator production restore drill was run.

### D1 and deployment status

The D1 completion-report gate is passed: the report records commits, schema
and protocol versions, validation results, served skill hashes, benchmark
tables, V01 and V03 evidence, limitations, and deployment status. Staged
rollout is not performed and remains an operator-authorized step; no live host
was migrated, no offline ranking comparison or shadow phase ran, and no pilot
namespace was enabled. `docs/migration-v2.md` lists the staged sequence and
rollback rules. Production readiness is not claimed for a live deployment
until that rollout is completed.

### Limitations

- Hardened `trusted_transport` verification treats the loopback peer as the
  trusted proxy boundary; non-loopback trusted transports need an explicit
  configured trust mechanism. The stdio bridge does not forward a principal
  header itself.
- External reranking reads candidate content before the final read snapshot.
  Final serialization revalidates ACL and retraction, but a provider can see
  candidates revoked during the reranker call. Remote adapters stay disabled by
  default.
- Buffered telemetry can lose unflushed bounded counts on a crash and can drop
  or delay counts after repeated failed flushes; the service emits a redacted
  warning and keeps serving.
- Pre-reconcile schema-4 databases (before commit `98d3206`) get healed tables,
  columns, view, and indexes, but existing SQLite CHECK constraints and trigger
  bodies cannot be replaced without rebuilding tables.
- `revision_published:<id>` metadata grows with published revisions and is
  removed on forget. Review-published revisions whose `published` change event
  ages out after 30 days may lack the persistent marker until a removal touches
  knowledge methods; direct and import paths set it.
- The full 100,000-entry run executed on non-exclusive fwk394 (`sharing=unknown`,
  `exclusive=false`) at SHA `f65077c`; final `d551f4cd` changes are
  non-performance, performance paths are unchanged, and post-fix smoke verified
  consistency. Co-tenant load could affect the absolute timings.
- The 1,600-tier benchmark report override differs from its per-tier candidate
  limit and produced 288 `RATE_LIMITED` errors during load; no gate is affected,
  and aligning the report is a follow-up.
- `actual_token_usage` is unknown without a representative client tokenizer.
- Context watermark minting remains a per-context write transaction, and writer
  throughput under eight concurrent readers was 19.73 writes/s at 100,000
  entries.
- Staged rollout, offline ranking comparison, shadow reads, pilot rollout, and
  an operator production restore drill were not performed.
- Default deployment targets one trusted operator and terok containers; it is
  not an isolated multi-tenant service.
- The raw `memory-acceptance-final.json` is archived under
  `/tmp/alpaka-orchestration/knowlageMCP/` and was not committed because it is
  machine-specific.

## Release validation: 0.1.0 (historical)

> Historical record. This validation covers the pre-memory-v2 0.1.0 tree. The
> current schema is 4 and the tool surface has 25 canonical names. See the
> memory v2 section above and [testing.md](testing.md) for current test counts,
> acceptance status, and the memory-v2 benchmark invocation, and
> [migration-v2.md](migration-v2.md) for upgrade and rollout guidance.

Scope: reproducible release validation for knowlageMCP 0.1.0 at base commit
`eb6fe768e958667333b17a0d6406eb7e61d375fd` (`eb6fe76`) plus the review-response
change that adds `scripts/check.sh`, the JSON benchmark report and this record.
Date: 2026-11-12.

### Environment

| Item | Value |
|---|---|
| Python | CPython 3.12.3 and CPython 3.14.7 in this container; CI matrix covers 3.11, 3.12, 3.13 and 3.14 |
| SQLite | 3.45.1 (Python 3.12), 3.53.1 (Python 3.14) |
| OS and kernel | Linux 6.17.0-1033-oem, x86_64, glibc 2.39 |
| CPU | Intel Core Ultra 7 255U, 14 hardware threads |
| Prior baseline CI | GitHub Actions run [43187281569](https://github.com/psychocoderHPC-bot/knowlageMCP/actions/runs/43187281569), success, 2026-11-12T08:57:55Z |

### Commands

```bash
./scripts/check.sh
/home/dev/.local/bin/python3.14 -m pytest -q
.venv/bin/python benchmarks/run_bench.py --entries 10000 --json-out benchmarks/baseline_v1.json
```

The 3.14 run used a separate venv with `pip install -e '.[dev]'`. The wheel
clean install is the last step of `scripts/check.sh`: a temporary venv outside
the source tree installs `dist/*.whl`, imports the package and integration
modules, asserts the packaged `SKILL.md`, and runs `--version` for the gateway,
gatewayctl and MCP entry points.

### Results

| Check | Result |
|---|---|
| `ruff check .` | pass |
| `ruff format --check .` | pass, 105 files formatted |
| `mypy src/knowlage_mcp` | pass, 34 source files |
| `pytest -q` on CPython 3.12.3 | 401 passed in ~64.02 s |
| `pytest -q` on CPython 3.14.7 | 401 passed in ~60.47 s |
| `pytest tests/quality -q -s` | 4 passed; recall@5 1.0000; precision@5 0.3874; context scenarios 17/17; 0 no-answer, lineage or forbidden violations |
| `reuse lint` | pass, 116/116 files (includes the concurrent documentation update) |
| `python -m build` | sdist and wheel built |
| Wheel smoke test | pass; all three console scripts report 0.1.0 (protocol 1.0) |

Benchmark reference from `benchmarks/baseline_v1.json`: 10,000 synthetic
entries, seed 7, 5 results and a 4,000-byte response budget per search.

| Mode | count | p50 | p95 | p99 | max |
|---|---:|---:|---:|---:|---:|
| 1 client | 50 | 15.756 ms | 38.900 ms | 40.866 ms | 40.866 ms |
| 10 clients | 500 | 37.800 ms | 339.021 ms | 430.272 ms | 455.077 ms |

`db_bytes` is 20,021,248, `avg_response_bytes` is 1904.7, `max_response_bytes`
is 4388, and `correctness_ok` is true.

### Review follow-up (2026-11-12)

The external review found no confirmed functional bug; the earlier pytest
failure was an environment issue (dev extras not installed), now covered by the
one-command script.

- Required: reproducible clean-environment validation of ruff, mypy, tests and
  REUSE: `scripts/check.sh` (fresh `.venv`, dev extras, full suite, quality
  gate, REUSE, build, wheel smoke), this record, and CI as the authoritative gate.
- Nice-to-have: versioned threat-model checklist mapping trust boundaries to
  enforcement points and tests: `docs/security-checklist.md`.
- Nice-to-have: one command to install all development/test tools from a fresh
  checkout: `scripts/check.sh`; `CONTRIBUTING.md` and `AGENTS.md` point to it.
- Nice-to-have: machine-readable benchmark baseline with environment and corpus
  metadata: `benchmarks/run_bench.py --json-out` and `benchmarks/baseline_v1.json`.
- Nice-to-have: operator checklist for exposing the gateway beyond loopback:
  "Exposing the gateway beyond loopback" in `docs/operations.md`.

### Limitations

- No live cloud backend. Qdrant, embeddings, rerank, Graphiti and Mem0 paths
  are faked over loopback in the integration tests.
- No non-loopback deployment and no multi-host validation.
- No live-model task evaluation and no paid API access.
- Timings are informational and never a CI gate. This shared host measured a
  10-client p95 above the 250 ms target; rerun on an idle host before comparing
  numbers.

CI is the authoritative reproducible check:
[`.github/workflows/ci.yml`](https://github.com/psychocoderHPC-bot/knowlageMCP/actions/workflows/ci.yml).
