# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Ordered SQL schema migrations.

Never edit an applied migration. Append a new ``(version, description, sql)``
tuple and raise :data:`MAX_VERSION` accordingly. The FTS table is maintained by
the knowledge layer, not by SQLite triggers.
"""

from __future__ import annotations

#: Tables appended to migration 4 after its initial schema-4 layout. Each
#: entry is ``(name, CREATE TABLE IF NOT EXISTS statement)``. ``Database.migrate``
#: recreates any missing entry so databases already at schema version 4 pick
#: them up without changing the protocol schema version.
V4_TABLES: tuple[tuple[str, str], ...] = (
    (
        "page_snapshots",
        """CREATE TABLE IF NOT EXISTS page_snapshots (
    handle_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    query_hash TEXT NOT NULL,
    revision_ids TEXT NOT NULL,
    offset INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    db_epoch TEXT NOT NULL,
    grant_generation TEXT NOT NULL,
    filters_json TEXT NOT NULL,
    scope_match TEXT NOT NULL,
    lifecycles_json TEXT NOT NULL,
    namespaces_json TEXT NOT NULL,
    query_text TEXT NOT NULL,
    topic_ids_json TEXT NOT NULL DEFAULT '[]'
)""",
    ),
    (
        "entry_identifiers",
        """CREATE TABLE IF NOT EXISTS entry_identifiers (
    token TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    field TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (token, revision_id)
) WITHOUT ROWID""",
    ),
)

#: Columns added to migration-4 tables after the initial layout. Each entry is
#: ``(table, column, ALTER TABLE ADD COLUMN statement)``. ``Database.migrate``
#: applies missing entries to existing schema-4 databases before creating the
#: indexes that may depend on them.
V4_COLUMNS: tuple[tuple[str, str, str], ...] = (
    (
        "discovery",
        "claim_norm",
        "ALTER TABLE discovery ADD COLUMN claim_norm TEXT NOT NULL DEFAULT ''",
    ),
    (
        "topics",
        "parent_topic_id",
        "ALTER TABLE topics ADD COLUMN parent_topic_id TEXT REFERENCES topics(topic_id) ON DELETE SET NULL",
    ),
    (
        "topics",
        "generation",
        "ALTER TABLE topics ADD COLUMN generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0)",
    ),
)

#: Views appended to migration 4. ``Database.migrate`` recreates missing views.
V4_VIEWS: tuple[tuple[str, str], ...] = (
    (
        "migration_quarantine",
        """CREATE VIEW IF NOT EXISTS migration_quarantine AS
SELECT object_type, object_id, reason, details, created_at
FROM quarantine_records""",
    ),
)

#: Performance indexes appended to migration 4. ``Database.migrate`` also
#: creates any missing entries so databases already at schema version 4 pick
#: them up without changing the protocol schema version.
V4_PERFORMANCE_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "idx_agents_root",
        "CREATE INDEX IF NOT EXISTS idx_agents_root ON agents(root_agent_id)",
    ),
    (
        "idx_entry_revisions_candidate_created",
        "CREATE INDEX IF NOT EXISTS idx_entry_revisions_candidate_created "
        "ON entry_revisions(created_at) WHERE lifecycle = 'candidate'",
    ),
    (
        "idx_entry_revisions_candidate_author_created",
        "CREATE INDEX IF NOT EXISTS idx_entry_revisions_candidate_author_created "
        "ON entry_revisions(author_agent_id, created_at) WHERE lifecycle = 'candidate'",
    ),
    (
        "idx_entry_revisions_content_hash",
        "CREATE INDEX IF NOT EXISTS idx_entry_revisions_content_hash ON entry_revisions(content_hash)",
    ),
)

#: Indexes appended to migration 4 after the initial schema-4 layout, including
#: the ``page_snapshots``, performance and ``entry_identifiers`` indexes.
#: ``Database.migrate`` recreates any missing entry.
V4_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "idx_page_snapshots_expires",
        "CREATE INDEX IF NOT EXISTS idx_page_snapshots_expires ON page_snapshots(expires_at)",
    ),
    (
        "idx_page_snapshots_agent",
        "CREATE INDEX IF NOT EXISTS idx_page_snapshots_agent ON page_snapshots(agent_id, expires_at)",
    ),
    *V4_PERFORMANCE_INDEXES,
    (
        "idx_topics_parent_topic",
        "CREATE INDEX IF NOT EXISTS idx_topics_parent_topic ON topics(parent_topic_id)",
    ),
    (
        "idx_entry_identifiers_revision",
        "CREATE INDEX IF NOT EXISTS idx_entry_identifiers_revision ON entry_identifiers(revision_id, token)",
    ),
    (
        "idx_entry_identifiers_entry",
        "CREATE INDEX IF NOT EXISTS idx_entry_identifiers_entry ON entry_identifiers(entry_id)",
    ),
)


def _v4_supplemental_sql() -> str:
    statements = [statement for _, statement in V4_TABLES]
    statements.extend(statement for _, statement in V4_VIEWS)
    statements.extend(statement for _, statement in V4_INDEXES)
    return "".join(f"{statement};\n" for statement in statements)


MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        "initial schema: identity, knowledge, evidence, review, audit, FTS5",
        """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE namespaces (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    description TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE agents (
    agent_id TEXT PRIMARY KEY,
    root_agent_id TEXT NOT NULL,
    parent_agent_id TEXT,
    label TEXT,
    model TEXT,
    provider TEXT,
    task TEXT,
    enrollment_mode TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    root_agent_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    actor_handle TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    idle_expires_at TEXT NOT NULL,
    absolute_expires_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE grants (
    grant_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    namespace TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT
);

CREATE TABLE delegation_tickets (
    ticket_id TEXT PRIMARY KEY,
    parent_agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    root_agent_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE mentor_requests (
    request_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    namespace TEXT NOT NULL,
    code TEXT NOT NULL,
    scopes TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT
);

CREATE TABLE entries (
    entry_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL REFERENCES namespaces(name),
    created_at TEXT NOT NULL,
    created_by_agent_id TEXT NOT NULL,
    current_revision_id TEXT
);

CREATE TABLE entry_revisions (
    revision_id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE RESTRICT,
    prev_revision_id TEXT REFERENCES entry_revisions(revision_id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    claim TEXT NOT NULL,
    conditions TEXT,
    expected_result TEXT,
    limitations TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    scope TEXT NOT NULL DEFAULT '{}',
    observed_at TEXT NOT NULL,
    valid_from TEXT,
    valid_until TEXT,
    last_verified_at TEXT,
    author_agent_id TEXT NOT NULL,
    author_root_id TEXT NOT NULL,
    contributors TEXT NOT NULL DEFAULT '[]',
    source_role TEXT NOT NULL,
    evidence_class TEXT NOT NULL,
    sensitivity TEXT NOT NULL DEFAULT 'normal',
    lifecycle TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE sources (
    source_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    role TEXT NOT NULL,
    identity TEXT,
    uri TEXT,
    snapshot_hash TEXT,
    trust TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE evidence_objects (
    evidence_id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    size_bytes INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    redacted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    revision_id TEXT REFERENCES entry_revisions(revision_id) ON DELETE SET NULL
);

CREATE TABLE provenance_edges (
    edge_id TEXT PRIMARY KEY,
    from_revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    to_revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    relation TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE reviews (
    review_id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    reviewer_agent_id TEXT NOT NULL,
    reviewer_root_id TEXT NOT NULL,
    result TEXT NOT NULL,
    method TEXT NOT NULL,
    evidence TEXT,
    conditions TEXT,
    limitations TEXT,
    lease_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE review_jobs (
    job_id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    priority REAL NOT NULL,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_id TEXT,
    lease_expires_at TEXT
);

CREATE TABLE task_outcomes (
    outcome_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
    session_id TEXT NOT NULL,
    task_label TEXT,
    outcome TEXT NOT NULL,
    revision_ids TEXT NOT NULL DEFAULT '[]',
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE audit_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor_agent_id TEXT,
    action TEXT NOT NULL,
    object_type TEXT,
    object_id TEXT,
    details TEXT
);

CREATE TABLE idempotency_records (
    key TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE deletion_ledger (
    object_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    deleted_at TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (object_type, object_id)
);

CREATE INDEX idx_entries_namespace_current ON entries(namespace, current_revision_id);
CREATE INDEX idx_entries_namespace ON entries(namespace);
CREATE INDEX idx_sessions_token_hash ON sessions(token_hash);
CREATE INDEX idx_grants_agent_namespace ON grants(agent_id, namespace);
CREATE UNIQUE INDEX idx_grants_live_unique ON grants(agent_id, namespace, role) WHERE revoked_at IS NULL;
CREATE INDEX idx_mentor_requests_session_state ON mentor_requests(session_id, state);
CREATE INDEX idx_entry_revisions_entry_created ON entry_revisions(entry_id, created_at);
CREATE INDEX idx_reviews_revision ON reviews(revision_id);
CREATE INDEX idx_review_jobs_state_priority ON review_jobs(state, priority DESC, created_at);
CREATE INDEX idx_sources_revision ON sources(revision_id);
CREATE INDEX idx_provenance_from ON provenance_edges(from_revision_id);
CREATE INDEX idx_evidence_revision ON evidence_objects(revision_id);

CREATE VIRTUAL TABLE entry_fts USING fts5(
    entry_id UNINDEXED,
    revision_id UNINDEXED,
    title,
    claim,
    conditions,
    tags,
    tokenize='unicode61 remove_diacritics 2'
);
""",
    ),
    (
        2,
        "optional vector generations, derived index state, extraction proposals",
        """
CREATE TABLE index_generations (
    generation_id TEXT PRIMARY KEY,
    backend TEXT NOT NULL,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('building', 'ready', 'stale', 'failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (backend, model, dimensions, state)
);

CREATE TABLE entry_index_state (
    generation_id TEXT NOT NULL REFERENCES index_generations(generation_id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    backend TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    indexed_at TEXT NOT NULL,
    PRIMARY KEY (generation_id, revision_id)
);

CREATE TABLE extraction_proposals (
    proposal_id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    extractor TEXT NOT NULL,
    relation TEXT,
    subject TEXT,
    object TEXT,
    detail TEXT,
    state TEXT NOT NULL DEFAULT 'proposed',
    created_at TEXT NOT NULL
);

CREATE INDEX idx_index_generations_backend_state ON index_generations(backend, state);
CREATE INDEX idx_entry_index_state_revision ON entry_index_state(revision_id);
CREATE INDEX idx_extraction_proposals_entry_state ON extraction_proposals(entry_id, state);
""",
    ),
    (
        3,
        "persist the caller-supplied name of an attached evidence object",
        """
ALTER TABLE evidence_objects ADD COLUMN name TEXT;
""",
    ),
    (
        4,
        "persistence v2: revision policy, discovery, change feed, task notes, feedback, "
        "topics, summaries, outbox, counters, corroboration, quarantine and triggers",
        """
CREATE TABLE metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT OR IGNORE INTO metadata (key, value)
VALUES ('database_epoch', lower(hex(randomblob(16))));

CREATE TABLE revision_policy (
    revision_id TEXT PRIMARY KEY REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    applicability TEXT NOT NULL DEFAULT '{}',
    importance INTEGER NOT NULL DEFAULT 3 CHECK (importance BETWEEN 1 AND 5),
    scope_mode TEXT NOT NULL DEFAULT 'exact' CHECK (scope_mode IN ('exact', 'explicit', 'broad')),
    review_after TEXT,
    semantic_hash TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE discovery (
    revision_id TEXT PRIMARY KEY REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    entry_id TEXT NOT NULL REFERENCES entries(entry_id) ON DELETE CASCADE,
    namespace TEXT NOT NULL,
    slot TEXT NOT NULL CHECK (slot IN ('base', 'pending')),
    repository TEXT,
    project TEXT,
    version TEXT,
    commit_ref TEXT,
    compiler TEXT,
    backend TEXT,
    host TEXT,
    claim_norm TEXT NOT NULL DEFAULT '',
    valid_from TEXT,
    valid_until TEXT
);

CREATE TABLE change_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    namespace TEXT NOT NULL,
    entry_id TEXT,
    revision_id TEXT,
    action TEXT NOT NULL,
    committed_at TEXT NOT NULL
);

CREATE TABLE change_cursors (
    cursor_hash TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    root_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    filter_json TEXT NOT NULL,
    grant_generation TEXT NOT NULL,
    db_epoch TEXT NOT NULL,
    last_seq INTEGER NOT NULL CHECK (last_seq >= 0),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE task_notes (
    note_id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    task_binding TEXT NOT NULL,
    namespace TEXT NOT NULL REFERENCES namespaces(name),
    text TEXT NOT NULL CHECK (length(CAST(text AS BLOB)) <= 1000),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL CHECK (expires_at > created_at)
);

CREATE TABLE feedback (
    feedback_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    namespace TEXT NOT NULL,
    task_binding TEXT NOT NULL,
    root_id TEXT NOT NULL,
    category TEXT NOT NULL CHECK (
        category IN ('essential', 'helpful', 'irrelevant', 'misleading', 'outdated', 'contradicted')
    ),
    reason TEXT,
    estimated_time_saved_minutes INTEGER CHECK (
        estimated_time_saved_minutes IS NULL OR estimated_time_saved_minutes >= 0
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (root_id, task_binding, revision_id)
);

CREATE TABLE topics (
    topic_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL REFERENCES namespaces(name),
    slug TEXT NOT NULL CHECK (length(slug) > 0),
    display_name TEXT NOT NULL,
    parent_id TEXT REFERENCES topics(topic_id) ON DELETE SET NULL,
    parent_topic_id TEXT REFERENCES topics(topic_id) ON DELETE SET NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (namespace, slug)
);

CREATE TABLE revision_topics (
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    topic_id TEXT NOT NULL REFERENCES topics(topic_id) ON DELETE CASCADE,
    assigned_at TEXT NOT NULL,
    PRIMARY KEY (revision_id, topic_id)
);

CREATE TABLE summary_lines (
    line_id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES topics(topic_id) ON DELETE CASCADE,
    namespace TEXT NOT NULL DEFAULT '',
    generation INTEGER NOT NULL CHECK (generation >= 0),
    source_generation INTEGER NOT NULL DEFAULT 0,
    statement TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    scope TEXT NOT NULL DEFAULT '{}',
    conditions TEXT,
    weakest_evidence_class TEXT,
    lifetime_until TEXT,
    status TEXT NOT NULL DEFAULT 'current' CHECK (
        status IN ('current', 'ready', 'stale', 'invalidated', 'draft')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (topic_id, generation, ordinal)
);

CREATE TABLE summary_sources (
    line_id TEXT NOT NULL REFERENCES summary_lines(line_id) ON DELETE CASCADE,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    PRIMARY KEY (line_id, revision_id)
);

CREATE TABLE outbox (
    outbox_id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    revision_id TEXT REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    generation_id TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'leased', 'done', 'failed', 'dead')
    ),
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    next_attempt TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE counters (
    day TEXT NOT NULL,
    namespace TEXT NOT NULL,
    operation TEXT NOT NULL,
    status TEXT NOT NULL,
    latency_bucket TEXT NOT NULL DEFAULT 'unknown',
    byte_bucket TEXT NOT NULL DEFAULT 'unknown',
    task_pseudonym TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 1 CHECK (count >= 0),
    PRIMARY KEY (day, namespace, operation, status, latency_bucket, byte_bucket, task_pseudonym)
);

CREATE TABLE revision_corroborations (
    corroboration_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL REFERENCES entry_revisions(revision_id) ON DELETE CASCADE,
    evidence_id TEXT,
    sha256 TEXT,
    author_agent_id TEXT NOT NULL,
    author_root_id TEXT NOT NULL,
    detail_hash TEXT NOT NULL,
    provenance TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE quarantine_records (
    quarantine_id TEXT PRIMARY KEY,
    object_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

ALTER TABLE idempotency_records ADD COLUMN request_hash TEXT;
ALTER TABLE idempotency_records ADD COLUMN operation TEXT;
ALTER TABLE idempotency_records ADD COLUMN namespace TEXT;
ALTER TABLE idempotency_records ADD COLUMN principal TEXT;
ALTER TABLE idempotency_records ADD COLUMN invalidated_at TEXT;

CREATE INDEX idx_revision_policy_semantic_hash ON revision_policy(semantic_hash);
CREATE INDEX idx_revision_policy_review_after ON revision_policy(review_after);
CREATE UNIQUE INDEX idx_discovery_base_per_entry ON discovery(entry_id) WHERE slot = 'base';
CREATE INDEX idx_discovery_namespace ON discovery(namespace);
CREATE INDEX idx_discovery_slot ON discovery(slot);
CREATE INDEX idx_discovery_entry ON discovery(entry_id);
CREATE INDEX idx_discovery_namespace_slot ON discovery(namespace, slot);
CREATE INDEX idx_discovery_validity ON discovery(valid_from, valid_until);
CREATE INDEX idx_change_events_namespace_seq ON change_events(namespace, seq);
CREATE INDEX idx_change_events_entry_seq ON change_events(entry_id, seq);
CREATE INDEX idx_change_events_committed ON change_events(committed_at);
CREATE INDEX idx_change_cursors_expires ON change_cursors(expires_at);
CREATE INDEX idx_change_cursors_agent ON change_cursors(agent_id, expires_at);
CREATE INDEX idx_task_notes_expiry ON task_notes(expires_at);
CREATE INDEX idx_task_notes_root_task ON task_notes(root_id, task_binding, namespace);
CREATE INDEX idx_feedback_revision ON feedback(revision_id);
CREATE INDEX idx_feedback_root_task ON feedback(root_id, task_binding, created_at);
CREATE INDEX idx_feedback_namespace ON feedback(namespace);
CREATE INDEX idx_topics_namespace ON topics(namespace);
CREATE INDEX idx_topics_parent ON topics(parent_id);
CREATE INDEX idx_revision_topics_topic ON revision_topics(topic_id);
CREATE INDEX idx_revision_topics_revision ON revision_topics(revision_id);
CREATE INDEX idx_summary_lines_topic_generation ON summary_lines(topic_id, generation);
CREATE INDEX idx_summary_lines_namespace_status ON summary_lines(namespace, status);
CREATE INDEX idx_summary_sources_line ON summary_sources(line_id);
CREATE INDEX idx_summary_sources_revision ON summary_sources(revision_id);
CREATE UNIQUE INDEX idx_outbox_operation_target ON outbox(
    operation, COALESCE(revision_id, ''), COALESCE(generation_id, '')
);
CREATE INDEX idx_outbox_status_next ON outbox(status, next_attempt);
CREATE INDEX idx_counters_day ON counters(day);
CREATE INDEX idx_counters_namespace ON counters(namespace, day);
CREATE INDEX idx_corroborations_revision ON revision_corroborations(revision_id);
CREATE UNIQUE INDEX idx_corroborations_detail ON revision_corroborations(revision_id, detail_hash);
CREATE UNIQUE INDEX idx_quarantine_object_reason ON quarantine_records(object_type, object_id, reason);

CREATE TRIGGER entry_revisions_policy_insert
AFTER INSERT ON entry_revisions
BEGIN
    INSERT OR IGNORE INTO revision_policy
        (revision_id, applicability, importance, scope_mode, review_after, semantic_hash, schema_version)
    VALUES (NEW.revision_id, '{}', 3, 'exact', NULL, 'legacy:' || NEW.content_hash, 1);
END;

CREATE TRIGGER entry_revisions_discovery_insert
AFTER INSERT ON entry_revisions
WHEN NEW.lifecycle IN ('candidate', 'published', 'disputed')
BEGIN
    INSERT OR REPLACE INTO discovery
        (revision_id, entry_id, namespace, slot, repository, project, version,
         commit_ref, compiler, backend, host, claim_norm, valid_from, valid_until)
    VALUES (
        NEW.revision_id,
        NEW.entry_id,
        (SELECT namespace FROM entries WHERE entry_id = NEW.entry_id),
        CASE
            WHEN (SELECT current_revision_id FROM entries WHERE entry_id = NEW.entry_id) IS NULL
              OR (SELECT current_revision_id FROM entries WHERE entry_id = NEW.entry_id) = NEW.revision_id
            THEN 'base'
            ELSE 'pending'
        END,
        CASE WHEN json_valid(NEW.scope) THEN lower(json_extract(NEW.scope, '$.repository')) END,
        CASE WHEN json_valid(NEW.scope) THEN lower(json_extract(NEW.scope, '$.project')) END,
        CASE WHEN json_valid(NEW.scope) THEN lower(json_extract(NEW.scope, '$.version')) END,
        CASE WHEN json_valid(NEW.scope) THEN lower(json_extract(NEW.scope, '$.commit')) END,
        CASE WHEN json_valid(NEW.scope) THEN lower(json_extract(NEW.scope, '$.compiler')) END,
        CASE WHEN json_valid(NEW.scope) THEN lower(json_extract(NEW.scope, '$.backend')) END,
        CASE WHEN json_valid(NEW.scope) THEN lower(json_extract(NEW.scope, '$.host')) END,
        lower(trim(NEW.claim)),
        NEW.valid_from,
        NEW.valid_until
    );
END;

CREATE TRIGGER entry_revisions_change_insert
AFTER INSERT ON entry_revisions
BEGIN
    INSERT INTO change_events (namespace, entry_id, revision_id, action, committed_at)
    VALUES (
        (SELECT namespace FROM entries WHERE entry_id = NEW.entry_id),
        NEW.entry_id,
        NEW.revision_id,
        'created',
        NEW.created_at
    );
END;

CREATE TRIGGER entry_revisions_lifecycle_update
AFTER UPDATE OF lifecycle ON entry_revisions
WHEN NEW.lifecycle != OLD.lifecycle
BEGIN
    DELETE FROM discovery
    WHERE revision_id = NEW.revision_id
      AND NEW.lifecycle IN ('superseded', 'archived');
    UPDATE summary_lines
    SET status = 'stale'
    WHERE status IN ('current', 'ready')
      AND line_id IN (SELECT line_id FROM summary_sources WHERE revision_id = NEW.revision_id);
END;

CREATE TRIGGER entry_revisions_lifecycle_event
AFTER UPDATE OF lifecycle ON entry_revisions
WHEN NEW.lifecycle != OLD.lifecycle
 AND NEW.lifecycle IN ('published', 'disputed', 'superseded', 'archived')
BEGIN
    INSERT INTO change_events (namespace, entry_id, revision_id, action, committed_at)
    VALUES (
        (SELECT namespace FROM entries WHERE entry_id = NEW.entry_id),
        NEW.entry_id,
        NEW.revision_id,
        NEW.lifecycle,
        COALESCE((SELECT MAX(committed_at) FROM change_events), NEW.created_at)
    );
END;

CREATE TRIGGER entries_current_pointer_cas
BEFORE UPDATE OF current_revision_id ON entries
WHEN NEW.current_revision_id IS NOT NULL
 AND NEW.current_revision_id != COALESCE(OLD.current_revision_id, '')
BEGIN
    SELECT RAISE(ABORT, 'current revision pointer is not a valid successor')
    WHERE NOT EXISTS (
        SELECT 1 FROM entry_revisions
        WHERE revision_id = NEW.current_revision_id
          AND entry_id = NEW.entry_id
          AND (
              OLD.current_revision_id IS NULL
              OR lifecycle NOT IN ('archived', 'superseded')
          )
    );
    SELECT RAISE(ABORT, 'current revision pointer compare-and-swap failed')
    WHERE OLD.current_revision_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM entry_revisions
          WHERE revision_id = NEW.current_revision_id
            AND entry_id = NEW.entry_id
            AND prev_revision_id = OLD.current_revision_id
      );
END;

CREATE TRIGGER entries_current_discovery_update
AFTER UPDATE OF current_revision_id ON entries
WHEN NEW.current_revision_id IS NOT NULL
 AND NEW.current_revision_id != COALESCE(OLD.current_revision_id, '')
BEGIN
    UPDATE discovery
    SET slot = 'pending'
    WHERE entry_id = NEW.entry_id
      AND slot = 'base'
      AND revision_id != NEW.current_revision_id;
    DELETE FROM discovery
    WHERE entry_id = NEW.entry_id
      AND revision_id != NEW.current_revision_id
      AND revision_id IN (
          SELECT revision_id FROM entry_revisions
          WHERE entry_id = NEW.entry_id AND lifecycle IN ('superseded', 'archived')
      );
    UPDATE discovery SET slot = 'base' WHERE revision_id = NEW.current_revision_id;
END;

CREATE TRIGGER topics_parent_insert_guard
BEFORE INSERT ON topics
WHEN NEW.parent_id IS NOT NULL OR NEW.parent_topic_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'topic parent cycle')
    WHERE NEW.parent_id = NEW.topic_id OR NEW.parent_topic_id = NEW.topic_id;
    SELECT RAISE(ABORT, 'topic parent must be in the same namespace')
    WHERE (NEW.parent_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM topics WHERE topic_id = NEW.parent_id AND namespace = NEW.namespace
           ))
       OR (NEW.parent_topic_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM topics WHERE topic_id = NEW.parent_topic_id AND namespace = NEW.namespace
           ));
END;

CREATE TRIGGER topics_parent_update_guard
BEFORE UPDATE OF parent_id, parent_topic_id, namespace ON topics
BEGIN
    SELECT RAISE(ABORT, 'topic namespace is immutable')
    WHERE NEW.namespace != OLD.namespace;
    SELECT RAISE(ABORT, 'topic parent cycle')
    WHERE (NEW.parent_id IS NOT NULL
           AND (
               NEW.parent_id = NEW.topic_id
               OR EXISTS (
                   WITH RECURSIVE descendants(topic_id) AS (
                       SELECT NEW.topic_id
                       UNION ALL
                       SELECT t.topic_id FROM topics t JOIN descendants d
                       ON COALESCE(t.parent_id, t.parent_topic_id) = d.topic_id
                   )
                   SELECT 1 FROM descendants WHERE topic_id = NEW.parent_id
               )
           ))
       OR (NEW.parent_topic_id IS NOT NULL
           AND (
               NEW.parent_topic_id = NEW.topic_id
               OR EXISTS (
                   WITH RECURSIVE descendants(topic_id) AS (
                       SELECT NEW.topic_id
                       UNION ALL
                       SELECT t.topic_id FROM topics t JOIN descendants d
                       ON COALESCE(t.parent_id, t.parent_topic_id) = d.topic_id
                   )
                   SELECT 1 FROM descendants WHERE topic_id = NEW.parent_topic_id
               )
           ));
    SELECT RAISE(ABORT, 'topic parent must be in the same namespace')
    WHERE (NEW.parent_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM topics WHERE topic_id = NEW.parent_id AND namespace = NEW.namespace
           ))
       OR (NEW.parent_topic_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM topics WHERE topic_id = NEW.parent_topic_id AND namespace = NEW.namespace
           ));
END;

"""
        + _v4_supplemental_sql(),
    ),
]

MAX_VERSION: int = max(version for version, _, _ in MIGRATIONS)

__all__ = [
    "MAX_VERSION",
    "MIGRATIONS",
    "V4_COLUMNS",
    "V4_INDEXES",
    "V4_PERFORMANCE_INDEXES",
    "V4_TABLES",
    "V4_VIEWS",
]
