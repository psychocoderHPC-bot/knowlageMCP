<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Protocol

## Versions and negotiation

- Application version: `0.1.0` (this repository may be an unreleased 0.1.0).
- Bridge/MCP wire protocol version: `1.0`.
- Schema version: `4` (database migration level; `MAX_VERSION` in
  `src/knowlage_mcp/migrations.py` is authoritative). Version 4 adds the
  persistence v2 tables, columns, indexes, and triggers described in
  [data-model.md](data-model.md). Version 3 added `evidence_objects.name`.
  Migration 4 upgrades version 3 in place; existing verified rows remain
  readable and ambiguous historical rows move to quarantine.

`get_protocol_info` returns the protocol version, application version, schema
version, canonical tool names, skill resource URI, feature flags, and the v2
discovery fields below, with no private state:

| Field | Meaning |
|---|---|
| `capabilities` | `["memory_v2"]` when the v2 memory surface is present. |
| `features` | The legacy eight feature flags plus `immediate_context`, `compact_context`, `changes_feed`, `capture_checkpoint`, `task_notes`, `find_related`, `record_feedback`, `topics`, `topic_summaries`, `review_consolidation`, `memory_stats`, and `hardened_identity`. |
| `limits` | Effective numeric bounds: `startup_bytes`, `compact_search_bytes`, `max_bytes`, `max_results`, `compact_results`, `checkpoint_items`, `task_note_bytes`, `task_note_ttl_s`, `find_related_max_results`, `change_retention_s`, `detail_page_bytes`, `claim_body_bytes`, `evidence_object_bytes`. |
| `skill_digest` | SHA-256 over the exact UTF-8 bytes of the packaged worker skill including its final newline. |
| `mentor_uri` / `mentor_digest` | `knowlageMCP://mentor` and the SHA-256 digest of the packaged mentor skill. |
| `startup_instructions` | The client startup block documented in [skills.md](skills.md). |

All added discovery fields have empty or null defaults, so older clients see
the original response fields unchanged. The gateway accepts a client whose
protocol **major** equals the server major; minor releases within a major add
fields without changing existing semantics. Unknown or malformed versions are
rejected, not guessed.

Clients may send `X-Knowlage-Protocol: <major.minor>` on any HTTP request. The
gateway validates it on `POST /v1/bridge/register` and
`POST /v1/tools/{tool}`:

- absent header: accepted, for clients that predate negotiation;
- same major: accepted;
- different major, empty value, or malformed value: HTTP 400 with
  `{"ok": false, "error": {"code": "INVALID_ARGUMENT", "message": "...",
  "details": {"client_protocol": "...", "server_protocol": "..."}}}`.

The stdio bridge sends its `PROTOCOL_VERSION` on every gateway request.

## MCP tools (the full set)

`TOOL_NAMES` holds 25 canonical names: the original 15 plus the ten memory-v2
tools. `ALL_TOOL_NAMES` adds the bounded `upload_evidence` helper, so both MCP
transports serve 26 names. The stdio bridge also provides `get_evidence_text`
using the gateway's authenticated evidence-download route. `get_protocol_info`
reports the canonical 25 names in its `tool_names` field and the transport
catalogue covers 27 names in total. Every authenticated tool takes an optional
`actor_handle` argument (see multiplexing below). Tool results are a single JSON
text block.

### Original tools

| Tool | Arguments | Response |
|---|---|---|
| `get_protocol_info` | none | `ProtocolInfo` with the additive v2 discovery fields. |
| `register_agent` | `mode` (`root`\|`child`), `ticket?`, `label?`, `model?`, `provider?`, `task?` | `Registration` (actor handle, agent IDs, session ID, expiry, grants). The session token is held by the bridge and never returned. |
| `delegate_child` | `ttl?` (duration, default from `[identity] child_ticket_lifetime`) | `Delegation` (one-time ticket, parent and root IDs, expiry). |
| `request_mentor` | `namespace`, `scopes[]` | `MentorRequest` (request ID, comparison code, `pending` state, expiry). |
| `enrollment_status` | `request_id` | `MentorRequest` (current state, `approved_at` when approved). Only the caller's own request is inspectable. |
| `get_context` | `task?`, `scope?`, and in v2 `mode?` (`immediate`\|`verified`), `format?` (`compact`), `max_bytes?`, `topic_ids[]` | Legacy call without `mode`: `ContextBundle` (published-only). With `mode`: `CompactContextBundle` with `results`, `namespaces`, `watermark`, `truncation`, `warnings`, budget fields, and retrieval metadata. Supplying `format`, `max_bytes`, or `topic_ids` without `mode` returns `INVALID_ARGUMENT`. |
| `search` | `query`, `filters?` (namespace, kinds, lifecycle, evidence_class, tags, scope, include_candidates, author_agent_id), `max_results?`, `max_bytes?`, `cursor?` | `SearchResponse` (results with entry/revision IDs, snippets, scope, evidence label, score, time, and `selection_reasons`; total; truncated flag; opaque `next_cursor`; `approx_bytes`; `estimated_tokens` with `token_estimate_method`). |
| `get_entry` | `entry_id`, `revision_id?`, `page?`, `cursor?` | Bounded `EntryDetail` page: full revision fields, sources, evidence references, attached reviews, history on request. Explicit IDs retrieve historical or expired rows with labels; normal recall excludes them. |
| `record` | `namespace`, `entry`, `idempotency_key?` | The stored entry (`dedupe` may return an existing entry ID). |
| `propose_revision` | `entry_id`, `expected_revision`, `entry`, `idempotency_key?` | The new candidate revision in `entry` plus `pending_revision_id`; `entry.current_revision_id` keeps naming the served revision; `REVISION_CONFLICT` when stale. |
| `record_outcome` | `outcome`, `task_label?`, `revision_ids[]`, `notes?`, `idempotency_key?` | The stored outcome. |
| `review_next` | `filters?` | A leased `ReviewJob` or an empty-queue report. |
| `submit_review` | `entry_id`, `revision_id`, `result` (`supports`\|`contradicts`\|`inconclusive`\|`duplicate`\|`out_of_scope`), `method`, `job_id?`, `lease_id?`, `evidence?`, `conditions?`, `limitations?`, `evidence_class?`, `idempotency_key?` | `SubmitReviewResult`: `review_id`, `entry_id`, `revision_id`, `lifecycle`, `evidence_class`, `published`, `job_state`, `entry_current_revision_id`. |
| `session_close` | none | `{closed: true}`; releases leases and revokes the session. |
| `get_usage_skill` | none | `{uri, text, truncated, digest}` for the packaged worker skill, bounded by `limits.detail_page_bytes`. The full skill is also the MCP resource `knowlageMCP://skill`. |
| `upload_evidence` | `text`, `media_type?` (default `text/plain`), `name?` | `{evidence_id, sha256, size_bytes, media_type, redacted, name, agent_id}`. UTF-8 text only, capped at `limits.evidence_object_bytes` and counted against the evidence quota. |
| `get_evidence_text` (stdio bridge only) | `evidence_id` | At most 12,000 bytes of UTF-8 text, `media_type`, `preview_bytes`, and `truncated`. Uses the same authorization check as `GET /v1/bridge/evidence/{evidence_id}`; rejects binary objects. |

### Memory v2 tools

| Tool | Arguments | Response |
|---|---|---|
| `search_compact` | `query`, `filters?`, `mode?` (`strict`\|`applicable`\|`exploratory`, default `applicable`), `max_results?`, `max_bytes?`, `cursor?` | `CompactSearchResponse`: `results[]` (`CompactResult`), `next_cursor?`, `incomplete?`, `incomplete_reason?`, `approx_bytes`, `estimated_tokens`, `token_estimate_method`, `retrieval_backend`, `semantic_used?`, `reranked?`, `index_generation?`, `warnings?`. |
| `changes_since` | `watermark` (max 512 chars), `max_bytes?` | `ChangesSinceResponse`: `events[]`, `watermark`, `more`, plus `approx_bytes`, `estimated_tokens`, and `token_estimate_method`. Events carry `action`, `entry_id?`, `revision_id?`, `lifecycle?`, `evidence_class?`, `claim?`, `scope?`, `conditions?`, `warnings?`. Removal events carry IDs only. |
| `capture_checkpoint` | `namespace`, `event` (1..128 chars), `items` (1..3), `idempotency_key?` | `CaptureCheckpointResult`: `items[]` with `action` (`created` or `duplicate`), `entry_id`, `revision_id`, `lifecycle`, `evidence_class`; `idempotent`. An omitted key gets a generated key, so supply a stable key for strict replay semantics. |
| `save_task_note` | `namespace`, `text` (max 1000 UTF-8 bytes), `ttl_s?` (1..1,209,600; default 14 days) | `TaskNoteView`: `note_id`, `namespace`, `text`, `created_at`, `expires_at`. |
| `get_task_notes` | `namespace?` | `TaskNotesResponse`: `notes[]`. Only active notes owned by the caller's task family are returned. |
| `find_related` | `namespace`, `claim`, `scope?`, `topics[]`, `max_results?` (1..5, default 5) | `FindRelatedResponse`: `hints[]` with `kind` (`duplicate`, `possible_overlap`, `conflict`), `entry_id`, `revision_id`, `title`, `claim?`, `lifecycle`, `evidence_class`, `warnings?`. Hints are advisory and never merge or alter entries. |
| `record_feedback` | `revision_id`, `feedback` (`essential`\|`helpful`\|`irrelevant`\|`misleading`\|`outdated`\|`contradicted`), `reason?` (max 64-char code), `estimated_time_saved_minutes?`, `idempotency_key?` | `FeedbackResult` plus compatibility key: `feedback_id`, `revision_id`, `category`, `feedback`, `effective`, `idempotent`. One effective vote per task family and revision. |
| `get_topic` | `namespace`, `slug`, `scope?`, `max_bytes?` | `TopicView`: `topic_id`, `namespace`, `slug`, `display_name`, `aliases[]`, `statements[]`, `generation`, `truncated`, budget fields, `warnings`. Statements carry `line_id`, `statement`, `scope`, `status` (`ready`\|`stale`\|`blocked`), `revision_ids[]`, `lifecycle_warnings[]`, freshness fields, `evidence_class`, `conditions?`. |
| `review_consolidate` | `operation` (`summarize`\|`duplicate`\|`correction`\|`specialization`\|`generalization`), `namespace`, `source_revision_ids[]` (1..50), `scope?`, `proposed_claim?`, `proposed_summary_lines[]`, `rationale`, `idempotency_key?` | `ConsolidationResult`: `proposal_id`, `entry_id?`, `revision_id?`, `job_id?`, `state`. Mentor-only; creates a candidate or draft for independent review and never publishes. |
| `get_memory_stats` | `days?` (1..365, default 30), `namespaces[]` | `{window_days, generated_at, namespaces, metrics, suppressed_groups, warnings}`. Operator-only; a normal agent receives `FORBIDDEN`. |

### Checkpoint item payload

Each `capture_checkpoint` item wraps an `EntryPayload`:

- `entry`: `EntryPayload` as for `record`.
- `importance?`: 1..5 (default 3).
- `scope_mode?`: `exact` or `explicit`; `explicit` requires at least one
  `applies_all` dimension; a dimension cannot be both concrete and in
  `applies_all`.
- `applies_all[]`: declared broad dimensions.
- `review_after?`: soft freshness timestamp.
- `topics[]`: up to 16 namespace-local topic references.
- `entry_id?` and `expected_revision?`: supplied together to make this item a
  candidate correction tied to an existing entry.
- `links[]`: explicit provenance references.

Batches are atomic per namespace. Validation, evidence ownership, and quota
checks run before any insert. Four items return `INVALID_ARGUMENT` and roll
back. Identical semantic fingerprints inside one batch resolve
deterministically to a `duplicate` action with no extra quota charge.

### Memory v2 retrieval semantics

`search_compact` evaluates the canonical database before ranking and byte
fitting:

- **Scope modes.** `strict` preserves legacy exact scope matching. `applicable`
  matches concrete constraints and explicit `applies_all` declarations, and
  admits stored constraints for query dimensions the caller left unspecified as
  qualified results. `exploratory` also admits unknown stored dimensions as
  clearly qualified leads. Known mismatches are excluded in every mode.
- **Validity.** Time intervals are half-open `[valid_from, valid_until)` in UTC.
  Hard-expired entries stay out of normal recall and remain reachable by
  explicit ID with an expired label.
- **Trust labels.** Candidates appear immediately with `lifecycle: candidate`
  and `evidence_class: unverified`. Pending corrections appear alongside the
  published revision; they never replace it until reviewed. Conflicts are kept
  as a pair or warning even under a small budget.
- **Ranking.** Fixed weights R (relevance) 0.45, A (applicability) 0.20,
  E (evidence) 0.15, I (importance) 0.08, F (freshness) 0.07, U (usefulness)
  0.05, configurable in `[retrieval.weights]`. Ties break on exact identifier,
  latest verification, and a stable revision ID.
- **Budgets.** The final serialized MCP envelope counts against `max_bytes`.
  Whole results, then shortened complete statements, then ID-only deferred rows
  are tried in order. A budget below the minimal envelope floor returns
  `INVALID_ARGUMENT` with `details.min_bytes` before searching. Exhausted work
  ceilings set `incomplete: true` and `incomplete_reason`; absence is never
  reported as truth.
- **Pagination.** `next_cursor` refers to a bounded, expiring server-side
  snapshot. Expiry, query mismatch, revocation, grant change, or epoch rotation
  returns `CURSOR_RESTART`.
- **Response fields.** Empty optional fields are omitted from serialized
  compact rows. `approx_bytes`, `estimated_tokens`, and
  `token_estimate_method` always describe the actual returned envelope.
  `token_estimate_method` is
  `"utf8_bytes_div_4 (estimate, not a tokenizer count)"`.

`get_context` in `immediate` mode returns relevant candidates, pending
corrections, and published revisions within the budget. In `verified` mode it
returns published revisions only and warns when a pending correction exists.
The returned `watermark` is minted in the same read snapshot as the results.
Page size defaults to `retrieval.compact_max_results` (5); the default startup
budget is `retrieval.startup_bytes` (2000) and the hard response cap is
`retrieval.max_bytes` (8000).

`get_topic` serves only current-generation lines whose source revisions are
still readable, published, unexpired, non-forgotten, and non-disputed. Stale
or invalidated generations are blocked at read time and never served.

## Entry payload and write rules

The `entry` payload for `record`, `propose_revision`, and checkpoint items is
`EntryPayload`: `kind` (one of `preference`, `instruction`, `decision`,
`observation`, `hypothesis`, `procedure`, `failure`, `task_summary`), `title`,
`claim`, `conditions?`, `expected_result?`, `limitations?`, `tags[]`, `scope`
(`repository`, `project`, `version`, `commit`, `compiler`, `backend`, `host`),
`observed_at`, `valid_from?`, `valid_until?`, `last_verified_at?`,
`source_role`, `evidence_class`, `sensitivity`, `sources[]`, `evidence[]`,
`contributors[]`. Unknown keys are rejected.

An agent write cannot self-declare verification. `record` stores the
`candidate` lifecycle and `unverified` evidence class unless the caller holds
the operator role, and `propose_revision` always stores a candidate revision
with `unverified` and no `last_verified_at`. That rule keeps a self-declared
class from raising retrieval rank or review priority.

A write never discards a requested value silently. When `evidence_class`,
`lifecycle`, or `last_verified_at` cannot be stored as requested, the write
proceeds and `warnings` carries one entry per affected field, naming the field,
the requested value, and the stored value:

- `lifecycle downgraded from 'published' to 'candidate': an agent write stays a
  candidate until an independent reviewer promotes it`
- `last_verified_at downgraded from '2026-01-02T03:04:05.000000Z' to 'null': an
  agent write cannot declare its own verification time`
- `evidence_class downgraded from 'reproduced' to 'unverified': agent writes
  stay unverified until an independent review sets the class`

The downgrade appears on the write response and is stored with the idempotent
response, so a retry reports the same downgrades. `get_entry` reports stored
values only. Attached `evidence` references are stored either way.

`propose_revision` returns the new candidate revision in `entry`, sets
`created: true`, and puts the new revision ID in `pending_revision_id`. The
revision is not served: `entry.current_revision_id` still names the previous
revision, `entry.history` marks the new revision `is_current: false`, and
`warnings` states that the revision is pending. Independent review and
promotion is the only way the correction becomes current.

An evidence reference accepts `sha256`, `size_bytes`, `media_type`, `name`, and
`redacted` beside `evidence_id`. The gateway stores the metadata and the
caller-supplied `name` when the object is attached and returns the same values
from `record`, `propose_revision`, and `get_entry`. An omitted `name` leaves a
previously recorded name in place.

An evidence object is single-attachment. Once a revision attaches an evidence
object, another revision that names the same `evidence_id` is rejected with
`INVALID_ARGUMENT` (`evidence object is already attached to another revision`).
Objects are content-addressed, so one object has one stored name and one owning
revision.

Scope values are trimmed and case-folded for `repository`, `project`,
`version`, `compiler`, `backend`, and `host`; `commit` preserves exact case.
Applicability matching normalizes the same dimensions and rejects contradictory
exact/broad encodings.

## Error envelope and codes

Failed operations return, over HTTP:

```json
{"ok": false, "error": {"code": "...", "message": "...", "retry_after_s": 5, "details": {}}}
```

and over MCP as a single JSON text block with the same shape. Messages are
safe to show; they never contain tokens or host paths, and no stack traces are
returned.

| Code | Meaning | Retry hint |
|---|---|---|
| `AUTH_REQUIRED` | No valid session, or actor handle missing/ambiguous on a multiplexed connection | Re-run `register_agent`; supply `actor_handle` when more than one actor is active |
| `SESSION_EXPIRED` | The session passed its idle or absolute expiry | Re-register |
| `APPROVAL_PENDING` | Mentor enrollment requested but not yet approved | Poll `enrollment_status` with backoff |
| `FORBIDDEN` | Authorized, but not allowed by namespace role, including non-operator `get_memory_stats` and hardened anonymous enrollment | Do not retry; check grants or identity configuration |
| `INVALID_ARGUMENT` | Payload failed validation, unknown key, bad field, or budget below the minimal envelope | Fix the payload; use `details.min_bytes` when present |
| `REVISION_CONFLICT` | `expected_revision` is stale | Re-read the entry, compare, then submit a fresh proposal only if still needed |
| `RATE_LIMITED` | Registration or request rate limit | Honor `retry_after_s` with bounded backoff |
| `BUDGET_EXCEEDED` | Per-hour write budget, mentor item budget, note or evidence byte bound exhausted | Stop or wait for the budget window |
| `STORAGE_FULL` | Evidence quota or disk space exhausted | Trim evidence or raise the quota; do not retry unchanged |
| `REVIEW_INELIGIBLE` | Reviewer family, lease, grant, or revision check failed at submission | Do not retry; another eligible reviewer or the operator must act |
| `BACKEND_UNAVAILABLE` | An optional backend or hardened identity provider is unavailable | Core reads/writes continue unless identity verification is required |
| `NOT_FOUND` | ID does not exist or is not visible to this session | Verify the ID and scope |
| `CONFLICT` | Generic state conflict, competing approval CAS, or changed idempotent payload | Re-read state; do not retry unchanged |
| `CURSOR_RESTART` | Change watermark or compact page cursor cannot resume after expiry, revocation, grant change, epoch rotation, or query mismatch | Non-retryable; discard cached claims, clear cursors, and refresh context |
| `STALE_SNAPSHOT` | A read snapshot or topic generation is stale | Non-retryable; restart paging and re-read authoritative state |
| `INTERNAL` | Unexpected server fault | Report; do not retry in a loop |

Error details include safe action hints when relevant: `CURSOR_RESTART` adds
`restart: true` and `action: "refresh_context"` with `retryable: false`;
`STALE_SNAPSHOT` adds `action: "restart_paging"` with `retryable: false`;
`REVISION_CONFLICT` adds `action: "reread_and_compare"` with `retryable: false`;
`RATE_LIMITED` marks `retryable: true`.

Idempotent retries require the same key and identical payload. A post-commit
timeout replay returns the same authorized result and IDs once; a changed
payload or scope returns `CONFLICT`. Never report success before commit. Stop
writes on exhausted budgets. On session expiry stop using the handle and
register afresh when authorized. Never expose stored credentials.

### Argument validation and the envelope

The MCP SDK validates tool arguments against each tool's JSON schema before the
handler runs. Malformed arguments, including missing required fields, wrong
types, and unknown properties, are rejected there and surface as an MCP tool
error with `isError` set. They do not produce a `{"ok": ...}` envelope. The
envelope applies to calls that pass schema validation and reach the service
layer, where domain validation can still return `INVALID_ARGUMENT`. The HTTP
`POST /v1/tools/{tool}` route validates the same typed models and returns the
envelope with the mapped HTTP status.

### Bounded search and context totals

Legacy `search` and `get_context` gather at most 100 candidates before ranking
and filtering. Their `total` value and `next_cursor` reflect that bounded
candidate pool, not every database match. Compact paths use bounded per-lane
pools and report `incomplete` plus `incomplete_reason` when a work ceiling stops
the response. Narrow the query or add filters when you need coverage beyond the
pool.

### Search response annotations

`SearchResponse`, `ContextBundle`, `CompactContextBundle`, and
`CompactSearchResponse` carry `estimated_tokens` and `token_estimate_method`.
The number is `ceil(serialized_utf8_bytes / 4)` of the JSON payload actually
returned, after the byte budget has dropped or shortened results. It is an
estimate derived from bytes, not a tokenizer count; the method string says so.
`approx_bytes` is the hard transport bound.

Each legacy `SearchResult` carries `selection_reasons`: at most five short,
concrete strings explaining why that row was returned. A reason appears only
when it is true for the row. The current vocabulary is `published`,
`scope matches query`, `exact identifier match`, `fts match`,
`evidence: <class>`, `contradiction visible`, `candidate low trust`,
`semantic match`, and `duplicate lineage merged`.

### Semantic retrieval metadata and fail-open warnings

All search and context responses carry:

| Field | Meaning |
|---|---|
| `retrieval_backend` | `fts5` when only the canonical lexical index answered, `hybrid` when an optional vector index contributed candidates. |
| `semantic_used` | True when the query was embedded and the vector index was queried. |
| `reranked` | True when an optional bounded reranker reordered the already authorized result set. |
| `index_generation` | The derived vector index generation that answered, or null. |
| `warnings` | Response-level warnings, preserved under byte-budget truncation. |

Semantic retrieval is optional and fail-open. Lexical results remain
canonical. When the embedding or vector backend is unavailable, misconfigured,
times out within `retrieval.semantic_timeout_s`, or returns a dimension
mismatch, the response still succeeds with `retrieval_backend="fts5"` and a
warning such as `semantic backend unavailable: BACKEND_UNAVAILABLE`. Stale
vector hits that point to superseded, unreadable, invalid, or forgotten
revisions are dropped before ranking, even when a reranker places them first.
A configured remote embedding provider is an explicit operator decision, so
semantic search runs even when `integrations.embedding.allow_private_text` is
false. Query text is sent to the configured embedding endpoint on every
semantic search. `allow_private_text` gates indexing: personal and private
namespace content is embedded and indexed only when it is true.

## HTTP bridge API

The agent-facing HTTP surface. JSON bodies are capped at
`server.max_request_bytes`; the raw evidence upload is bounded separately by
`limits.evidence_object_bytes`, so a 256 KiB evidence object fits even when the
generic JSON cap is smaller. Security middleware enforces the body cap, the
`Host` allowlist, and `Origin` rejection before routing; there is no directory
serving.

| Endpoint | Auth | Body | Response |
|---|---|---|---|
| `GET /v1/health` | none | - | `{status, version, protocol_version, schema_version, uptime_s}` with the original exact keys. |
| `GET /v1/protocol` | none | - | Protocol discovery: `name`, `version`, `protocol_version`, `schema_version`, `tool_names`, `resource_uri`, `features`, `capabilities`, `limits`, `skill_digest`, `mentor_uri`, `mentor_digest`, `startup_instructions`. |
| `POST /v1/bridge/register` | none | `{mode: "root"\|"child", ticket?, label?, model?, provider?, task?}` | `{session_token, actor_handle, agent_id, root_agent_id, session_id, expires_at, grants: [{namespace, role}]}`. In hardened mode the request must arrive through the verified trusted transport with a principal header. |
| `POST /v1/bridge/mentor` | Bearer | `{namespace, scopes: []}` | `{request_id, code, state, namespace, scopes, expires_at, approved_at?}`. `request_id` is the credential for approval; `code` is a short human comparison string for operator verification only and is never an approval credential. |
| `GET /v1/bridge/enrollment/{request_id}` | Bearer | - | `{request_id, state, approved_at?}` |
| `POST /v1/tools/{tool}` | Bearer | the tool arguments | `{"ok": true, "data": ...}` or the error envelope. Authorization runs before dispatch; unknown or bridge-only tool names return 404. |
| `POST /v1/bridge/evidence` | Bearer, raw bytes, `Content-Type`, `X-Evidence-Name` | raw bytes, capped at `limits.evidence_object_bytes` (256 KiB default), not at `server.max_request_bytes` | `{evidence_id, sha256, size_bytes, redacted}` |
| `GET /v1/bridge/evidence/{evidence_id}` | Bearer | - | raw bytes; 404 when missing or not authorized |
| `POST /v1/bridge/close` | Bearer | - | `{closed: true}` |

HTTP status mapping: `INVALID_ARGUMENT` 400/422, `AUTH_REQUIRED` and
`SESSION_EXPIRED` 401, `FORBIDDEN`, `APPROVAL_PENDING`, and `REVIEW_INELIGIBLE`
403, `NOT_FOUND` 404, `CONFLICT`, `REVISION_CONFLICT`, `CURSOR_RESTART`, and
`STALE_SNAPSHOT` 409, `RATE_LIMITED` 429 with `Retry-After`, `BUDGET_EXCEEDED`
413/400, `STORAGE_FULL` 507, `BACKEND_UNAVAILABLE` 503, and `INTERNAL` 500.

### Bearer token flow

1. `POST /v1/bridge/register` returns a session token (an opaque 32-byte
   secret). The gateway stores only its SHA-256 hash and never logs the token.
2. Every subsequent agent request sends `Authorization: Bearer <token>`. The
   gateway compares the hash in constant time.
3. `POST /v1/bridge/close` (or expiry, revocation, or a gateway restart) ends
   the session. A revoked token replayed later fails with
   `SESSION_EXPIRED`/`AUTH_REQUIRED`.
4. The bridge holds the token in memory only. It is never written to config
   files, never logged, and never returned in MCP tool results.

### Direct MCP endpoint and a session-id caveat

The gateway also serves the MCP Streamable HTTP protocol at `/mcp`. A client
can connect directly with its own HTTP client, sending the bearer header on
every request. Two caveats apply:

- A protocol session ID (the MCP transport session identifier) is not an
  authentication credential. It only routes messages to a transport session;
  authorization always comes from the bearer token and the service-layer ACLs.
- Direct-MCP clients usually cannot update request headers mid-session: the
  `Authorization` header is fixed when the client session is created, so a
  token obtained by registering later in the same session cannot be attached
  to it. The stdio bridge remains the recommended path because it performs the
  registration handshake internally and forwards every call with the current
  credentials while keeping the secret out of model-visible results. Native
  HTTP clients that need mid-session credential changes require a documented,
  client-side handshake adapter. Application registration is not an
  implementation of the full MCP OAuth specification.

### Registration over `/mcp` and the direct-token flag

By default (`[server] direct_mcp_registration_token = false`), calling
`register_agent` over `/mcp` registers the agent and returns identity metadata
(`agent_id`, `root_agent_id`, `session_id`, `actor_handle`, `expires_at`,
`grants`) plus `credential` with `mode: "bridge_required"` and a
`handshake_url`; the session token is never returned. The agent must use the
stdio bridge, or a client-side handshake adapter that calls the HTTP register
endpoint, to obtain credentials. When the operator sets
`direct_mcp_registration_token = true`, the response instead carries
`session_token` and `credential.mode: "direct"`; the value is returned once,
never logged, and exists solely for a client-side adapter that can install the
bearer header on its own MCP connection.

## Resources and skill delivery

- `knowlageMCP://skill` serves the packaged worker skill. `get_usage_skill`
  returns the same text plus `uri`, `truncated`, and `digest`.
- `knowlageMCP://mentor` serves the packaged mentor skill. `get_protocol_info`
  reports its URI and digest.
- MCP server instructions carry the startup block plus a pointer to the skill
  resource.
- The stdio bridge serves its locally installed skill copies. It fetches
  `/v1/protocol`, compares digests, adds a discrepancy warning when they differ,
  and keeps the local copy for that session. Upgrade the bridge and restart it
  to refresh stale client instructions.

## Legacy and upgraded clients

Negotiation is additive. An upgraded client checks `capabilities` for
`memory_v2`, reads `features` and `limits`, and selects the v2 calls it can use.
A legacy client keeps working without any new arguments:

- `get_context` without `mode` returns the original published-only bundle.
- `search` keeps its response shape and candidate labeling.
- `register_agent`, `record`, `propose_revision`, `submit_review`, and the
  review flow keep their arguments and envelopes.
- Old clients that never send `X-Knowlage-Protocol` remain accepted. A client
  with the same protocol major and an older minor is accepted.

The worker skill spells out the fallback for older bridges: use the original
`get_context` arguments and one focused `search` when immediate mode is
unsupported; use `record` or `propose_revision` when `capture_checkpoint` is
unsupported; use focused search when `changes_since` or `find_related` is
unsupported; use `propose_revision` with explicit lineage when
`review_consolidate` is unsupported. Do not send v2-only `get_context` fields
without `mode`, because the current gateway rejects that combination with
`INVALID_ARGUMENT`.

## Actor handle multiplexing

- Each registered actor on a bridge connection receives an opaque,
  connection-local `actor_handle`.
- When exactly one actor is active on a connection, `actor_handle` may be
  omitted from tool calls.
- When more than one actor is active, `actor_handle` is required; a missing or
  ambiguous handle fails closed with `AUTH_REQUIRED`.
- `register_agent` on an already-registered connection adds another actor and
  never overwrites an existing one.
- There is no mutable global "current agent". Actor handles are routing
  capabilities, not a protection against two logical agents sharing one
  process or context.
- Over HTTP the actor handle travels in the `X-Actor-Handle` header; over MCP
  it is an argument.

## What is and is not on the wire

The agent TCP surface exposes only health, protocol discovery, the MCP endpoint,
bridge registration, bounded tools, and bounded evidence upload/download. It
does not expose administration, approval, backup destination selection, raw
filesystem access, or SQL execution. All of that lives behind the Unix admin
socket (see [operations.md](operations.md)), which is authenticated by peer uid,
not by a token copied into containers.
