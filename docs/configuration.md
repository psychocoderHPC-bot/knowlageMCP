<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Configuration

The configuration file is TOML at `~/.config/knowlageMCP/config.toml`
(`$XDG_CONFIG_HOME/knowlageMCP/config.toml` when set). The bootstrap wizard
writes it; every key below has a default, so an empty or missing file is a
valid configuration. A reference file with comments is
[config.example.toml](../config.example.toml). Unknown tables and unknown keys
are rejected, so a file that does not parse cleanly is a configuration error,
not silently ignored input.

## Path resolution

Paths are resolved to absolute paths at load time via platformdirs/XDG:

| Setting | Default |
|---|---|
| Config | `~/.config/knowlageMCP/config.toml` |
| Data dir | `~/.local/share/knowlageMCP/` |
| `storage.database` | `<data>/knowledge.sqlite3` |
| `storage.evidence_dir` | `<data>/evidence/` |
| `storage.backup_dir` | `<data>/backups/` |
| `storage.runtime_socket` | `$XDG_RUNTIME_DIR/knowlageMCP/admin.sock`, otherwise a private user-specific temporary directory |

Relative paths in the file are resolved against the current working directory
at load time; `~` is expanded. The wizard creates data directories with mode
0700 and the config file with mode 0600.

## Duration syntax

Duration-valued keys accept an integer (seconds) or a string with a unit
suffix: `30s`, `10m`, `8h`, `24h`, `1d`, `2w` (case-insensitive). Booleans and
negative values are rejected.

## [server]

| Key | Default | Effect |
|---|---|---|
| `host` | `127.0.0.1` | Bind address of the agent-facing listener. Keep loopback unless the deployment explicitly requires another interface. |
| `port` | `2230` | TCP port. Must be 1..65535. The bootstrap validates availability and reports conflicts without silently choosing another port. |
| `allowed_hosts` | `["127.0.0.1", "localhost", "host.containers.internal"]` | `Host` header allowlist. Must not be empty and must not contain `*`. Requests with another `Host` are rejected. |
| `allowed_origins` | `[]` | `Origin` allowlist. Empty means all origins are rejected, which blocks browser callers. `*` is not allowed. |
| `max_request_bytes` | `131072` | Hard cap on HTTP JSON request bodies and the `/mcp` transport (1..16 MiB). Larger bodies are rejected before routing. Evidence upload (`POST /v1/bridge/evidence`) is not limited by this cap; it is bounded by `limits.evidence_object_bytes` instead, and `upload_evidence` over MCP is likewise bounded only by `evidence_object_bytes`. |
| `direct_mcp_registration_token` | `false` | Return a session token from a direct `/mcp` `register_agent` call. Off by default: the safe failure mode returns identity metadata plus `credential.mode: "bridge_required"` and no token. Enable only for a client-side handshake adapter that installs the bearer header on its own MCP connection. |

## [storage]

| Key | Default | Effect |
|---|---|---|
| `database` | `<data>/knowledge.sqlite3` | SQLite file (WAL mode, foreign keys, tuned busy timeout and cache). Must not point at an existing directory. |
| `evidence_dir` | `<data>/evidence/` | Bounded evidence objects. Must differ from `backup_dir`. |
| `backup_dir` | `<data>/backups/` | Online SQLite backup snapshots. Backups do not protect against disk loss. |
| `runtime_socket` | `$XDG_RUNTIME_DIR/knowlageMCP/admin.sock` | Private Unix socket for `gatewayctl`. Never bound to TCP; parent directory 0700, socket file 0600. `config.example.toml` shows the portable `~/.local/state/knowlageMCP/admin.sock` path because it works without `$XDG_RUNTIME_DIR`; the live default uses the runtime directory. |
| `evidence_quota_bytes` | `1073741824` (1 GiB) | Total evidence storage budget; writes beyond it fail with `STORAGE_FULL`. |
| `database_soft_limit_bytes` | `1073741824` (1 GiB) | Soft warning threshold for the database file size, reported by `doctor` and `status`. |
| `deletion_ledger_path` | unset | Optional independently retained deletion ledger (JSONL or JSON array). When set, restore merges it with the snapshot manifest and live ledger before serving. Must be absolute and not an existing directory. |
| `migration_backup_before_upgrade` | `true` | Create a consistent snapshot before migrating an existing older-schema database. Bootstrap aborts if the pre-upgrade snapshot fails. |
| `offhost_backup_dir` | unset | Optional local directory that receives a verified copy of each new snapshot. No network transport is implemented; mount storage yourself if the copy must leave the host. Must be absolute and not an existing file. |
| `sqlite_busy_timeout_ms` | `10000` | SQLite lock wait before a write fails with `BACKEND_UNAVAILABLE`. Applies to the service connections; a larger value absorbs brief writer checkpoints at the cost of slower failure detection. |
| `sqlite_wal_autocheckpoint_pages` | `10000` | WAL pages before an automatic checkpoint (about 40 MiB at the default 4 KiB page size). `0` disables automatic checkpoints. Larger values reduce checkpoint stalls during bulk writes but allow a larger WAL. WAL mode plus `synchronous=NORMAL` still preserves committed transactions across crashes; only an OS-level failure can roll back the latest transactions. |
| `sqlite_cache_size_kib` | `16384` | Per-connection page cache size in KiB. Larger caches reduce read I/O for hot entries at the cost of memory per connection. |
| `sqlite_mmap_size_bytes` | `268435456` | Maximum memory-mapped database bytes per connection (`0` disables). Helps read-heavy concurrent workloads on local storage. |
| `sqlite_journal_size_limit_bytes` | `67108864` | Maximum WAL/journal bytes retained after checkpoints (`0` leaves SQLite defaults). Bounds disk usage while avoiding frequent truncation. |
| `sqlite_busy_poll_max_ms` | `10` | Cap on the service's bounded lock-acquisition poll interval for `BEGIN IMMEDIATE`. Shorter polling reduces tail waits for reader-owned writes (context watermarks, telemetry flushes) but wakes waiters more often; `0` delegates to SQLite's own escalating busy handler. |

## [identity]

| Key | Default | Effect |
|---|---|---|
| `initial_namespace` | `shared` | Namespace created at bootstrap. Agents get read on its published entries and candidate-write by default. |
| `personal_namespace` | `personal` | Operator-only namespace until explicitly granted. Never auto-granted. Must differ from `initial_namespace`. |
| `allow_self_registration` | `true` | Allow open registration. Set `false` to require operator enrollment approval (for untrusted networks). |
| `hardened` | `false` | Enable the hardened identity profile. Requires `auth_provider = "trusted_transport"` and fails closed when the verified principal is missing or the provider is unavailable. The default profile targets one trusted operator, not multi-tenant isolation. |
| `auth_provider` | `none` | `none` or `trusted_transport`. Hardened mode accepts only `trusted_transport`; an unsupported or unconfigured provider fails closed at startup. |
| `allow_anonymous_enrollment` | unset | When unset, follows `allow_self_registration`. `false` denies anonymous root enrollment while keeping authenticated registration when a verified principal is present. Hardened mode forbids `true`. |
| `principal_header` | `X-Knowlage-Principal` | Header carrying the verified principal from the trusted transport. Only trusted in hardened mode with `auth_provider = "trusted_transport"` and a transport-verified request. Must not be empty. |
| `session_idle_timeout` | `8h` | A session expires after this much inactivity. Must not exceed `session_absolute_lifetime`. |
| `session_touch_interval` | `30s` | Minimum interval between persisted sliding-session activity updates. Every request still checks expiry, revocation, and grants from the database; only the `last_seen_at`/`idle_expires_at` persistence is throttled (and capped at a quarter of `session_idle_timeout`). `0` persists every touch. |
| `session_absolute_lifetime` | `24h` | Hard expiry of a session regardless of activity. |
| `mentor_request_lifetime` | `10m` | A pending mentor request expires after this long; expired requests cannot be approved. |
| `mentor_approved_lifetime` | `2h` | Default TTL for an approved mentor enrollment (the operator can pass `--ttl` to override). |
| `child_ticket_lifetime` | `5m` | One-time delegation tickets expire after this long. |
| `max_sessions` | `256` | Cap on simultaneously live sessions. |

Hardened identity maps a verified principal to a non-reversible SHA-256 digest
in agent metadata and grants the least-privilege reader role by default.
Audit rows store the digest only. Role escalation remains an operator action.

## [limits]

All limits are enforced in the service layer, not in transport decorators, and
they use an injectable clock so tests can advance time without sleeping.

| Key | Default | Effect |
|---|---|---|
| `registration_per_minute_per_source` | `10` | Registration rate limit per source (container). Exceeding returns `RATE_LIMITED` with `retry_after_s`. |
| `registration_per_minute_global` | `60` | Global registration rate limit per minute. |
| `requests_per_minute` | `60` | Per-session tool request rate limit. |
| `request_burst` | `20` | Allowed burst above the sustained per-session request rate. |
| `requests_per_minute_global` | `6000` | Process-wide tool request rate limit across all sessions. Admin socket calls are not counted. |
| `request_burst_global` | `1000` | Allowed burst above the sustained global request rate. |
| `candidate_writes_per_hour` | `20` | Candidate writes per agent per hour. Exceeding returns `BUDGET_EXCEEDED`. |
| `candidate_writes_per_hour_global` | `200` | Candidate writes per hour across all agents. |
| `search_default_results` | `5` | Results per search when the caller does not ask for more. |
| `search_max_results` | `10` | Hard maximum results per search (documented ceiling: 10). |
| `search_default_bytes` | `4000` | Default response byte budget for search. |
| `search_max_bytes` | `8000` | Hard maximum byte budget for search (documented ceiling: 8000). |
| `detail_page_bytes` | `12000` | Byte budget per `get_entry` detail page. |
| `claim_body_bytes` | `8192` | Maximum bytes for the `claim` field of an entry. |
| `evidence_object_bytes` | `262144` (256 KiB) | Maximum size of one evidence object, enforced separately from `server.max_request_bytes` (hard ceiling 16 MiB). Applies to `POST /v1/bridge/evidence` and to `upload_evidence` over MCP. The total evidence budget is `storage.evidence_quota_bytes`. |
| `change_event_retention_s` | `2592000` (30 days) | Retention window for durable change events. The maintenance worker deletes older events and records the purge floor; cursors behind the floor return `CURSOR_RESTART`. Must be positive. |
| `watermark_ttl_s` | `2592000` (30 days) | Maximum lifetime of a change watermark or cursor. Must be positive. |
| `task_note_max_bytes` | `1000` | Maximum UTF-8 size of one private task note. Must be positive. |
| `task_note_ttl_s` | `1209600` (14 days) | Maximum lifetime of a private task note. Must be positive. |
| `checkpoint_max_items` | `3` | Maximum items in one `capture_checkpoint` batch. Must be positive. |
| `effective_vote_min_group` | `5` | Minimum group size reported by `knowledge-stats` and `get_memory_stats`. Smaller cross-user groups are suppressed and counted in `suppressed_groups`. Must be positive. |

## [review]

| Key | Default | Effect |
|---|---|---|
| `lease_seconds` | `600` | A review job lease expires after this many seconds; the item becomes available again. |
| `max_attempts` | `3` | A job with this many failed or inconclusive attempts is parked as `exhausted`, preventing retry loops on broken items. Operators can requeue it with an audited reason. |
| `mentor_items_per_session` | `20` | Maximum number of distinct review items one session may lease. When the session has reached the limit, `review_next` reports the queue empty for that session (returns no job). Renewing an existing lease does not consume the budget. `0` disables the per-session cap. |
| `starvation_every` | `10` | Reserve one eligible lease in every N for the oldest waiting item. `0` disables the reservation. Must not be negative. |
| `capability_routing` | `true` | Soft-deprioritize jobs whose required capabilities do not match a mentor's declared scopes. Required capabilities come from `requires:*` tags and backend, compiler, or host scope values; declared capabilities come from the current approved mentor-request scopes while the mentor grant is live. Enabled by default; set `false` to disable routing. Soft routing only, so a lone reviewer can still lease the item. |

## [retrieval]

All retrieval limits are enforced in the service layer. Budgets apply to the
final serialized MCP envelope, including warnings, cursors, and token fields.

| Key | Default | Effect |
|---|---|---|
| `include_candidates` | `true` | Let candidate entries appear as clearly labeled low-trust results in legacy and compact search. Callers can override per request; verified context mode excludes candidates. |
| `backend` | `fts5` | Search backend. This release only accepts `fts5`; optional vector support is configured under `[integrations]`. |
| `startup_bytes` | `2000` | Default byte budget for `get_context` in `immediate` or `verified` mode. Must be positive and no larger than `retrieval.max_bytes`. |
| `compact_search_bytes` | `2400` | Default byte budget for `search_compact`. Must be positive and no larger than `retrieval.max_bytes`. |
| `compact_max_results` | `5` | Default result count for compact search and context. Must be between 1 and `retrieval.max_results`. |
| `max_bytes` | `8000` | Hard response cap for compact search, context, and change pages. Must be at most 8000 and at least the compact defaults. |
| `max_results` | `10` | Hard result ceiling. Must be between 1 and the documented maximum 10. |
| `rrf_k` | `60` | Reciprocal rank fusion constant for merging lexical and vector channels. Must be positive. |
| `scoring_version` | `v2.1` | Auditable scoring version label. Must not be empty. |
| `weights` | R .45, A .20, E .15, I .08, F .07, U .05 | Deterministic ranking weights for relevance, applicability, evidence, importance, freshness, and usefulness. Each key must be between 0 and 1 and the sum must be 1.0 within 0.01. |
| `half_life_days` | service 2, host 30, performance 45, compiler 90 | Freshness half-life in days by knowledge class. Each required key must be positive. Durable preferences and instructions do not decay. |
| `semantic_timeout_s` | `1.5` | Timeout for an optional semantic backend request before the response falls back to lexical results with a warning. Must be positive. |
| `semantic_min_score` | `0.15` | Minimum vector similarity accepted before a hit joins the candidate pool. Must be between 0 and 1. |
| `work_ceiling` | `200` | Per-lane candidate work cap before post-filtering and ranking. Must be positive. Exhausted ceilings surface `incomplete` instead of false absence. |
| `lane_pool_min` | `50` | Minimum candidate pool per search lane before the ceiling applies. Must be positive. |
| `page_cursor_ttl_s` | `1800` | Lifetime of a compact page snapshot cursor. Must be positive. Expired cursors return `CURSOR_RESTART`. |
| `page_cursor_max` | `256` | Maximum retained page snapshots. Must be positive. |

The `weights` and `half_life_days` tables use TOML nested tables:

```toml
[retrieval.weights]
R = 0.45
A = 0.20
E = 0.15
I = 0.08
F = 0.07
U = 0.05

[retrieval.half_life_days]
service = 2
host = 30
performance = 45
compiler = 90
```

## [telemetry]

Operator counters are aggregate buckets (no raw queries, claims, or task labels).
The service aggregates them in memory per request thread and flushes them in
one short transaction, so reads and writes do not open a SQLite write
transaction per request. Flushes also run before `get_memory_stats` /
`knowledge-stats` and on clean service shutdown; a failed flush keeps the
buckets buffered for retry with a short lock timeout and emits a redacted
warning with bounded pending/failure/drop counts. Rejected and unauthorized
requests are counted with the error status so operator metrics stay complete.

| Key | Default | Effect |
|---|---|---|
| `flush_interval_s` | `2.0` | Maximum age of pending in-memory counter buckets before a periodic flush attempt. Flush-on-stats and flush-on-close still apply. Must be positive. |
| `max_pending_events` | `4096` | Pending counter increments that trigger a flush attempt. The buffer keeps a hard bound of twice this value under sustained lock contention and drops excess events only after flush retries fail. Must be positive. |
| `max_pending_buckets` | `1024` | Distinct aggregate counter buckets that trigger a flush attempt. Must be positive. |

## [backup]

| Key | Default | Effect |
|---|---|---|
| `daily` | `true` | Take one online SQLite backup per day. |
| `keep_daily` | `7` | Daily snapshots kept. |
| `keep_weekly` | `4` | Weekly snapshots kept. |

Backups use SQLite's online backup mechanism, never a raw copy of a live WAL
database, and a snapshot manifest records schema version, checksums, the
evidence inventory, and the application version.

## [logging]

| Key | Default | Effect |
|---|---|---|
| `level` | `INFO` | One of `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. Logs go to stderr/journal and never contain session tokens or evidence content. |

## [integrations]

The optional semantic/vector layer. Every adapter is off by default; with
`enabled = false` the service constructs only offline null adapters and makes
no network I/O. Nested adapter settings may be present in that state; the
master switch disables them at runtime without a validation error. Secrets are referenced by environment variable name only; no
config key holds a key value. See [integrations.md](integrations.md) for the
architecture, operations, and failure semantics.

| Key | Default | Effect |
|---|---|---|
| `enabled` | `false` | Master switch for the layer. `false` disables all adapters and keeps search lexical FTS5. |
| `inference` | `false` | Reserved. No inference backend ships in this release. |
| `telemetry` | `false` | Telemetry is disabled and stays off. |

### [integrations.embedding]

| Key | Default | Effect |
|---|---|---|
| `provider` | `none` | `none`, `hash` (deterministic offline development/test provider, not a semantic model), or `openai` (OpenAI-compatible `POST {base_url}/embeddings`). |
| `model` | `text-embedding-3-small` | Model name sent to the provider. Must not be empty; required for `openai`. |
| `base_url` | `""` | Base URL of the embedding endpoint. Must be an http(s) URL when `provider = "openai"`; empty means the openai provider is unavailable. |
| `api_key_env` | `KNOWLAGEMCP_EMBEDDING_API_KEY` | Name of the environment variable holding the API key. The key value is read per request, never stored or logged. Must be a valid environment variable name. |
| `dimensions` | `1536` | Expected vector length. Must be positive. A response with another length is a hard `BACKEND_UNAVAILABLE` error. Must equal `integrations.vector.vector_size` when a qdrant backend is configured with a real provider. |
| `batch_size` | `16` | Inputs per `POST /embeddings` batch. Must be positive. |
| `timeout_s` | `20.0` | Per-request timeout. Must be positive. |
| `allow_private_text` | `false` | Must be `true` before personal/private namespace text is embedded and indexed by a remote provider. Local providers (`none`, `hash`) never leave the host. This gates indexing, not search: query text still goes to the configured endpoint on every semantic search. |

### [integrations.vector]

| Key | Default | Effect |
|---|---|---|
| `backend` | `none` | `none` or `qdrant`. `qdrant` requires `integrations.embedding.provider` to be `hash` or `openai`; `none` produces no vectors and is rejected. The index is derived and rebuildable; it is never authoritative for ACL or review. |
| `url` | `http://127.0.0.1:6333` | Qdrant REST endpoint. Must be an http(s) URL when `backend = "qdrant"`. |
| `api_key_env` | `KNOWLAGEMCP_QDRANT_API_KEY` | Environment variable name for the Qdrant API key, sent as a Bearer token when set. |
| `collection_prefix` | `knowlagemcp` | Prefix of the per-generation collection names (`prefix_gen_<16 hex>`). Must not be empty. |
| `vector_size` | `1536` | Vector dimension of the collection. Must be positive and equal `integrations.embedding.dimensions` for `hash` or `openai` providers. |
| `distance` | `Cosine` | `Cosine`, `Euclid`, or `Dot` (aliases like `euclidean` are normalized). |
| `timeout_s` | `10.0` | Per-request timeout. Must be positive. |
| `top_k` | `40` | Base bound for the vector candidate pool. A query fetches `min(max(top_k, 4 * max_results), 100)`. Must be positive. |
| `hybrid` | `true` | When false, vector candidates are not merged into results even if the index is healthy. |

### [integrations.reranker]

| Key | Default | Effect |
|---|---|---|
| `provider` | `none` | `none`, `lexical` (offline, deterministic token overlap), or `openai` (`POST {base_url}/rerank`). |
| `model` | `rerank-1` | Model name. Must not be empty for `openai`. |
| `base_url` | `""` | Base URL of the rerank endpoint. Must be an http(s) URL when `provider = "openai"`. |
| `api_key_env` | `KNOWLAGEMCP_RERANK_API_KEY` | Environment variable name for the reranker API key. |
| `top_n` | `20` | Maximum number of already-authorized candidates offered to the reranker. Must be positive. The reranker reorders this set only; it cannot add or remove entries. |
| `timeout_s` | `10.0` | Per-request timeout. Must be positive. |

### [integrations.graphiti]

| Key | Default | Effect |
|---|---|---|
| `enabled` | `false` | Enable the proposal-only Graphiti extraction adapter. |
| `base_url` | `http://127.0.0.1:8000` | Graphiti-compatible endpoint. Must be an http(s) URL when enabled. |
| `api_key_env` | `KNOWLAGEMCP_GRAPHITI_API_KEY` | Environment variable name for the API key. |
| `timeout_s` | `20.0` | Per-request timeout. Must be positive. |
| `max_calls_per_task` | `4` | Maximum extractor calls per `integrations extract` command, which is also the maximum number of entries in one batch. Must be positive. |

### [integrations.mem0]

| Key | Default | Effect |
|---|---|---|
| `enabled` | `false` | Enable the proposal-only Mem0 extraction adapter. Mutually exclusive with `integrations.graphiti.enabled`; enabling both is a validation error. |
| `base_url` | `http://127.0.0.1:8001` | Mem0-compatible endpoint. Must be an http(s) URL when enabled. |
| `api_key_env` | `KNOWLAGEMCP_MEM0_API_KEY` | Environment variable name for the API key. |
| `timeout_s` | `20.0` | Per-request timeout. Must be positive. |
| `max_items` | `20` | Maximum proposals per extraction call, and maximum extractor calls per `import-memories` run, which also bounds proposals. Must be positive. |

### Legacy keys

The old flat `integrations.embeddings` boolean is no longer a valid key for
new configuration. Loading a file that still contains it migrates it:
`false` becomes `embedding.provider = "none"`, `true` becomes
`embedding.provider = "hash"`. An explicit `integrations.embedding.provider`
always wins, so a partially migrated file keeps its intent. A non-boolean
value for the legacy key is a configuration error.

### Privacy rules

- A configured remote embedding provider is an explicit operator decision.
  Query text is sent to `integrations.embedding.base_url` on every semantic
  search, even when `allow_private_text = false`.
- `allow_private_text` gates indexing: personal and private namespace content
  is embedded and indexed only when it is `true`; otherwise that content
  stays in SQLite and is reachable only through lexical search.
- Local providers (`none`, `hash`) never send text off the host.
- Extractor adapters (Graphiti, Mem0) send bounded text to their configured
  endpoints only when explicitly enabled and only when an operator invokes
  `integrations extract` or `integrations import-memories`.
- API keys are referenced by environment variable name in the config and
  read at request time; key values never appear in config files, logs, or
  error messages.

## Checking, displaying, and reloading

- `knowlageMCP-gatewayctl config check` loads and validates the active
  configuration and prints every problem; exit 0 when clean, exit 4 when
  problems are found.
- `knowlageMCP-gatewayctl config show --redacted` renders the effective
  configuration as TOML. Any key whose name contains `token`, `secret`,
  `password`, `api_key`, `apikey`, or `private_key` is replaced with
  `<redacted>` before printing.
- `knowlageMCP-gatewayctl reload` re-reads the config file and applies the
  change atomically: the gateway validates the new document before switching,
  reports the changed keys, and keeps the old configuration running if the new
  one fails validation. A failed reload is reported, not applied.
