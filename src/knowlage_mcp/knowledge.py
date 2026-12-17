# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Entry and revision storage, dedupe, provenance, outcomes, retract, and forget."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import Config
from .db import (
    Database,
    database_epoch,
    get_metadata,
    iso,
    parse_iso,
    rotate_database_epoch,
    set_metadata,
)
from .evidence import PENDING_EVIDENCE_UNLINKS_KEY, EvidenceStore, scan_for_credentials
from .models import (
    SCOPE_DIMENSIONS,
    CaptureCheckpointRequest,
    CaptureCheckpointResult,
    ChangeAction,
    ChangeEvent,
    ChangesSinceResponse,
    CheckpointItem,
    CheckpointResultItem,
    EntryDetail,
    EntryPayload,
    ErrorCode,
    EvidenceClass,
    EvidenceRef,
    FeedbackView,
    Kind,
    Lifecycle,
    NamespaceRole,
    ProposeRevisionRequest,
    ProvenanceRef,
    RecordFeedbackRequest,
    RecordOutcomeRequest,
    RecordRequest,
    ReviewResult,
    ReviewView,
    RevisionSummary,
    SaveTaskNoteRequest,
    Scope,
    ScopeDimension,
    ScopeMode,
    ServiceError,
    SourceRef,
    TaskNotesResponse,
    TaskNoteView,
    TaskOutcome,
    WriteResult,
)
from .policy import (
    ROLE_RANK,
    ScopeMatch,
    applicability_from_stored,
    audit,
    effective_role,
    match_applicability,
    now_from,
    readable_namespaces,
    require_namespace,
    require_read,
    require_write,
)

EventSink = Callable[[dict[str, Any]], None]

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Bidi overrides, zero-width joiners, and other invisible formatting controls
# can spoof rendered memory text; reject them in author-supplied fields.
_HOSTILE_FORMATTING = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_MAX_TAGS = 32
_MAX_TAG_BYTES = 64
_MAX_TITLE_BYTES = 2048
_OUTCOMES = {"success", "failure", "unknown"}
_TRUSTED_SOURCE_ROLES = {"operator", "operator_confirmed"}

#: Version of the semantic fingerprint stored in ``revision_policy``.
SEMANTIC_HASH_VERSION = 1
MAX_TASK_NOTE_BYTES = 1000
TASK_NOTE_MAX_AGE = timedelta(days=14)
CHANGE_EVENT_RETENTION_DAYS = 30
CHANGE_EVENT_RETENTION = timedelta(days=CHANGE_EVENT_RETENTION_DAYS)
CHANGE_CURSOR_TTL = CHANGE_EVENT_RETENTION
MIN_CHANGE_PAGE_BYTES = 128
CHANGE_PAGE_METADATA_RESERVE_BYTES = 192
MAX_CHANGE_EVENTS_EXAMINED = 2000
MAX_EVENT_CLAIM_BYTES = 512
_MAX_SOURCE_REFS = 32
_MAX_EVIDENCE_REFS = 16
_MAX_PROVENANCE_REFS = 32
_MAX_TOPIC_ALIASES = 32
_LATENCY_BUCKETS: tuple[tuple[float, str], ...] = (
    (10.0, "<10ms"),
    (50.0, "10-50ms"),
    (150.0, "50-150ms"),
    (500.0, "150-500ms"),
    (2000.0, "500-2000ms"),
)
_LATENCY_OVERFLOW_BUCKET = ">=2000ms"
_BYTE_BUCKETS: tuple[tuple[int, str], ...] = (
    (2000, "<2000"),
    (2400, "2000-2400"),
    (8000, "2400-8000"),
    (32000, "8000-32000"),
)
_BYTE_OVERFLOW_BUCKET = ">=32000"
#: Metadata key holding content-free storage paths staged for post-commit unlink.
_PENDING_EVIDENCE_UNLINKS_KEY = PENDING_EVIDENCE_UNLINKS_KEY
#: Metadata prefix recording that a revision was published at least once.
_PUBLISHED_STATE_PREFIX = "revision_published:"


def mark_revision_published(conn: sqlite3.Connection, revision_id: str, at: datetime) -> None:
    """Record persistent was-published state for a revision inside the caller's transaction."""
    set_metadata(conn, f"{_PUBLISHED_STATE_PREFIX}{revision_id}", iso(at))


def _revision_was_published(conn: sqlite3.Connection, revision_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM metadata WHERE key = ? LIMIT 1",
        (f"{_PUBLISHED_STATE_PREFIX}{revision_id}",),
    ).fetchone()
    return row is not None


def normalize_text(value: str) -> str:
    """Lowercase and collapse all whitespace runs to a single space."""
    return " ".join(value.split()).lower()


def canonical_scope(scope: Scope) -> str:
    data: dict[str, str] = {}
    for key, value in scope.model_dump(exclude_none=True).items():
        if value is None:
            continue
        data[str(key)] = str(value).strip().casefold()
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def content_hash(namespace: str, kind: Kind | str, title: str, claim: str, scope: Scope) -> str:
    """Compute the normalized identity hash used for exact-repeat dedupe."""
    material = "|".join(
        (
            namespace,
            Kind(kind).value,
            normalize_text(title),
            normalize_text(claim),
            canonical_scope(scope),
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def stable_id(prefix: str, *parts: str, length: int = 24) -> str:
    """Derive a deterministic identifier from immutable parts."""
    material = "|".join(parts)
    return f"{prefix}_{hashlib.sha256(material.encode('utf-8')).hexdigest()[:length]}"


def _scope_dimension_list(values: Iterable[ScopeDimension | str]) -> list[str]:
    applied: list[str] = []
    for value in values:
        try:
            dimension = value.value if isinstance(value, ScopeDimension) else ScopeDimension(str(value)).value
        except ValueError as exc:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"unknown scope dimension: {value!r}") from exc
        if dimension not in applied:
            applied.append(dimension)
    return applied


def build_applicability(scope: Scope, applies_all: Iterable[ScopeDimension | str] = ()) -> dict[str, Any]:
    """Encode the three-state applicability: exact, explicitly all, or unknown.

    The exact values preserve their original casing. Legacy compatibility
    normalization belongs to ``content_hash`` and the discovery search columns.
    """
    applied = _scope_dimension_list(applies_all)
    present: dict[str, str] = {}
    for dimension in SCOPE_DIMENSIONS:
        value = getattr(scope, dimension)
        if value is not None:
            cleaned = str(value).strip()
            if cleaned:
                present[dimension] = cleaned
    contradictory = sorted(set(present) & set(applied))
    if contradictory:
        raise ServiceError(
            ErrorCode.INVALID_ARGUMENT,
            "a scope dimension cannot be both exact and unrestricted",
            details={"dimensions": contradictory},
        )
    dimensions: dict[str, dict[str, str]] = {}
    for dimension in SCOPE_DIMENSIONS:
        if dimension in applied:
            dimensions[dimension] = {"state": "all"}
        elif dimension in present:
            dimensions[dimension] = {"state": "exact", "value": present[dimension]}
        else:
            dimensions[dimension] = {"state": "unknown"}
    return {
        "version": SEMANTIC_HASH_VERSION,
        "scope": present,
        "applies_all": sorted(applied),
        "dimensions": dimensions,
    }


def canonical_applicability_json(applicability: Mapping[str, Any]) -> str:
    return json.dumps(applicability, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def normalized_scope_dimensions(scope: Scope) -> dict[str, str | None]:
    """Return the eight discovery search columns using legacy scope normalization."""
    normalized: dict[str, str | None] = {}
    for dimension in SCOPE_DIMENSIONS:
        value = getattr(scope, dimension)
        normalized[dimension] = None if value is None else str(value).strip().casefold()
    return normalized


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = normalize_text(value)
    return normalized or None


def _canonical_instant(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            parsed = parse_iso(value)
        except ValueError:
            return value
        return iso(parsed)
    return iso(value)


def semantic_hash(
    namespace: str,
    kind: Kind | str,
    title: str,
    claim: str,
    scope: Scope,
    *,
    conditions: str | None = None,
    expected_result: str | None = None,
    limitations: str | None = None,
    applicability: Mapping[str, Any] | None = None,
    valid_from: datetime | str | None = None,
    valid_until: datetime | str | None = None,
) -> str:
    """Versioned semantic fingerprint; distinct conditions/applicability survive.

    ``content_hash`` is preserved unchanged for legacy duplicate detection.
    """
    resolved = applicability if applicability is not None else build_applicability(scope, ())
    material = {
        "version": SEMANTIC_HASH_VERSION,
        "namespace": namespace,
        "kind": Kind(kind).value,
        "title": normalize_text(title),
        "claim": normalize_text(claim),
        "scope": canonical_scope(scope),
        "conditions": _normalize_optional_text(conditions),
        "expected_result": _normalize_optional_text(expected_result),
        "limitations": _normalize_optional_text(limitations),
        "applicability": dict(resolved),
        "valid_from": _canonical_instant(valid_from),
        "valid_until": _canonical_instant(valid_until),
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _task_binding(conn: sqlite3.Connection, session: Any) -> tuple[str, str]:
    """Derive the server-bound root and task binding; callers never supply them."""
    agent_id = str(getattr(session, "agent_id", ""))
    root_id = str(getattr(session, "root_agent_id", "") or agent_id)
    task_value = ""
    agent_row = conn.execute("SELECT task FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
    if agent_row is not None and agent_row["task"]:
        task_value = normalize_text(str(agent_row["task"]))
    else:
        root_row = conn.execute("SELECT task FROM agents WHERE agent_id = ?", (root_id,)).fetchone()
        if root_row is not None and root_row["task"]:
            task_value = normalize_text(str(root_row["task"]))
    binding_material = f"{root_id}\n{task_value}"
    return root_id, hashlib.sha256(binding_material.encode("utf-8")).hexdigest()


def _grant_generation(conn: sqlite3.Connection, agent_id: str, at: datetime) -> str:
    """Fingerprint the principal's live grant state at ``at``.

    A grant addition, revocation, role change, or expiry flips this fingerprint
    so every cursor issued under the old grant set returns a restart signal.
    """
    rows = conn.execute(
        "SELECT grant_id, namespace, role, expires_at, revoked_at FROM grants "
        "WHERE agent_id = ? ORDER BY grant_id",
        (agent_id,),
    ).fetchall()
    grants: list[dict[str, Any]] = []
    for row in rows:
        expires_at = row["expires_at"]
        live = row["revoked_at"] is None and (expires_at is None or parse_iso(str(expires_at)) > at)
        grants.append(
            {
                "grant_id": str(row["grant_id"]),
                "namespace": str(row["namespace"]),
                "role": str(row["role"]),
                "live": live,
            }
        )
    agent_row = conn.execute("SELECT revoked_at FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
    agent_revoked = None if agent_row is None else agent_row["revoked_at"]
    material = json.dumps(
        {"agent_revoked": agent_revoked, "grants": grants},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append_change_event(
    conn: sqlite3.Connection,
    *,
    namespace: str,
    entry_id: str | None,
    revision_id: str | None,
    action: ChangeAction | str,
    at: datetime,
) -> int:
    """Append one content-free event in the caller's canonical transaction."""
    try:
        resolved = ChangeAction(action).value if not isinstance(action, ChangeAction) else action.value
    except ValueError as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"unknown change action: {action!r}") from exc
    cursor = conn.execute(
        "INSERT INTO change_events (namespace, entry_id, revision_id, action, committed_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (namespace, entry_id, revision_id, resolved, iso(at)),
    )
    return int(cursor.lastrowid or 0)


def current_change_sequence(conn: sqlite3.Connection) -> int:
    """Return the highest committed event sequence in the current snapshot."""
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM change_events").fetchone()
    return 0 if row is None else int(row["seq"])


def purge_expired_change_events(
    conn: sqlite3.Connection, at: datetime, retention: timedelta | None = None
) -> int:
    """Drop events older than the retention window and record the purge floor."""
    cutoff = at - (retention if retention is not None else CHANGE_EVENT_RETENTION)
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS seq FROM change_events WHERE committed_at <= ?",
        (iso(cutoff),),
    ).fetchone()
    purge_through = 0 if row is None else int(row["seq"])
    if purge_through <= 0:
        return 0
    cursor = conn.execute("DELETE FROM change_events WHERE committed_at <= ?", (iso(cutoff),))
    previous_row = conn.execute(
        "SELECT value FROM metadata WHERE key = 'change_events_purged_through'"
    ).fetchone()
    previous = 0 if previous_row is None else int(str(previous_row["value"]) or "0")
    if purge_through > previous:
        set_metadata(conn, "change_events_purged_through", str(purge_through))
    return int(cursor.rowcount or 0)


def _upsert_revision_policy(
    conn: sqlite3.Connection,
    *,
    revision_id: str,
    applicability: Mapping[str, Any],
    importance: int,
    scope_mode: ScopeMode,
    review_after: datetime | None,
    semantic: str,
) -> None:
    conn.execute(
        """
        INSERT INTO revision_policy
            (revision_id, applicability, importance, scope_mode, review_after,
             semantic_hash, schema_version)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(revision_id) DO UPDATE SET
            applicability = excluded.applicability,
            importance = excluded.importance,
            scope_mode = excluded.scope_mode,
            review_after = excluded.review_after,
            semantic_hash = excluded.semantic_hash,
            schema_version = excluded.schema_version
        """,
        (
            revision_id,
            canonical_applicability_json(applicability),
            int(importance),
            scope_mode.value,
            iso(review_after) if review_after is not None else None,
            semantic,
            SEMANTIC_HASH_VERSION,
        ),
    )


def _normalized_claim_text(claim: str) -> str:
    return " ".join(claim.split()).casefold()


def _upsert_discovery(
    conn: sqlite3.Connection,
    *,
    revision_id: str,
    entry_id: str,
    namespace: str,
    lifecycle: Lifecycle,
    scope: Scope,
    claim: str,
    valid_from: datetime | str | None,
    valid_until: datetime | str | None,
) -> None:
    if lifecycle in (Lifecycle.SUPERSEDED, Lifecycle.ARCHIVED):
        conn.execute("DELETE FROM discovery WHERE revision_id = ?", (revision_id,))
        return
    current_row = conn.execute(
        "SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)
    ).fetchone()
    current = None if current_row is None else current_row["current_revision_id"]
    slot = "base" if current is None or str(current) == revision_id else "pending"
    if slot == "base":
        conn.execute(
            "UPDATE discovery SET slot = 'pending' WHERE entry_id = ? AND slot = 'base' AND revision_id != ?",
            (entry_id, revision_id),
        )
    dims = normalized_scope_dimensions(scope)
    conn.execute(
        """
        INSERT INTO discovery
            (revision_id, entry_id, namespace, slot, repository, project, version,
             commit_ref, compiler, backend, host, claim_norm, valid_from, valid_until)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(revision_id) DO UPDATE SET
            entry_id = excluded.entry_id,
            namespace = excluded.namespace,
            slot = excluded.slot,
            repository = excluded.repository,
            project = excluded.project,
            version = excluded.version,
            commit_ref = excluded.commit_ref,
            compiler = excluded.compiler,
            backend = excluded.backend,
            host = excluded.host,
            claim_norm = excluded.claim_norm,
            valid_from = excluded.valid_from,
            valid_until = excluded.valid_until
        """,
        (
            revision_id,
            entry_id,
            namespace,
            slot,
            dims.get("repository"),
            dims.get("project"),
            dims.get("version"),
            dims.get("commit"),
            dims.get("compiler"),
            dims.get("backend"),
            dims.get("host"),
            _normalized_claim_text(claim),
            _canonical_instant(valid_from),
            _canonical_instant(valid_until),
        ),
    )


def enqueue_outbox(
    conn: sqlite3.Connection,
    *,
    operation: str,
    at: datetime,
    revision_id: str | None = None,
    generation_id: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> str:
    """Idempotently enqueue one outbox operation for a revision or generation."""
    outbox_id = stable_id("obx", operation, revision_id or "", generation_id or "", length=32)
    encoded = json.dumps(dict(payload or {}), sort_keys=True, separators=(",", ":"))
    conn.execute(
        """
        INSERT OR IGNORE INTO outbox
            (outbox_id, operation, revision_id, generation_id, payload, status,
             retry_count, next_attempt, lease_owner, lease_expires_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, NULL, NULL, ?, ?)
        """,
        (
            outbox_id,
            operation,
            revision_id,
            generation_id,
            encoded,
            iso(at),
            iso(at),
            iso(at),
        ),
    )
    return outbox_id


def invalidate_summaries_for_revisions(
    conn: sqlite3.Connection, revision_ids: Iterable[str], at: datetime
) -> int:
    """Mark every cached summary line derived from these revisions stale."""
    unique = [str(revision_id) for revision_id in dict.fromkeys(revision_ids)]
    if not unique:
        return 0
    placeholders = ",".join("?" for _ in unique)
    cursor = conn.execute(
        f"""
        UPDATE summary_lines
        SET status = 'stale', updated_at = ?
        WHERE status IN ('current', 'ready')
          AND line_id IN (
              SELECT line_id FROM summary_sources WHERE revision_id IN ({placeholders})
          )
        """,
        (iso(at), *unique),
    )
    return int(cursor.rowcount or 0)


def _invalidate_summaries_for_entry(conn: sqlite3.Connection, entry_id: str, at: datetime) -> int:
    rows = conn.execute("SELECT revision_id FROM entry_revisions WHERE entry_id = ?", (entry_id,)).fetchall()
    return invalidate_summaries_for_revisions(conn, [str(row["revision_id"]) for row in rows], at)


def ensure_topic(
    conn: sqlite3.Connection,
    *,
    namespace: str,
    slug: str,
    display_name: str | None = None,
    parent_id: str | None = None,
    aliases: Iterable[str] = (),
    at: datetime,
) -> str:
    """Create or update one namespace-local topic and return its stable ID."""
    cleaned_slug = slug.strip()
    if not cleaned_slug or len(cleaned_slug.encode("utf-8")) > 128:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid topic slug")
    normalized_aliases: list[str] = []
    for alias in aliases:
        cleaned = alias.strip()
        if cleaned and cleaned not in normalized_aliases:
            normalized_aliases.append(cleaned)
    if len(normalized_aliases) > _MAX_TOPIC_ALIASES:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "too many topic aliases")
    require_namespace(conn, namespace)
    topic_id = stable_id("top", namespace, cleaned_slug, length=32)
    existing = conn.execute(
        "SELECT topic_id, parent_id, aliases FROM topics WHERE namespace = ? AND slug = ?",
        (namespace, cleaned_slug),
    ).fetchone()
    if existing is not None:
        topic_id = str(existing["topic_id"])
        merged_aliases = _json_list(existing["aliases"]) + [
            alias for alias in normalized_aliases if alias not in _json_list(existing["aliases"])
        ]
        conn.execute(
            "UPDATE topics SET display_name = COALESCE(?, display_name), aliases = ?, updated_at = ? "
            "WHERE topic_id = ?",
            (
                display_name.strip() if display_name else None,
                json.dumps(merged_aliases),
                iso(at),
                topic_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO topics
                (topic_id, namespace, slug, display_name, parent_id, parent_topic_id,
                 aliases, generation, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                topic_id,
                namespace,
                cleaned_slug,
                (display_name or cleaned_slug).strip(),
                parent_id,
                parent_id,
                json.dumps(normalized_aliases),
                iso(at),
                iso(at),
            ),
        )
    if parent_id is not None:
        set_topic_parent(conn, namespace=namespace, topic_id=topic_id, parent_id=parent_id, at=at)
    return topic_id


def set_topic_parent(
    conn: sqlite3.Connection, *, namespace: str, topic_id: str, parent_id: str | None, at: datetime
) -> None:
    """Set a topic parent, rejecting cross-namespace links and cycles."""
    row = conn.execute(
        "SELECT topic_id, parent_id FROM topics WHERE topic_id = ? AND namespace = ?",
        (topic_id, namespace),
    ).fetchone()
    if row is None:
        raise ServiceError(ErrorCode.NOT_FOUND, "topic not found")
    if parent_id is None:
        conn.execute(
            "UPDATE topics SET parent_id = NULL, parent_topic_id = NULL, updated_at = ? WHERE topic_id = ?",
            (iso(at), topic_id),
        )
        return
    if parent_id == topic_id:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "topic parent cycle")
    ancestor = conn.execute(
        "SELECT 1 FROM topics WHERE topic_id = ? AND namespace = ?", (parent_id, namespace)
    ).fetchone()
    if ancestor is None:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "topic parent must share the namespace")
    visited: set[str] = {topic_id}
    current: str | None = parent_id
    while current is not None:
        if current in visited:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "topic parent cycle")
        visited.add(current)
        parent_row = conn.execute(
            "SELECT parent_id FROM topics WHERE topic_id = ? AND namespace = ?",
            (current, namespace),
        ).fetchone()
        if parent_row is None:
            break
        current = parent_row["parent_id"]
    try:
        conn.execute(
            "UPDATE topics SET parent_id = ?, parent_topic_id = ?, updated_at = ? WHERE topic_id = ?",
            (parent_id, parent_id, iso(at), topic_id),
        )
    except sqlite3.IntegrityError as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "topic parent cycle or namespace mismatch") from exc


def resolve_topic(conn: sqlite3.Connection, *, namespace: str, slug_or_alias: str) -> str | None:
    """Resolve a namespace-local slug or alias to a stable topic ID."""
    wanted = slug_or_alias.strip()
    if not wanted:
        return None
    row = conn.execute(
        "SELECT topic_id FROM topics WHERE namespace = ? AND slug = ?", (namespace, wanted)
    ).fetchone()
    if row is not None:
        return str(row["topic_id"])
    rows = conn.execute(
        "SELECT topic_id, slug, aliases FROM topics WHERE namespace = ?", (namespace,)
    ).fetchall()
    for candidate in rows:
        aliases = _json_list(candidate["aliases"])
        if wanted == str(candidate["slug"]) or wanted in aliases:
            return str(candidate["topic_id"])
    return None


def link_revision_topics(
    conn: sqlite3.Connection,
    *,
    revision_id: str,
    namespace: str,
    topics: Iterable[str],
    at: datetime,
) -> tuple[str, ...]:
    """Attach namespaced topics to a revision; mixed namespaces are rejected."""
    revision = conn.execute(
        "SELECT e.namespace FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id "
        "WHERE r.revision_id = ?",
        (revision_id,),
    ).fetchone()
    if revision is None:
        raise ServiceError(ErrorCode.NOT_FOUND, "revision not found")
    if str(revision["namespace"]) != namespace:
        raise ServiceError(ErrorCode.FORBIDDEN, "topic namespace does not match the revision")
    ids: list[str] = []
    for raw in topics:
        slug = str(raw).strip()
        if not slug or "\\" in slug or any(char.isspace() for char in slug):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"invalid topic slug: {raw!r}")
        topic_id = ensure_topic(conn, namespace=namespace, slug=slug, at=at)
        conn.execute(
            "INSERT OR IGNORE INTO revision_topics (revision_id, topic_id, assigned_at) VALUES (?, ?, ?)",
            (revision_id, topic_id, iso(at)),
        )
        ids.append(topic_id)
    return tuple(ids)


def _bucket_latency(value_ms: float | None) -> str:
    if value_ms is None:
        return "unknown"
    for upper, label in _LATENCY_BUCKETS:
        if value_ms < upper:
            return label
    return _LATENCY_OVERFLOW_BUCKET


def _bucket_bytes(value: int | None) -> str:
    if value is None:
        return "unknown"
    for upper, label in _BYTE_BUCKETS:
        if value < upper:
            return label
    return _BYTE_OVERFLOW_BUCKET


def _task_pseudonym(conn: sqlite3.Connection, task_label: str | None) -> str:
    if not task_label:
        return ""
    key = get_metadata(conn, "pseudonym_key")
    if not key:
        key = secrets.token_hex(16)
        set_metadata(conn, "pseudonym_key", key)
    import hmac

    return hmac.new(key.encode("utf-8"), task_label.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def bump_counter(
    conn: sqlite3.Connection,
    *,
    at: datetime,
    namespace: str,
    operation: str,
    status: str,
    latency_ms: float | None = None,
    bytes_value: int | None = None,
    task_label: str | None = None,
) -> None:
    """Increment one aggregate counter bucket; no raw query or claim is stored."""
    day = at.date().isoformat()
    conn.execute(
        """
        INSERT INTO counters
            (day, namespace, operation, status, latency_bucket, byte_bucket,
             task_pseudonym, count)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(day, namespace, operation, status, latency_bucket, byte_bucket, task_pseudonym)
        DO UPDATE SET count = counters.count + 1
        """,
        (
            day,
            namespace,
            operation,
            status,
            _bucket_latency(latency_ms),
            _bucket_bytes(bytes_value),
            _task_pseudonym(conn, task_label),
        ),
    )


def quarantine_record(
    conn: sqlite3.Connection,
    *,
    object_type: str,
    object_id: str,
    reason: str,
    details: Mapping[str, Any] | None,
    at: datetime,
) -> str:
    """Record an ambiguous history item for operator inspection (content-free)."""
    quarantine_id = stable_id("qrn", object_type, object_id, reason, length=32)
    encoded = json.dumps(dict(details or {}), sort_keys=True, separators=(",", ":"))
    conn.execute(
        """
        INSERT OR IGNORE INTO quarantine_records
            (quarantine_id, object_type, object_id, reason, details, created_at, resolved_at)
        VALUES (?, ?, ?, ?, ?, ?, NULL)
        """,
        (quarantine_id, object_type, object_id, reason, encoded, iso(at)),
    )
    return quarantine_id


def _json_list(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed]


def _row_scope(value: str | None) -> Scope:
    if not value:
        return Scope()
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return Scope()
    if not isinstance(parsed, dict):
        return Scope()
    return Scope.model_validate(parsed)


def _row_tags(value: str | None) -> tuple[str, ...]:
    return tuple(_json_list(value))


#: Evidence classes from weakest to strongest. The order drives downgrade checks.
_EVIDENCE_CLASS_ORDER: tuple[EvidenceClass, ...] = (
    EvidenceClass.UNVERIFIED,
    EvidenceClass.SOURCE_CHECKED,
    EvidenceClass.REPRODUCED,
    EvidenceClass.OPERATOR_CONFIRMED,
)


def _downgrade_warning(field: str, requested: str, stored: str, reason: str) -> str:
    """Format one clamp so every downgraded field names the same three things."""
    return f"{field} downgraded from '{requested}' to '{stored}': {reason}"


def _evidence_class_downgrade_warning(declared: EvidenceClass, stored: EvidenceClass) -> str | None:
    """Name a clamp in the response instead of discarding the value silently."""
    if _EVIDENCE_CLASS_ORDER.index(declared) <= _EVIDENCE_CLASS_ORDER.index(stored):
        return None
    return _downgrade_warning(
        "evidence_class",
        declared.value,
        stored.value,
        "agent writes stay unverified until an independent review sets the class",
    )


def _lifecycle_downgrade_warning(declared: Lifecycle | None, stored: Lifecycle) -> str | None:
    """Report a requested lifecycle the store did not keep."""
    if declared is None or declared == stored:
        return None
    return _downgrade_warning(
        "lifecycle",
        declared.value,
        stored.value,
        "an agent write stays a candidate until an independent reviewer promotes it",
    )


def _last_verified_downgrade_warning(declared: datetime | None, stored: datetime | None) -> str | None:
    """Report a verification time that was dropped from the stored revision."""
    if declared is None or stored is not None:
        return None
    return _downgrade_warning(
        "last_verified_at",
        iso(declared),
        "null",
        "an agent write cannot declare its own verification time",
    )


def _clamp_warnings(
    payload: EntryPayload,
    *,
    lifecycle: Lifecycle,
    evidence_class: EvidenceClass,
    last_verified_at: datetime | None,
) -> tuple[str, ...]:
    """Collect every value the store changed for one write, in field order."""
    collected = (
        _evidence_class_downgrade_warning(payload.evidence_class, evidence_class),
        _lifecycle_downgrade_warning(payload.lifecycle, lifecycle),
        _last_verified_downgrade_warning(payload.last_verified_at, last_verified_at),
    )
    return tuple(warning for warning in collected if warning is not None)


def _pending_revision_warning(revision_id: str, current_revision_id: str) -> str:
    """State that a correction is not served yet and which revision still is."""
    return (
        f"revision '{revision_id}' is pending and is not current: it will not be served until "
        f"an independent reviewer promotes it, so current_revision_id stays '{current_revision_id}'"
    )


def _with_warnings(detail: EntryDetail, warnings: Iterable[str]) -> EntryDetail:
    """Append warnings to a detail view without touching any stored fact."""
    extra = tuple(warnings)
    if not extra:
        return detail
    return detail.model_copy(update={"warnings": (*detail.warnings, *extra)})


def _revision_namespace(conn: sqlite3.Connection, revision_id: str) -> str | None:
    """Return the namespace that owns one revision, or ``None`` when missing."""
    row = conn.execute(
        "SELECT e.namespace AS namespace FROM entry_revisions r "
        "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
        (revision_id,),
    ).fetchone()
    return None if row is None else str(row["namespace"])


def _pending_evidence_paths(conn: sqlite3.Connection) -> list[str]:
    stored = get_metadata(conn, _PENDING_EVIDENCE_UNLINKS_KEY)
    if not stored:
        return []
    try:
        parsed = json.loads(stored)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str)]


def _validate_provenance_targets(
    conn: sqlite3.Connection,
    provenance: Iterable[ProvenanceRef],
    *,
    readable_namespaces: Collection[str],
) -> None:
    """Reject provenance edges whose target revision is missing or unreadable.

    Unreadable targets use the same error as missing targets so a writer cannot
    probe revision ids across namespaces.
    """
    allowed = set(readable_namespaces)
    for relation in provenance:
        target = str(relation.to_revision_id)
        target_namespace = _revision_namespace(conn, target)
        if target_namespace is None or target_namespace not in allowed:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "provenance target revision does not exist",
                details={"to_revision_id": target},
            )


def _warnings_for(
    conn: sqlite3.Connection,
    revision_id: str,
    lifecycle: Lifecycle,
    *,
    readable_namespaces: Collection[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    warnings: list[str] = []
    contradictions: list[str] = []
    if readable_namespaces is None:
        own_namespace = _revision_namespace(conn, revision_id)
        allowed = {own_namespace} if own_namespace is not None else set()
    else:
        allowed = set(readable_namespaces)
    rows = conn.execute(
        "SELECT from_revision_id, to_revision_id FROM provenance_edges "
        "WHERE relation = 'contradicts' AND (from_revision_id = ? OR to_revision_id = ?)",
        (revision_id, revision_id),
    ).fetchall()
    for row in rows:
        other = (
            str(row["to_revision_id"])
            if str(row["from_revision_id"]) == revision_id
            else str(row["from_revision_id"])
        )
        if other == revision_id or other in contradictions:
            continue
        other_namespace = _revision_namespace(conn, other)
        if other_namespace is None or other_namespace not in allowed:
            continue
        contradictions.append(other)
        warnings.append(f"contradicts revision {other}")
    if lifecycle == Lifecycle.DISPUTED:
        warnings.append("disputed: credible conflicting evidence exists")
    if lifecycle == Lifecycle.SUPERSEDED:
        warnings.append("superseded revision")
    if lifecycle == Lifecycle.ARCHIVED:
        warnings.append("archived revision")
    return tuple(warnings), tuple(contradictions)


def _sources_for(conn: sqlite3.Connection, revision_id: str) -> tuple[SourceRef, ...]:
    rows = conn.execute(
        "SELECT source_id, kind, role, identity, uri, snapshot_hash, trust, detail, created_at "
        "FROM sources WHERE revision_id = ? ORDER BY created_at",
        (revision_id,),
    ).fetchall()
    return tuple(
        SourceRef(
            source_id=str(row["source_id"]),
            kind=str(row["kind"]),
            role=str(row["role"]),
            identity=row["identity"],
            uri=row["uri"],
            snapshot_hash=row["snapshot_hash"],
            trust=str(row["trust"]),
            detail=row["detail"],
            created_at=parse_iso(str(row["created_at"])),
        )
        for row in rows
    )


def _evidence_for(conn: sqlite3.Connection, revision_id: str) -> tuple[EvidenceRef, ...]:
    rows = conn.execute(
        "SELECT evidence_id, sha256, size_bytes, media_type, name, redacted FROM evidence_objects "
        "WHERE revision_id = ? ORDER BY created_at",
        (revision_id,),
    ).fetchall()
    return tuple(
        EvidenceRef(
            evidence_id=str(row["evidence_id"]),
            sha256=str(row["sha256"]),
            size_bytes=int(row["size_bytes"]),
            media_type=str(row["media_type"]),
            name=row["name"],
            redacted=bool(row["redacted"]),
        )
        for row in rows
    )


def _reviews_for(conn: sqlite3.Connection, revision_id: str) -> tuple[ReviewView, ...]:
    rows = conn.execute(
        "SELECT review_id, reviewer_agent_id, result, method, created_at FROM reviews "
        "WHERE revision_id = ? ORDER BY created_at",
        (revision_id,),
    ).fetchall()
    return tuple(
        ReviewView(
            review_id=str(row["review_id"]),
            reviewer_agent_id=str(row["reviewer_agent_id"]),
            result=ReviewResult(str(row["result"])),
            method=str(row["method"]),
            created_at=parse_iso(str(row["created_at"])),
        )
        for row in rows
    )


def build_entry_detail(
    conn: sqlite3.Connection,
    entry_id: str,
    revision_id: str | None = None,
    *,
    readable_namespaces: Collection[str] | None = None,
) -> EntryDetail:
    """Assemble an immutable detail view.

    Authorization belongs to the caller. Contradiction references are filtered
    to readable namespaces; without an explicit set only the entry's own
    namespace is considered readable.
    """
    entry = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
    if entry is None:
        raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
    target = revision_id or entry["current_revision_id"]
    if target is None:
        raise ServiceError(ErrorCode.NOT_FOUND, "entry has no revision")
    revision = conn.execute(
        "SELECT * FROM entry_revisions WHERE revision_id = ? AND entry_id = ?",
        (target, entry_id),
    ).fetchone()
    if revision is None:
        raise ServiceError(ErrorCode.NOT_FOUND, "revision not found for this entry")

    lifecycle = Lifecycle(str(revision["lifecycle"]))
    allowed_namespaces = (
        set(readable_namespaces) if readable_namespaces is not None else {str(entry["namespace"])}
    )
    warnings, contradictions = _warnings_for(
        conn,
        str(revision["revision_id"]),
        lifecycle,
        readable_namespaces=allowed_namespaces,
    )
    history_rows = conn.execute(
        "SELECT revision_id, lifecycle, evidence_class, title, author_agent_id, created_at "
        "FROM entry_revisions WHERE entry_id = ? ORDER BY created_at DESC",
        (entry_id,),
    ).fetchall()
    history = tuple(
        RevisionSummary(
            revision_id=str(row["revision_id"]),
            lifecycle=Lifecycle(str(row["lifecycle"])),
            evidence_class=EvidenceClass(str(row["evidence_class"])),
            title=str(row["title"]),
            author_agent_id=str(row["author_agent_id"]),
            created_at=parse_iso(str(row["created_at"])),
            is_current=str(row["revision_id"]) == entry["current_revision_id"],
        )
        for row in history_rows
    )
    duplicate = conn.execute(
        "SELECT e.entry_id FROM entry_revisions r JOIN entries e "
        "ON e.entry_id = r.entry_id AND e.current_revision_id = r.revision_id "
        "WHERE r.content_hash = ? AND e.namespace = ? AND e.entry_id != ? LIMIT 1",
        (str(revision["content_hash"]), str(entry["namespace"]), entry_id),
    ).fetchone()
    return EntryDetail(
        entry_id=str(entry["entry_id"]),
        namespace=str(entry["namespace"]),
        current_revision_id=entry["current_revision_id"],
        revision_id=str(revision["revision_id"]),
        prev_revision_id=revision["prev_revision_id"],
        kind=Kind(str(revision["kind"])),
        lifecycle=lifecycle,
        evidence_class=EvidenceClass(str(revision["evidence_class"])),
        title=str(revision["title"]),
        claim=str(revision["claim"]),
        conditions=revision["conditions"],
        expected_result=revision["expected_result"],
        limitations=revision["limitations"],
        tags=_row_tags(revision["tags"]),
        scope=_row_scope(revision["scope"]),
        observed_at=parse_iso(str(revision["observed_at"])),
        valid_from=parse_iso(str(revision["valid_from"])) if revision["valid_from"] else None,
        valid_until=parse_iso(str(revision["valid_until"])) if revision["valid_until"] else None,
        last_verified_at=(
            parse_iso(str(revision["last_verified_at"])) if revision["last_verified_at"] else None
        ),
        sensitivity=str(revision["sensitivity"]),
        author_agent_id=str(revision["author_agent_id"]),
        author_root_id=str(revision["author_root_id"]),
        contributors=_row_tags(revision["contributors"]),
        source_role=str(revision["source_role"]),
        content_hash=str(revision["content_hash"]),
        created_at=parse_iso(str(revision["created_at"])),
        sources=_sources_for(conn, str(revision["revision_id"])),
        evidence=_evidence_for(conn, str(revision["revision_id"])),
        reviews=_reviews_for(conn, str(revision["revision_id"])),
        history=history,
        warnings=warnings,
        contradictions=contradictions,
        duplicate_of=str(duplicate["entry_id"]) if duplicate is not None else None,
    )


class KnowledgeManager:
    """Canonical knowledge writes. Every mutation runs in ``db.transaction()``."""

    def __init__(
        self,
        config: Config,
        db: Database,
        evidence: EvidenceStore,
        *,
        clock: Callable[[], float],
        event_sink: EventSink | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.evidence = evidence
        self._clock = clock
        self._events = event_sink
        self._write_hooks: list[Callable[[sqlite3.Connection, ChangeEvent], None]] = []

    def register_write_hook(self, hook: Callable[[sqlite3.Connection, ChangeEvent], None]) -> None:
        """Register a callback invoked inside the canonical write transaction.

        Hooks run after the change event has been appended and before commit.
        An exception from a hook rolls back the whole transaction.
        """
        if not callable(hook):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "write hook must be callable")
        if hook not in self._write_hooks:
            self._write_hooks.append(hook)

    def _notify_write_hooks(
        self,
        conn: sqlite3.Connection,
        *,
        action: ChangeAction | str,
        entry_id: str | None,
        revision_id: str | None,
    ) -> None:
        if not self._write_hooks:
            return
        resolved = action.value if isinstance(action, ChangeAction) else str(action)
        event = ChangeEvent(action=resolved, entry_id=entry_id, revision_id=revision_id)
        for hook in list(self._write_hooks):
            hook(conn, event)

    # -- helpers ---------------------------------------------------------
    def _now(self) -> datetime:
        return now_from(self._clock)

    def _change_event_retention(self) -> timedelta:
        seconds = int(
            getattr(
                self.config.limits,
                "change_event_retention_s",
                int(CHANGE_EVENT_RETENTION.total_seconds()),
            )
        )
        return timedelta(seconds=max(1, seconds))

    def _emit(self, event: dict[str, Any]) -> None:
        if self._events is not None:
            self._events(event)

    def _audit(
        self,
        conn: sqlite3.Connection,
        *,
        actor: str | None,
        action: str,
        object_type: str | None = None,
        object_id: str | None = None,
        details: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> None:
        self._emit(
            audit(
                conn,
                at or self._now(),
                actor_agent_id=actor,
                action=action,
                object_type=object_type,
                object_id=object_id,
                details=details,
            )
        )

    def _validate_payload(self, payload: EntryPayload) -> None:
        claim_bytes = len(payload.claim.encode("utf-8"))
        if claim_bytes > self.config.limits.claim_body_bytes:
            raise ServiceError(
                ErrorCode.BUDGET_EXCEEDED,
                f"claim exceeds the {self.config.limits.claim_body_bytes} byte limit",
                details={"claim_bytes": claim_bytes},
            )
        title_bytes = len(payload.title.encode("utf-8"))
        if title_bytes > _MAX_TITLE_BYTES:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                f"title exceeds the {_MAX_TITLE_BYTES} byte limit",
                details={"title_bytes": title_bytes},
            )
        if _CONTROL_CHARS.search(payload.title) or _CONTROL_CHARS.search(payload.claim):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "control characters are not allowed")
        if _HOSTILE_FORMATTING.search(payload.title) or _HOSTILE_FORMATTING.search(payload.claim):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invisible formatting characters are not allowed")
        if len(payload.tags) > _MAX_TAGS:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"at most {_MAX_TAGS} tags are allowed")
        for tag in payload.tags:
            if len(tag.encode("utf-8")) > _MAX_TAG_BYTES:
                raise ServiceError(ErrorCode.INVALID_ARGUMENT, "a tag exceeds the 64 byte limit")
            if _CONTROL_CHARS.search(tag) or _HOSTILE_FORMATTING.search(tag):
                raise ServiceError(ErrorCode.INVALID_ARGUMENT, "control characters are not allowed in tags")
        if len(payload.sources) > _MAX_SOURCE_REFS:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"at most {_MAX_SOURCE_REFS} sources are allowed")
        if len(payload.evidence) > _MAX_EVIDENCE_REFS:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT, f"at most {_MAX_EVIDENCE_REFS} evidence refs are allowed"
            )
        if len(payload.provenance) > _MAX_PROVENANCE_REFS:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                f"at most {_MAX_PROVENANCE_REFS} provenance refs are allowed",
            )
        secret_fields: list[str] = []
        secret_labels: list[str] = []

        def check_text(field: str, text: str | None, *, max_bytes: int | None = None) -> None:
            if text is None:
                return
            if _CONTROL_CHARS.search(text) or _HOSTILE_FORMATTING.search(text):
                raise ServiceError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"control or invisible formatting characters are not allowed in {field}",
                )
            if max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
                raise ServiceError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"{field} exceeds the {max_bytes} byte limit",
                    details={"field": field},
                )
            labels = scan_for_credentials(text)
            if labels:
                if field not in secret_fields:
                    secret_fields.append(field)
                for label in labels:
                    if label not in secret_labels:
                        secret_labels.append(label)

        prose_limit = self.config.limits.claim_body_bytes
        check_text("title", payload.title, max_bytes=_MAX_TITLE_BYTES)
        check_text("claim", payload.claim, max_bytes=prose_limit)
        check_text("conditions", payload.conditions, max_bytes=prose_limit)
        check_text("expected_result", payload.expected_result, max_bytes=prose_limit)
        check_text("limitations", payload.limitations, max_bytes=prose_limit)
        for tag in payload.tags:
            check_text("tags", tag, max_bytes=_MAX_TAG_BYTES)
        for source in payload.sources:
            check_text("sources.detail", source.detail, max_bytes=prose_limit)
            check_text("sources.uri", source.uri, max_bytes=2048)
            check_text("sources.identity", source.identity, max_bytes=2048)
            check_text("sources.snapshot_hash", source.snapshot_hash, max_bytes=256)
            check_text("sources.kind", source.kind, max_bytes=128)
            check_text("sources.role", source.role, max_bytes=128)
        if secret_fields:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "credential material is not allowed in stored content",
                details={"fields": secret_fields, "labels": secret_labels},
            )

    @staticmethod
    def _request_hash_material(request: Any) -> dict[str, Any]:
        material = request.model_dump(mode="json", exclude={"idempotency_key"})
        entry = getattr(request, "entry", None)
        if (
            entry is not None
            and hasattr(entry, "model_fields_set")
            and "observed_at" not in entry.model_fields_set
        ):
            material["entry"] = entry.model_dump(mode="json", exclude={"observed_at"})
        return dict(material)

    @staticmethod
    def _canonical_request_hash(request: Any) -> str:
        encoded = json.dumps(
            KnowledgeManager._request_hash_material(request),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _idempotent_get(
        self,
        conn: sqlite3.Connection,
        key: str | None,
        scope: str,
        request_hash: str,
    ) -> WriteResult | None:
        if not key:
            return None
        row = conn.execute(
            "SELECT scope, response, request_hash, invalidated_at FROM idempotency_records WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        if row["invalidated_at"] is not None:
            raise ServiceError(
                ErrorCode.CONFLICT,
                "idempotency record was invalidated and cannot be replayed",
            )
        if str(row["scope"]) != scope:
            raise ServiceError(
                ErrorCode.CONFLICT, "idempotency key was already used for a different operation"
            )
        stored_hash = row["request_hash"]
        if stored_hash is None:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not bound to a payload")
        if str(stored_hash) != request_hash:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency key was reused with a different payload")
        try:
            stored = json.loads(str(row["response"]))
            return WriteResult.model_validate(stored).model_copy(update={"idempotent": True})
        except (TypeError, ValueError) as exc:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not replayable") from exc

    @staticmethod
    def _idempotent_put(
        conn: sqlite3.Connection,
        key: str | None,
        scope: str,
        request_hash: str,
        result: WriteResult,
        at: datetime,
        *,
        operation: str,
        namespace: str | None,
        principal: str,
    ) -> None:
        if not key:
            return
        payload = json.dumps(result.model_dump(mode="json"), sort_keys=True)
        conn.execute(
            "INSERT INTO idempotency_records "
            "(key, scope, response, created_at, request_hash, operation, namespace, principal) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                scope,
                payload,
                iso(at),
                request_hash,
                operation,
                namespace,
                principal,
            ),
        )

    @staticmethod
    def _checkpoint_request_hash(request: CaptureCheckpointRequest) -> str:
        items: list[dict[str, Any]] = []
        for item in request.items:
            exclude_fields: set[str] = set()
            if "observed_at" not in item.entry.model_fields_set:
                exclude_fields.add("observed_at")
            entry_data = item.entry.model_dump(mode="json", exclude=exclude_fields or None)
            item_data = item.model_dump(mode="json", exclude={"entry"})
            item_data["entry"] = entry_data
            items.append(item_data)
        material = {
            "namespace": request.namespace,
            "event": request.event,
            "items": items,
        }
        encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _idempotent_get_strict(
        self,
        conn: sqlite3.Connection,
        *,
        key: str,
        scope: str,
        request_hash: str,
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT scope, response, request_hash, invalidated_at FROM idempotency_records WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        if row["invalidated_at"] is not None:
            raise ServiceError(
                ErrorCode.CONFLICT,
                "idempotency record was invalidated and cannot be replayed",
            )
        if str(row["scope"]) != scope:
            raise ServiceError(
                ErrorCode.CONFLICT, "idempotency key was already used for a different operation"
            )
        stored_hash = row["request_hash"]
        if stored_hash is None:
            raise ServiceError(
                ErrorCode.CONFLICT,
                "idempotency record is not bound to a payload",
            )
        if str(stored_hash) != request_hash:
            raise ServiceError(
                ErrorCode.CONFLICT,
                "idempotency key was reused with a different payload",
            )
        try:
            decoded = json.loads(str(row["response"]))
        except (TypeError, ValueError) as exc:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not replayable") from exc
        if not isinstance(decoded, dict) or not decoded:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not replayable")
        return decoded

    @staticmethod
    def _idempotent_put_strict(
        conn: sqlite3.Connection,
        *,
        key: str,
        scope: str,
        request_hash: str,
        operation: str,
        namespace: str | None,
        principal: str,
        result: Any,
        at: datetime,
    ) -> None:
        payload = json.dumps(result.model_dump(mode="json"), sort_keys=True)
        conn.execute(
            "INSERT INTO idempotency_records "
            "(key, scope, response, created_at, request_hash, operation, namespace, principal) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                scope,
                payload,
                iso(at),
                request_hash,
                operation,
                namespace,
                principal,
            ),
        )

    def _corroborate_revision(
        self,
        conn: sqlite3.Connection,
        *,
        revision_id: str,
        payload: EntryPayload,
        author_agent_id: str,
        author_root_id: str,
        at: datetime,
    ) -> bool:
        """Bind new evidence to an existing revision without raising trust.

        Returns ``True`` only when at least one append-only corroboration row
        was added. Exact repeated evidence is a no-op.
        """
        added = False
        detail_provenance = json.dumps(
            {
                "provenance": [item.model_dump(mode="json") for item in payload.provenance],
                "sources": [item.model_dump(mode="json") for item in payload.sources],
                "author_root_id": author_root_id,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        for ref in payload.evidence:
            row = conn.execute(
                "SELECT revision_id FROM evidence_objects WHERE evidence_id = ?",
                (ref.evidence_id,),
            ).fetchone()
            if row is None:
                if not self.evidence.exists(ref.evidence_id):
                    raise ServiceError(
                        ErrorCode.INVALID_ARGUMENT,
                        "evidence object is not registered",
                        details={"evidence_id": ref.evidence_id},
                    )
                sha = ref.evidence_id[3:]
                storage_path = f"{sha[:2]}/{sha[2:4]}/{sha}"
                try:
                    size_bytes = (self.evidence.root / storage_path).stat().st_size
                except OSError as exc:
                    raise ServiceError(ErrorCode.INVALID_ARGUMENT, "evidence object is not readable") from exc
                conn.execute(
                    """
                    INSERT INTO evidence_objects
                        (evidence_id, sha256, size_bytes, media_type, storage_path, name, redacted,
                         created_at, revision_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ref.evidence_id,
                        ref.sha256 or sha,
                        size_bytes,
                        ref.media_type or "application/octet-stream",
                        storage_path,
                        ref.name,
                        int(ref.redacted),
                        iso(at),
                        revision_id,
                    ),
                )
            else:
                attached = row["revision_id"]
                if attached is not None:
                    if str(attached) == revision_id:
                        continue
                    raise ServiceError(
                        ErrorCode.INVALID_ARGUMENT,
                        "evidence object is already attached to another revision",
                        details={"evidence_id": ref.evidence_id},
                    )
                conn.execute(
                    "UPDATE evidence_objects SET revision_id = ?, name = COALESCE(?, name) "
                    "WHERE evidence_id = ?",
                    (revision_id, ref.name, ref.evidence_id),
                )
            detail_material = json.dumps(
                {
                    "evidence": ref.model_dump(mode="json"),
                    "provenance": detail_provenance,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            detail_hash = hashlib.sha256(detail_material.encode("utf-8")).hexdigest()
            corroboration_id = stable_id("cor", revision_id, ref.evidence_id, detail_hash, length=32)
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO revision_corroborations
                    (corroboration_id, revision_id, evidence_id, sha256, author_agent_id,
                     author_root_id, detail_hash, provenance, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    corroboration_id,
                    revision_id,
                    ref.evidence_id,
                    ref.sha256 or ref.evidence_id[3:],
                    author_agent_id,
                    author_root_id,
                    detail_hash,
                    detail_provenance,
                    iso(at),
                ),
            )
            if int(cursor.rowcount or 0) > 0:
                added = True
        if added:
            row = conn.execute(
                "SELECT e.entry_id, e.namespace FROM entry_revisions r "
                "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
                (revision_id,),
            ).fetchone()
            if row is not None:
                append_change_event(
                    conn,
                    namespace=str(row["namespace"]),
                    entry_id=str(row["entry_id"]),
                    revision_id=revision_id,
                    action=ChangeAction.UPDATED,
                    at=at,
                )
                self._notify_write_hooks(
                    conn,
                    action=ChangeAction.UPDATED,
                    entry_id=str(row["entry_id"]),
                    revision_id=revision_id,
                )
        return added

    @staticmethod
    def _semantic_match(
        conn: sqlite3.Connection,
        *,
        namespace: str,
        semantic: str,
        entry_id: str | None = None,
    ) -> sqlite3.Row | None:
        if entry_id is not None:
            row: sqlite3.Row | None = conn.execute(
                """
                SELECT r.revision_id, r.entry_id, r.lifecycle, r.evidence_class
                FROM entry_revisions r
                JOIN revision_policy rp ON rp.revision_id = r.revision_id
                WHERE r.entry_id = ? AND rp.semantic_hash = ?
                ORDER BY
                    CASE WHEN r.revision_id = (
                        SELECT current_revision_id FROM entries WHERE entry_id = ?
                    ) THEN 0 ELSE 1 END,
                    r.created_at DESC
                LIMIT 1
                """,
                (entry_id, semantic, entry_id),
            ).fetchone()
            return row
        namespace_row: sqlite3.Row | None = conn.execute(
            """
            SELECT r.revision_id, r.entry_id, r.lifecycle, r.evidence_class
            FROM revision_policy rp
            JOIN entry_revisions r ON r.revision_id = rp.revision_id
            JOIN entries e ON e.entry_id = r.entry_id
            WHERE rp.semantic_hash = ?
              AND e.namespace = ?
              AND r.lifecycle NOT IN ('archived', 'superseded')
            ORDER BY r.created_at DESC
            LIMIT 1
            """,
            (semantic, namespace),
        ).fetchone()
        return namespace_row

    def _enforce_candidate_quota(self, conn: sqlite3.Connection, agent_id: str, at: datetime) -> None:
        window_start = iso(at - timedelta(hours=1))
        family = conn.execute("SELECT root_agent_id FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        family_limit = self.config.limits.candidate_writes_per_hour
        if family is not None:
            # Stop after ``family_limit`` matching rows: the quota decision only
            # needs whether the count reached the configured bound.
            used = conn.execute(
                "SELECT COUNT(*) AS n FROM ("
                "SELECT 1 FROM entry_revisions r "
                "JOIN agents a ON a.agent_id = r.author_agent_id "
                "WHERE r.lifecycle = 'candidate' AND r.created_at > ? AND a.root_agent_id = ? "
                "LIMIT ?"
                ")",
                (window_start, str(family["root_agent_id"]), family_limit),
            ).fetchone()
            if int(used["n"]) >= family_limit:
                raise ServiceError(
                    ErrorCode.RATE_LIMITED,
                    f"candidate write budget of {family_limit} per root family per hour is exhausted",
                    retry_after_s=60,
                )
        global_limit = self.config.limits.candidate_writes_per_hour_global
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM ("
            "SELECT 1 FROM entry_revisions "
            "WHERE lifecycle = 'candidate' AND created_at > ? "
            "LIMIT ?"
            ")",
            (window_start, global_limit),
        ).fetchone()
        if int(total["n"]) >= global_limit:
            raise ServiceError(
                ErrorCode.RATE_LIMITED,
                "global candidate write budget is exhausted",
                retry_after_s=60,
            )

    def _insert_revision(
        self,
        conn: sqlite3.Connection,
        *,
        entry_id: str,
        prev_revision_id: str | None,
        namespace: str,
        payload: EntryPayload,
        author_agent_id: str,
        author_root_id: str,
        lifecycle: Lifecycle,
        evidence_class: EvidenceClass,
        last_verified_at: datetime | None,
        digest: str,
        at: datetime,
        revision_id: str | None = None,
        applies_all: Iterable[ScopeDimension | str] = (),
        importance: int = 3,
        scope_mode: ScopeMode | None = None,
        review_after: datetime | None = None,
        readable_namespaces: Collection[str] | None = None,
    ) -> str:
        revision = revision_id or (stable_id("rev", entry_id, iso(at), digest, length=32))
        conn.execute(
            """
            INSERT INTO entry_revisions
                (revision_id, entry_id, prev_revision_id, kind, title, claim, conditions,
                 expected_result, limitations, tags, scope, observed_at, valid_from, valid_until,
                 last_verified_at, author_agent_id, author_root_id, contributors, source_role,
                 evidence_class, sensitivity, lifecycle, content_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                revision,
                entry_id,
                prev_revision_id,
                payload.kind.value,
                payload.title,
                payload.claim,
                payload.conditions,
                payload.expected_result,
                payload.limitations,
                json.dumps(list(payload.tags)),
                canonical_scope(payload.scope),
                iso(payload.observed_at),
                iso(payload.valid_from) if payload.valid_from is not None else None,
                iso(payload.valid_until) if payload.valid_until is not None else None,
                iso(last_verified_at) if last_verified_at is not None else None,
                author_agent_id,
                author_root_id,
                json.dumps(list(payload.contributors)),
                payload.source_role,
                evidence_class.value,
                payload.sensitivity,
                lifecycle.value,
                digest,
                iso(at),
            ),
        )
        if lifecycle is Lifecycle.PUBLISHED:
            mark_revision_published(conn, revision, at)
        self._insert_sources(conn, revision, payload.sources, at)
        self._attach_evidence(conn, revision, payload.evidence, at)
        allowed_namespaces = set(readable_namespaces) if readable_namespaces is not None else {namespace}
        _validate_provenance_targets(
            conn,
            payload.provenance,
            readable_namespaces=allowed_namespaces,
        )
        for relation in payload.provenance:
            self._insert_provenance(conn, revision, relation.to_revision_id, relation.relation, at)
        self._insert_fts(conn, entry_id, revision, payload)
        effective_applies = [*payload.applies_all, *applies_all]
        applicability = build_applicability(payload.scope, effective_applies)
        semantic = semantic_hash(
            namespace,
            payload.kind,
            payload.title,
            payload.claim,
            payload.scope,
            conditions=payload.conditions,
            expected_result=payload.expected_result,
            limitations=payload.limitations,
            applicability=applicability,
            valid_from=payload.valid_from,
            valid_until=payload.valid_until,
        )
        explicit = bool(applicability["applies_all"])
        resolved_mode = scope_mode or (ScopeMode.EXPLICIT if explicit else ScopeMode.EXACT)
        if resolved_mode in (ScopeMode.EXPLICIT, ScopeMode.BROAD) and not explicit:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "scope_mode 'broad' requires at least one applies_all dimension",
            )
        if resolved_mode == ScopeMode.EXACT and explicit:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "scope_mode 'exact' contradicts applies_all",
            )
        _upsert_revision_policy(
            conn,
            revision_id=revision,
            applicability=applicability,
            importance=importance,
            scope_mode=resolved_mode,
            review_after=review_after,
            semantic=semantic,
        )
        _upsert_discovery(
            conn,
            revision_id=revision,
            entry_id=entry_id,
            namespace=namespace,
            lifecycle=lifecycle,
            scope=payload.scope,
            claim=payload.claim,
            valid_from=payload.valid_from,
            valid_until=payload.valid_until,
        )
        enqueue_outbox(
            conn,
            operation="index.revision",
            revision_id=revision,
            at=at,
            payload={"content_hash": digest},
        )
        return revision

    @staticmethod
    def _insert_provenance(
        conn: sqlite3.Connection,
        from_revision_id: str,
        to_revision_id: str,
        relation: str,
        at: datetime,
    ) -> None:
        conn.execute(
            "INSERT INTO provenance_edges (edge_id, from_revision_id, to_revision_id, relation, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                stable_id("prv", from_revision_id, to_revision_id, relation, iso(at)),
                from_revision_id,
                to_revision_id,
                relation,
                iso(at),
            ),
        )

    @staticmethod
    def _insert_sources(
        conn: sqlite3.Connection,
        revision_id: str,
        sources: Iterable[SourceRef],
        at: datetime,
    ) -> None:
        for source in sources:
            source_id = source.source_id or (stable_id("src", revision_id, source.kind, source.uri or ""))
            conn.execute(
                """
                INSERT INTO sources
                    (source_id, revision_id, kind, role, identity, uri, snapshot_hash, trust,
                     detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    revision_id,
                    source.kind,
                    source.role,
                    source.identity,
                    source.uri,
                    source.snapshot_hash,
                    source.trust,
                    source.detail,
                    iso(source.created_at or at),
                ),
            )

    def _attach_evidence(
        self,
        conn: sqlite3.Connection,
        revision_id: str,
        refs: Iterable[EvidenceRef],
        at: datetime,
    ) -> None:
        for ref in refs:
            row = conn.execute(
                "SELECT evidence_id, revision_id FROM evidence_objects WHERE evidence_id = ?",
                (ref.evidence_id,),
            ).fetchone()
            if row is None:
                if not self.evidence.exists(ref.evidence_id):
                    raise ServiceError(
                        ErrorCode.INVALID_ARGUMENT,
                        "evidence object is not registered",
                        details={"evidence_id": ref.evidence_id},
                    )
                sha = ref.evidence_id[3:]
                storage_path = f"{sha[:2]}/{sha[2:4]}/{sha}"
                try:
                    size_bytes = (self.evidence.root / storage_path).stat().st_size
                except OSError as exc:
                    raise ServiceError(ErrorCode.INVALID_ARGUMENT, "evidence object is not readable") from exc
                conn.execute(
                    """
                    INSERT INTO evidence_objects
                        (evidence_id, sha256, size_bytes, media_type, storage_path, name, redacted,
                         created_at, revision_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ref.evidence_id,
                        ref.sha256 or sha,
                        size_bytes,
                        ref.media_type or "application/octet-stream",
                        storage_path,
                        ref.name,
                        int(ref.redacted),
                        iso(at),
                        revision_id,
                    ),
                )
            else:
                attached = row["revision_id"]
                if attached is not None and str(attached) != revision_id:
                    raise ServiceError(
                        ErrorCode.INVALID_ARGUMENT,
                        "evidence object is already attached to another revision",
                        details={"evidence_id": ref.evidence_id},
                    )
                # A name supplied with the attachment is kept; an omitted name
                # never erases a name an earlier write recorded.
                conn.execute(
                    "UPDATE evidence_objects SET revision_id = ?, name = COALESCE(?, name) "
                    "WHERE evidence_id = ?",
                    (revision_id, ref.name, ref.evidence_id),
                )

    @staticmethod
    def _insert_fts(conn: sqlite3.Connection, entry_id: str, revision_id: str, payload: EntryPayload) -> None:
        conn.execute(
            "INSERT INTO entry_fts (entry_id, revision_id, title, claim, conditions, tags) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                entry_id,
                revision_id,
                payload.title,
                payload.claim,
                payload.conditions,
                json.dumps(list(payload.tags)),
            ),
        )

    @staticmethod
    def _enqueue_review(conn: sqlite3.Connection, entry_id: str, revision_id: str, at: datetime) -> None:
        conn.execute(
            "INSERT INTO review_jobs (job_id, entry_id, revision_id, state, priority, created_at, "
            "attempts, lease_owner, lease_id, lease_expires_at) "
            "VALUES (?, ?, ?, 'queued', 0.0, ?, 0, NULL, NULL, NULL)",
            (stable_id("job", revision_id, iso(at)), entry_id, revision_id, iso(at)),
        )

    @staticmethod
    def _dedupe_lookup(conn: sqlite3.Connection, namespace: str, digest: str) -> str | None:
        row = conn.execute(
            "SELECT e.entry_id FROM entry_revisions r JOIN entries e "
            "ON e.entry_id = r.entry_id AND e.current_revision_id = r.revision_id "
            "WHERE r.content_hash = ? AND e.namespace = ? "
            "AND r.lifecycle != 'archived' ORDER BY e.created_at LIMIT 1",
            (digest, namespace),
        ).fetchone()
        return str(row["entry_id"]) if row is not None else None

    # -- public writes ---------------------------------------------------
    def record(self, session: Any, request: RecordRequest) -> WriteResult:
        at = self._now()
        self._validate_payload(request.entry)
        digest = content_hash(
            request.namespace,
            request.entry.kind,
            request.entry.title,
            request.entry.claim,
            request.entry.scope,
        )
        request_hash = self._canonical_request_hash(request)
        scope_key = f"record:{session.agent_id}:{request.namespace}"
        principal = f"{session.agent_id}:{session.root_agent_id}"
        with self.db.transaction() as conn:
            require_namespace(conn, request.namespace)
            require_write(conn, session.agent_id, request.namespace, at)
            readable = readable_namespaces(conn, session.agent_id, at)
            cached = self._idempotent_get(conn, request.idempotency_key, scope_key, request_hash)
            if cached is not None:
                return cached
            existing = self._dedupe_lookup(conn, request.namespace, digest)
            if existing is not None:
                existing_row = conn.execute(
                    "SELECT current_revision_id FROM entries WHERE entry_id = ?", (existing,)
                ).fetchone()
                if existing_row is not None and existing_row["current_revision_id"] is not None:
                    self._corroborate_revision(
                        conn,
                        revision_id=str(existing_row["current_revision_id"]),
                        payload=request.entry,
                        author_agent_id=session.agent_id,
                        author_root_id=session.root_agent_id,
                        at=at,
                    )
                detail = build_entry_detail(conn, existing, readable_namespaces=readable)
                result = WriteResult(entry=detail, duplicate=True, created=False)
                self._idempotent_put(
                    conn,
                    request.idempotency_key,
                    scope_key,
                    request_hash,
                    result,
                    at,
                    operation="record",
                    namespace=request.namespace,
                    principal=principal,
                )
                return result
            self._enforce_candidate_quota(conn, session.agent_id, at)
            role = effective_role(conn, session.agent_id, request.namespace, at)
            trusted = role is not None and ROLE_RANK[role] >= ROLE_RANK[NamespaceRole.OPERATOR]
            lifecycle = (request.entry.lifecycle or Lifecycle.PUBLISHED) if trusted else Lifecycle.CANDIDATE
            evidence_class = request.entry.evidence_class if trusted else EvidenceClass.UNVERIFIED
            if trusted and lifecycle == Lifecycle.PUBLISHED and evidence_class == EvidenceClass.UNVERIFIED:
                evidence_class = EvidenceClass.OPERATOR_CONFIRMED
            last_verified = request.entry.last_verified_at if trusted else None
            if trusted and last_verified is None:
                last_verified = at
            entry_id = stable_id("ent", request.namespace, digest, iso(at))
            conn.execute(
                "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, "
                "current_revision_id) VALUES (?, ?, ?, ?, NULL)",
                (entry_id, request.namespace, iso(at), session.agent_id),
            )
            revision_id = self._insert_revision(
                conn,
                entry_id=entry_id,
                prev_revision_id=None,
                namespace=request.namespace,
                payload=request.entry,
                author_agent_id=session.agent_id,
                author_root_id=session.root_agent_id,
                lifecycle=lifecycle,
                evidence_class=evidence_class,
                last_verified_at=last_verified,
                digest=digest,
                at=at,
                readable_namespaces=readable,
            )
            conn.execute(
                "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
                (revision_id, entry_id),
            )
            if lifecycle == Lifecycle.CANDIDATE:
                self._enqueue_review(conn, entry_id, revision_id, at)
            self._notify_write_hooks(
                conn,
                action=ChangeAction.CREATED,
                entry_id=entry_id,
                revision_id=revision_id,
            )
            self._audit(
                conn,
                actor=session.agent_id,
                action="entry.record",
                object_type="entry",
                object_id=entry_id,
                details={
                    "namespace": request.namespace,
                    "revision_id": revision_id,
                    "lifecycle": lifecycle.value,
                },
                at=at,
            )
            detail = build_entry_detail(conn, entry_id, revision_id, readable_namespaces=readable)
            detail = _with_warnings(
                detail,
                _clamp_warnings(
                    request.entry,
                    lifecycle=lifecycle,
                    evidence_class=evidence_class,
                    last_verified_at=last_verified,
                ),
            )
            result = WriteResult(entry=detail, duplicate=False, created=True)
            self._idempotent_put(
                conn,
                request.idempotency_key,
                scope_key,
                request_hash,
                result,
                at,
                operation="record",
                namespace=request.namespace,
                principal=principal,
            )
            return result

    def propose_revision(self, session: Any, request: ProposeRevisionRequest) -> WriteResult:
        at = self._now()
        self._validate_payload(request.entry)
        request_hash = self._canonical_request_hash(request)
        scope_key = f"propose:{session.agent_id}:{request.entry_id}"
        principal = f"{session.agent_id}:{session.root_agent_id}"
        with self.db.transaction() as conn:
            entry = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (request.entry_id,)).fetchone()
            if entry is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
            namespace = str(entry["namespace"])
            require_write(conn, session.agent_id, namespace, at)
            readable = readable_namespaces(conn, session.agent_id, at)
            cached = self._idempotent_get(conn, request.idempotency_key, scope_key, request_hash)
            if cached is not None:
                return cached
            current_revision_id = entry["current_revision_id"]
            if current_revision_id is None:
                raise ServiceError(ErrorCode.CONFLICT, "entry has no current revision")
            if str(current_revision_id) != request.expected_revision:
                raise ServiceError(
                    ErrorCode.REVISION_CONFLICT,
                    "expected_revision does not match the current revision",
                    details={"current_revision_id": str(current_revision_id)},
                )
            digest = content_hash(
                namespace,
                request.entry.kind,
                request.entry.title,
                request.entry.claim,
                request.entry.scope,
            )
            current = conn.execute(
                "SELECT content_hash FROM entry_revisions WHERE revision_id = ?",
                (current_revision_id,),
            ).fetchone()
            if current is not None and str(current["content_hash"]) == digest:
                self._corroborate_revision(
                    conn,
                    revision_id=str(current_revision_id),
                    payload=request.entry,
                    author_agent_id=session.agent_id,
                    author_root_id=session.root_agent_id,
                    at=at,
                )
                detail = build_entry_detail(
                    conn,
                    request.entry_id,
                    str(current_revision_id),
                    readable_namespaces=readable,
                )
                result = WriteResult(entry=detail, duplicate=True, created=False)
                self._idempotent_put(
                    conn,
                    request.idempotency_key,
                    scope_key,
                    request_hash,
                    result,
                    at,
                    operation="propose_revision",
                    namespace=namespace,
                    principal=principal,
                )
                return result
            prior = conn.execute(
                "SELECT revision_id FROM entry_revisions WHERE entry_id = ? AND content_hash = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (request.entry_id, digest),
            ).fetchone()
            if prior is not None:
                self._corroborate_revision(
                    conn,
                    revision_id=str(prior["revision_id"]),
                    payload=request.entry,
                    author_agent_id=session.agent_id,
                    author_root_id=session.root_agent_id,
                    at=at,
                )
                detail = build_entry_detail(
                    conn,
                    request.entry_id,
                    str(prior["revision_id"]),
                    readable_namespaces=readable,
                )
                result = WriteResult(entry=detail, duplicate=True, created=False)
                self._idempotent_put(
                    conn,
                    request.idempotency_key,
                    scope_key,
                    request_hash,
                    result,
                    at,
                    operation="propose_revision",
                    namespace=namespace,
                    principal=principal,
                )
                return result
            self._enforce_candidate_quota(conn, session.agent_id, at)
            revision_id = self._insert_revision(
                conn,
                entry_id=request.entry_id,
                prev_revision_id=str(current_revision_id),
                namespace=namespace,
                payload=request.entry,
                author_agent_id=session.agent_id,
                author_root_id=session.root_agent_id,
                lifecycle=Lifecycle.CANDIDATE,
                evidence_class=EvidenceClass.UNVERIFIED,
                last_verified_at=None,
                digest=digest,
                at=at,
                readable_namespaces=readable,
            )
            self._insert_provenance(conn, revision_id, str(current_revision_id), "derived_from", at)
            _invalidate_summaries_for_entry(conn, request.entry_id, at)
            self._enqueue_review(conn, request.entry_id, revision_id, at)
            self._notify_write_hooks(
                conn,
                action=ChangeAction.CREATED,
                entry_id=request.entry_id,
                revision_id=revision_id,
            )
            self._audit(
                conn,
                actor=session.agent_id,
                action="entry.propose_revision",
                object_type="entry",
                object_id=request.entry_id,
                details={"revision_id": revision_id, "expected_revision": request.expected_revision},
                at=at,
            )
            detail = build_entry_detail(conn, request.entry_id, revision_id, readable_namespaces=readable)
            detail = _with_warnings(
                detail,
                (
                    *_clamp_warnings(
                        request.entry,
                        lifecycle=Lifecycle.CANDIDATE,
                        evidence_class=EvidenceClass.UNVERIFIED,
                        last_verified_at=None,
                    ),
                    _pending_revision_warning(revision_id, str(current_revision_id)),
                ),
            )
            result = WriteResult(
                entry=detail,
                duplicate=False,
                created=True,
                pending_revision_id=revision_id,
            )
            self._idempotent_put(
                conn,
                request.idempotency_key,
                scope_key,
                request_hash,
                result,
                at,
                operation="propose_revision",
                namespace=namespace,
                principal=principal,
            )
            return result

    def capture_checkpoint(self, session: Any, request: CaptureCheckpointRequest) -> CaptureCheckpointResult:
        """Atomically capture one checkpoint (1-3 items) within one namespace."""
        at = self._now()
        if _CONTROL_CHARS.search(request.event) or _HOSTILE_FORMATTING.search(request.event):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "event name contains invalid characters")
        event_labels = scan_for_credentials(request.event)
        if event_labels:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "credential material is not allowed in checkpoint metadata",
                details={"labels": event_labels},
            )
        for item in request.items:
            self._validate_payload(item.entry)
            for ref in item.entry.evidence:
                if not self.evidence.exists(ref.evidence_id):
                    raise ServiceError(
                        ErrorCode.INVALID_ARGUMENT,
                        "evidence object is not registered",
                        details={"evidence_id": ref.evidence_id},
                    )
        scope_key = f"capture_checkpoint:{session.agent_id}:{session.root_agent_id}:{request.namespace}"
        request_hash = self._checkpoint_request_hash(request)
        with self.db.transaction() as conn:
            require_namespace(conn, request.namespace)
            require_write(conn, session.agent_id, request.namespace, at)
            readable = readable_namespaces(conn, session.agent_id, at)
            cached_data = self._idempotent_get_strict(
                conn,
                key=request.idempotency_key,
                scope=scope_key,
                request_hash=request_hash,
            )
            if cached_data is not None:
                cached = CaptureCheckpointResult.model_validate(cached_data)
                for item_result in cached.items:
                    visible = conn.execute(
                        "SELECT 1 FROM entries WHERE entry_id = ? AND namespace = ?",
                        (item_result.entry_id, request.namespace),
                    ).fetchone()
                    if visible is None:
                        raise ServiceError(
                            ErrorCode.CONFLICT,
                            "idempotency result is no longer valid after deletion",
                        )
                return cached.model_copy(update={"idempotent": True})
            role = effective_role(conn, session.agent_id, request.namespace, at)
            trusted = role is not None and ROLE_RANK[role] >= ROLE_RANK[NamespaceRole.OPERATOR]
            results: list[CheckpointResultItem] = []
            batch_seen: dict[tuple[str, str | None], CheckpointResultItem] = {}
            for item in request.items:
                results.append(
                    self._checkpoint_item(
                        conn,
                        session=session,
                        request=request,
                        item=item,
                        trusted=trusted,
                        at=at,
                        batch_seen=batch_seen,
                        readable_namespaces=readable,
                    )
                )
            result = CaptureCheckpointResult(items=tuple(results), idempotent=False)
            self._idempotent_put_strict(
                conn,
                key=request.idempotency_key,
                scope=scope_key,
                request_hash=request_hash,
                operation="capture_checkpoint",
                namespace=request.namespace,
                principal=f"{session.agent_id}:{session.root_agent_id}",
                result=result,
                at=at,
            )
            self._audit(
                conn,
                actor=session.agent_id,
                action="checkpoint.capture",
                object_type="namespace",
                object_id=request.namespace,
                details={
                    "event": request.event,
                    "actions": [entry.action for entry in result.items],
                    "entry_ids": [entry.entry_id for entry in result.items],
                    "revision_ids": [entry.revision_id for entry in result.items],
                },
                at=at,
            )
            return result

    def _checkpoint_item(
        self,
        conn: sqlite3.Connection,
        *,
        session: Any,
        request: CaptureCheckpointRequest,
        item: CheckpointItem,
        trusted: bool,
        at: datetime,
        batch_seen: dict[tuple[str, str | None], CheckpointResultItem],
        readable_namespaces: Collection[str] | None = None,
    ) -> CheckpointResultItem:
        current_revision_id: str | None = None
        if item.entry_id is not None:
            entry_row = conn.execute(
                "SELECT * FROM entries WHERE entry_id = ? AND namespace = ?",
                (item.entry_id, request.namespace),
            ).fetchone()
            if entry_row is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
            current_revision_id = entry_row["current_revision_id"]
            if current_revision_id is None:
                raise ServiceError(ErrorCode.CONFLICT, "entry has no current revision")
            if str(current_revision_id) != item.expected_revision:
                raise ServiceError(
                    ErrorCode.REVISION_CONFLICT,
                    "expected_revision does not match the current revision",
                    details={"current_revision_id": str(current_revision_id)},
                )
            current_lifecycle = conn.execute(
                "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?",
                (str(current_revision_id),),
            ).fetchone()
            if current_lifecycle is None or str(current_lifecycle["lifecycle"]) in (
                "archived",
                "superseded",
            ):
                raise ServiceError(
                    ErrorCode.CONFLICT,
                    "an archived or superseded entry cannot receive a correction",
                )
        payload = item.entry
        if item.links:
            merged = list(payload.provenance)
            seen = {(link.to_revision_id, link.relation) for link in merged}
            for link in item.links:
                key = (link.to_revision_id, link.relation)
                if key not in seen:
                    merged.append(link)
                    seen.add(key)
            payload = payload.model_copy(update={"provenance": tuple(merged)})
        allowed_namespaces = (
            set(readable_namespaces) if readable_namespaces is not None else {request.namespace}
        )
        _validate_provenance_targets(
            conn,
            payload.provenance,
            readable_namespaces=allowed_namespaces,
        )
        effective_applies = [*payload.applies_all, *item.applies_all]
        applicability = build_applicability(payload.scope, effective_applies)
        semantic = semantic_hash(
            request.namespace,
            payload.kind,
            payload.title,
            payload.claim,
            payload.scope,
            conditions=payload.conditions,
            expected_result=payload.expected_result,
            limitations=payload.limitations,
            applicability=applicability,
            valid_from=payload.valid_from,
            valid_until=payload.valid_until,
        )
        batch_key = (semantic, item.entry_id)
        match = batch_seen.get(batch_key)
        if match is None:
            db_match = self._semantic_match(
                conn,
                namespace=request.namespace,
                semantic=semantic,
                entry_id=item.entry_id,
            )
            if db_match is not None:
                match = CheckpointResultItem(
                    action="duplicate",
                    entry_id=str(db_match["entry_id"]),
                    revision_id=str(db_match["revision_id"]),
                    lifecycle=Lifecycle(str(db_match["lifecycle"])),
                    evidence_class=EvidenceClass(str(db_match["evidence_class"])),
                )
        if match is not None:
            added = self._corroborate_revision(
                conn,
                revision_id=match.revision_id,
                payload=payload,
                author_agent_id=session.agent_id,
                author_root_id=session.root_agent_id,
                at=at,
            )
            if item.topics:
                before = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM revision_topics WHERE revision_id = ?",
                        (match.revision_id,),
                    ).fetchone()["n"]
                )
                link_revision_topics(
                    conn,
                    revision_id=match.revision_id,
                    namespace=request.namespace,
                    topics=item.topics,
                    at=at,
                )
                after = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM revision_topics WHERE revision_id = ?",
                        (match.revision_id,),
                    ).fetchone()["n"]
                )
                if after > before and not added:
                    match_row = conn.execute(
                        "SELECT e.entry_id, e.namespace FROM entry_revisions r "
                        "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
                        (match.revision_id,),
                    ).fetchone()
                    if match_row is not None:
                        append_change_event(
                            conn,
                            namespace=str(match_row["namespace"]),
                            entry_id=str(match_row["entry_id"]),
                            revision_id=match.revision_id,
                            action=ChangeAction.UPDATED,
                            at=at,
                        )
                        self._notify_write_hooks(
                            conn,
                            action=ChangeAction.UPDATED,
                            entry_id=str(match_row["entry_id"]),
                            revision_id=match.revision_id,
                        )
            duplicate_result = CheckpointResultItem(
                action="duplicate",
                entry_id=match.entry_id,
                revision_id=match.revision_id,
                lifecycle=match.lifecycle,
                evidence_class=match.evidence_class,
            )
            batch_seen[batch_key] = duplicate_result
            return duplicate_result
        digest = content_hash(
            request.namespace,
            payload.kind,
            payload.title,
            payload.claim,
            payload.scope,
        )
        self._enforce_candidate_quota(conn, session.agent_id, at)
        if item.entry_id is None:
            role = effective_role(conn, session.agent_id, request.namespace, at)
            trusted_item = bool(
                trusted or (role is not None and ROLE_RANK[role] >= ROLE_RANK[NamespaceRole.OPERATOR])
            )
            lifecycle = (payload.lifecycle or Lifecycle.PUBLISHED) if trusted_item else Lifecycle.CANDIDATE
            evidence_class = payload.evidence_class if trusted_item else EvidenceClass.UNVERIFIED
            if (
                trusted_item
                and lifecycle == Lifecycle.PUBLISHED
                and evidence_class == EvidenceClass.UNVERIFIED
            ):
                evidence_class = EvidenceClass.OPERATOR_CONFIRMED
            last_verified = payload.last_verified_at if trusted_item else None
            if trusted_item and last_verified is None:
                last_verified = at
            entry_id = stable_id("ent", request.namespace, semantic, iso(at))
            conn.execute(
                "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, "
                "current_revision_id) VALUES (?, ?, ?, ?, NULL)",
                (entry_id, request.namespace, iso(at), session.agent_id),
            )
            revision_id = self._insert_revision(
                conn,
                entry_id=entry_id,
                prev_revision_id=None,
                namespace=request.namespace,
                payload=payload,
                author_agent_id=session.agent_id,
                author_root_id=session.root_agent_id,
                lifecycle=lifecycle,
                evidence_class=evidence_class,
                last_verified_at=last_verified,
                digest=digest,
                at=at,
                applies_all=item.applies_all,
                importance=item.importance,
                scope_mode=item.scope_mode,
                review_after=item.review_after,
                readable_namespaces=allowed_namespaces,
            )
            conn.execute(
                "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
                (revision_id, entry_id),
            )
            if lifecycle == Lifecycle.CANDIDATE:
                self._enqueue_review(conn, entry_id, revision_id, at)
            if item.topics:
                link_revision_topics(
                    conn,
                    revision_id=revision_id,
                    namespace=request.namespace,
                    topics=item.topics,
                    at=at,
                )
            self._notify_write_hooks(
                conn,
                action=ChangeAction.CREATED,
                entry_id=entry_id,
                revision_id=revision_id,
            )
            created = CheckpointResultItem(
                action="created",
                entry_id=entry_id,
                revision_id=revision_id,
                lifecycle=lifecycle,
                evidence_class=evidence_class,
            )
            batch_seen[batch_key] = created
            return created
        assert current_revision_id is not None
        target_entry_id = item.entry_id
        assert target_entry_id is not None
        revision_id = self._insert_revision(
            conn,
            entry_id=target_entry_id,
            prev_revision_id=str(current_revision_id),
            namespace=request.namespace,
            payload=payload,
            author_agent_id=session.agent_id,
            author_root_id=session.root_agent_id,
            lifecycle=Lifecycle.CANDIDATE,
            evidence_class=EvidenceClass.UNVERIFIED,
            last_verified_at=None,
            digest=digest,
            at=at,
            applies_all=item.applies_all,
            importance=item.importance,
            scope_mode=item.scope_mode,
            review_after=item.review_after,
            readable_namespaces=allowed_namespaces,
        )
        already_derived = any(
            relation.to_revision_id == str(current_revision_id) and relation.relation == "derived_from"
            for relation in payload.provenance
        )
        if not already_derived:
            self._insert_provenance(conn, revision_id, str(current_revision_id), "derived_from", at)
        _invalidate_summaries_for_entry(conn, target_entry_id, at)
        self._enqueue_review(conn, target_entry_id, revision_id, at)
        if item.topics:
            link_revision_topics(
                conn,
                revision_id=revision_id,
                namespace=request.namespace,
                topics=item.topics,
                at=at,
            )
        self._notify_write_hooks(
            conn,
            action=ChangeAction.CREATED,
            entry_id=target_entry_id,
            revision_id=revision_id,
        )
        created = CheckpointResultItem(
            action="created",
            entry_id=target_entry_id,
            revision_id=revision_id,
            lifecycle=Lifecycle.CANDIDATE,
            evidence_class=EvidenceClass.UNVERIFIED,
        )
        batch_seen[batch_key] = created
        return created

    def _insert_cursor_row(
        self,
        conn: sqlite3.Connection,
        *,
        session: Any,
        namespaces: Iterable[str],
        filter_spec: Mapping[str, Any] | None,
        last_seq: int,
        at: datetime,
        epoch: str | None = None,
    ) -> str:
        token = "wm_" + secrets.token_urlsafe(24)
        cursor_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        filter_json = json.dumps(
            {
                "namespaces": sorted({str(namespace) for namespace in namespaces}),
                "filter": dict(filter_spec or {}),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        resolved_epoch = epoch if epoch is not None else database_epoch(conn)
        ttl_seconds = int(
            getattr(self.config.limits, "watermark_ttl_s", int(CHANGE_CURSOR_TTL.total_seconds()))
        )
        conn.execute("DELETE FROM change_cursors WHERE expires_at <= ?", (iso(at),))
        conn.execute(
            """
            INSERT INTO change_cursors
                (cursor_hash, agent_id, root_id, session_id, filter_json, grant_generation,
                 db_epoch, last_seq, created_at, expires_at, revoked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                cursor_hash,
                str(session.agent_id),
                str(session.root_agent_id),
                str(session.session_id),
                filter_json,
                _grant_generation(conn, str(session.agent_id), at),
                resolved_epoch,
                int(last_seq),
                iso(at),
                iso(at + timedelta(seconds=max(1, ttl_seconds))),
            ),
        )
        return token

    def issue_watermark(
        self,
        session: Any,
        *,
        last_seq: int | None = None,
        namespaces: Iterable[str] | None = None,
        filter_spec: Mapping[str, Any] | None = None,
    ) -> str:
        """Issue an opaque server-side cursor bound to the current grants and epoch.

        Callers that also return results pass ``last_seq`` captured from the
        same read transaction as those results.
        """
        at = self._now()
        with self.db.transaction() as conn:
            if namespaces is None:
                resolved = sorted(readable_namespaces(conn, str(session.agent_id), at))
            else:
                resolved = sorted({str(namespace) for namespace in namespaces})
                for namespace in resolved:
                    require_read(conn, str(session.agent_id), namespace, at)
            sequence = current_change_sequence(conn) if last_seq is None else int(last_seq)
            if sequence < 0:
                raise ServiceError(ErrorCode.INVALID_ARGUMENT, "watermark sequence must not be negative")
            purge_expired_change_events(conn, at, retention=self._change_event_retention())
            return self._insert_cursor_row(
                conn,
                session=session,
                namespaces=resolved,
                filter_spec=filter_spec,
                last_seq=sequence,
                at=at,
            )

    def changes_since(
        self,
        session: Any,
        watermark: str,
        *,
        max_bytes: int | None = None,
    ) -> ChangesSinceResponse:
        """Return one bounded page of durable change events after ``watermark``."""
        at = self._now()
        if not watermark.startswith("wm_") or len(watermark) > 512:
            raise ServiceError(
                ErrorCode.CURSOR_RESTART,
                "change cursor cannot be resumed; refresh context",
                details={"restart": True},
            )
        budget = self.config.limits.search_max_bytes if max_bytes is None else int(max_bytes)
        if budget < MIN_CHANGE_PAGE_BYTES:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                f"max_bytes must be at least {MIN_CHANGE_PAGE_BYTES} for a change page",
                details={"min_bytes": MIN_CHANGE_PAGE_BYTES},
            )
        cursor_hash = hashlib.sha256(watermark.encode("utf-8")).hexdigest()

        def restart_error() -> ServiceError:
            return ServiceError(
                ErrorCode.CURSOR_RESTART,
                "change cursor cannot be resumed; refresh context",
                details={"restart": True},
            )

        def compact_claim(value: str, limit: int = MAX_EVENT_CLAIM_BYTES) -> str:
            encoded = value.encode("utf-8")
            if len(encoded) <= limit:
                return value
            shortened = encoded[:limit].decode("utf-8", errors="ignore").rstrip()
            return shortened + "…"

        namespaces: list[str] = []
        filter_spec: dict[str, Any] = {}
        bound_mode: str | None = None
        bound_scope = Scope()
        last_processed = 0
        epoch = ""
        events: list[ChangeEvent] = []
        more = False
        with self.db.read_transaction() as conn:
            cursor = conn.execute(
                "SELECT * FROM change_cursors WHERE cursor_hash = ?", (cursor_hash,)
            ).fetchone()
            if cursor is None:
                raise restart_error()
            if cursor["revoked_at"] is not None:
                raise restart_error()
            if parse_iso(str(cursor["expires_at"])) <= at:
                raise restart_error()
            if str(cursor["agent_id"]) != str(session.agent_id) or str(cursor["session_id"]) != str(
                session.session_id
            ):
                raise restart_error()
            epoch = database_epoch(conn)
            if str(cursor["db_epoch"]) != epoch:
                raise restart_error()
            if str(cursor["grant_generation"]) != _grant_generation(conn, str(session.agent_id), at):
                raise restart_error()
            session_row = conn.execute(
                "SELECT revoked_at, absolute_expires_at FROM sessions WHERE session_id = ? AND agent_id = ?",
                (str(session.session_id), str(session.agent_id)),
            ).fetchone()
            if session_row is None or session_row["revoked_at"] is not None:
                raise restart_error()
            if parse_iso(str(session_row["absolute_expires_at"])) <= at:
                raise restart_error()
            purged_row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'change_events_purged_through'"
            ).fetchone()
            purged_through = 0 if purged_row is None else int(str(purged_row["value"] or "0"))
            last_processed = int(cursor["last_seq"])
            if last_processed < purged_through:
                raise restart_error()
            try:
                parsed_filter = json.loads(str(cursor["filter_json"]))
            except (TypeError, ValueError):
                raise restart_error() from None
            if not isinstance(parsed_filter, dict):
                raise restart_error()
            raw_namespaces = parsed_filter.get("namespaces", [])
            if not isinstance(raw_namespaces, list) or any(
                not isinstance(item, str) for item in raw_namespaces
            ):
                raise restart_error()
            namespaces = [str(item) for item in raw_namespaces]
            raw_filter = parsed_filter.get("filter", {})
            if not isinstance(raw_filter, dict):
                raise restart_error()
            filter_spec = raw_filter
            raw_mode = filter_spec.get("mode")
            if raw_mode is not None:
                mode_value = str(raw_mode)
                if mode_value not in {"immediate", "verified"}:
                    raise restart_error()
                bound_mode = mode_value
            raw_scope = filter_spec.get("scope")
            if raw_scope is not None:
                try:
                    bound_scope = Scope.model_validate(raw_scope)
                except (TypeError, ValueError):
                    raise restart_error() from None
            needs_scope = not bound_scope.is_empty()
            verified_only = bound_mode == "verified"

            def scope_allowed(scope_raw: Any, applicability_raw: Any) -> bool:
                if not needs_scope:
                    return True
                stored = applicability_from_stored(applicability_raw)
                if stored.constraints.is_empty() and not stored.applies_all:
                    stored = applicability_from_stored(build_applicability(_row_scope(scope_raw)))
                return match_applicability(stored, bound_scope, mode=ScopeMatch.APPLICABLE).included

            def verified_allowed(
                revision_row: sqlite3.Row,
                revision_id_value: str | None,
                sequence_value: int,
                *,
                removal: bool,
            ) -> bool:
                if not verified_only:
                    return True
                lifecycle = Lifecycle(str(revision_row["lifecycle"]))
                if not removal:
                    return lifecycle is Lifecycle.PUBLISHED
                if lifecycle is Lifecycle.PUBLISHED:
                    return True
                if revision_id_value is None:
                    return False
                prior = conn.execute(
                    "SELECT 1 FROM change_events "
                    "WHERE revision_id = ? AND action = 'published' AND seq <= ? LIMIT 1",
                    (revision_id_value, sequence_value),
                ).fetchone()
                if prior is not None:
                    return True
                return _revision_was_published(conn, revision_id_value)

            def bound_revision_row(revision_id_value: str | None) -> sqlite3.Row | None:
                if revision_id_value is None:
                    return None
                row: sqlite3.Row | None = conn.execute(
                    """
                    SELECT r.revision_id, r.lifecycle, r.evidence_class, r.scope,
                           e.namespace, COALESCE(rp.applicability, '{}') AS applicability
                    FROM entry_revisions r
                    JOIN entries e ON e.entry_id = r.entry_id
                    LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                    WHERE r.revision_id = ?
                    """,
                    (revision_id_value,),
                ).fetchone()
                return row

            readable = readable_namespaces(conn, str(session.agent_id), at)
            if any(namespace not in readable for namespace in namespaces):
                raise restart_error()
            placeholders = ",".join("?" for _ in namespaces)
            rows: list[sqlite3.Row] = []
            if namespaces:
                rows = conn.execute(
                    f"""
                    SELECT seq, namespace, entry_id, revision_id, action
                    FROM change_events
                    WHERE seq > ? AND namespace IN ({placeholders})
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (last_processed, *namespaces, MAX_CHANGE_EVENTS_EXAMINED),
                ).fetchall()
            used_bytes = 0
            byte_budget = max(0, budget - CHANGE_PAGE_METADATA_RESERVE_BYTES)
            stopped = False
            for row in rows:
                sequence = int(row["seq"])
                namespace = str(row["namespace"])
                try:
                    require_read(conn, str(session.agent_id), namespace, at)
                except ServiceError:
                    last_processed = sequence
                    continue
                action = str(row["action"])
                entry_id = None if row["entry_id"] is None else str(row["entry_id"])
                revision_id = None if row["revision_id"] is None else str(row["revision_id"])
                event: ChangeEvent
                if action == ChangeAction.REMOVED.value or entry_id is None:
                    filter_revision = bound_revision_row(revision_id)
                    if filter_revision is None:
                        if verified_only or needs_scope:
                            last_processed = sequence
                            continue
                    else:
                        if needs_scope and not scope_allowed(
                            filter_revision["scope"], filter_revision["applicability"]
                        ):
                            last_processed = sequence
                            continue
                        if not verified_allowed(
                            filter_revision,
                            revision_id,
                            sequence,
                            removal=True,
                        ):
                            last_processed = sequence
                            continue
                    event = ChangeEvent(
                        action=ChangeAction.REMOVED.value,
                        entry_id=entry_id,
                        revision_id=revision_id,
                    )
                else:
                    revision = conn.execute(
                        """
                        SELECT r.revision_id, r.entry_id, r.lifecycle, r.evidence_class,
                               r.claim, r.scope, r.conditions, r.valid_from, r.valid_until,
                               e.namespace, COALESCE(rp.applicability, '{}') AS applicability
                        FROM entry_revisions r
                        JOIN entries e ON e.entry_id = r.entry_id
                        LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                        WHERE r.revision_id = ? AND r.entry_id = ?
                        """,
                        (revision_id, entry_id),
                    ).fetchone()
                    if revision is None:
                        if verified_only or needs_scope:
                            last_processed = sequence
                            continue
                        event = ChangeEvent(
                            action=ChangeAction.REMOVED.value,
                            entry_id=entry_id,
                            revision_id=revision_id,
                        )
                    else:
                        actual_namespace = str(revision["namespace"])
                        try:
                            require_read(conn, str(session.agent_id), actual_namespace, at)
                        except ServiceError:
                            last_processed = sequence
                            continue
                        if needs_scope and not scope_allowed(revision["scope"], revision["applicability"]):
                            last_processed = sequence
                            continue
                        lifecycle = Lifecycle(str(revision["lifecycle"]))
                        valid_until = revision["valid_until"]
                        hard_expired = valid_until is not None and parse_iso(str(valid_until)) <= at
                        is_removal = lifecycle in (Lifecycle.ARCHIVED, Lifecycle.SUPERSEDED) or hard_expired
                        if not verified_allowed(
                            revision,
                            revision_id,
                            sequence,
                            removal=is_removal,
                        ):
                            last_processed = sequence
                            continue
                        if is_removal:
                            event = ChangeEvent(
                                action=ChangeAction.REMOVED.value,
                                entry_id=entry_id,
                                revision_id=revision_id,
                            )
                        else:
                            evidence_class = EvidenceClass(str(revision["evidence_class"]))
                            warnings: list[str] = []
                            if lifecycle == Lifecycle.CANDIDATE:
                                warnings.append("candidate: not yet reviewed")
                            if evidence_class == EvidenceClass.UNVERIFIED:
                                warnings.append("unverified")
                            if lifecycle == Lifecycle.DISPUTED:
                                warnings.append("disputed: conflicting evidence exists")
                            valid_from = revision["valid_from"]
                            if valid_from is not None and at < parse_iso(str(valid_from)):
                                event = ChangeEvent(
                                    action=action,
                                    entry_id=entry_id,
                                    revision_id=revision_id,
                                    lifecycle=lifecycle,
                                    evidence_class=evidence_class,
                                    warnings=(*warnings, "not yet valid"),
                                )
                            else:
                                event = ChangeEvent(
                                    action=action,
                                    entry_id=entry_id,
                                    revision_id=revision_id,
                                    lifecycle=lifecycle,
                                    evidence_class=evidence_class,
                                    claim=compact_claim(str(revision["claim"])),
                                    scope=_row_scope(revision["scope"]),
                                    conditions=revision["conditions"],
                                    warnings=tuple(warnings),
                                )
                encoded_size = len(
                    json.dumps(
                        event.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                )
                if encoded_size > byte_budget - used_bytes:
                    alternatives: list[ChangeEvent] = []
                    if event.claim is not None:
                        alternatives.append(
                            event.model_copy(
                                update={
                                    "claim": compact_claim(event.claim, 120),
                                    "warnings": (*event.warnings, "details truncated"),
                                }
                            )
                        )
                    alternatives.append(
                        ChangeEvent(
                            action=event.action,
                            entry_id=event.entry_id,
                            revision_id=event.revision_id,
                            lifecycle=event.lifecycle,
                            evidence_class=event.evidence_class,
                            warnings=(*event.warnings, "details deferred"),
                        )
                    )
                    chosen: ChangeEvent | None = None
                    for candidate in alternatives:
                        candidate_size = len(
                            json.dumps(
                                candidate.model_dump(mode="json"),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ).encode("utf-8")
                        )
                        if candidate_size <= byte_budget - used_bytes:
                            chosen = candidate
                            encoded_size = candidate_size
                            break
                    if chosen is None:
                        if not events:
                            raise ServiceError(
                                ErrorCode.INVALID_ARGUMENT,
                                "max_bytes is too small for one change event",
                                details={"min_bytes": MIN_CHANGE_PAGE_BYTES},
                            )
                        stopped = True
                        break
                    event = chosen
                events.append(event)
                used_bytes += encoded_size
                last_processed = sequence
            if stopped:
                more = True
            elif namespaces:
                remaining_row = conn.execute(
                    f"SELECT 1 FROM change_events WHERE seq > ? AND namespace IN ({placeholders}) LIMIT 1",
                    (last_processed, *namespaces),
                ).fetchone()
                more = remaining_row is not None
            else:
                more = False
        next_watermark = ""
        with self.db.transaction() as conn:
            if database_epoch(conn) != epoch:
                raise restart_error()
            next_watermark = self._insert_cursor_row(
                conn,
                session=session,
                namespaces=namespaces,
                filter_spec=filter_spec,
                last_seq=last_processed,
                at=at,
                epoch=epoch,
            )
            purge_expired_change_events(conn, at, retention=self._change_event_retention())
        return ChangesSinceResponse(events=tuple(events), watermark=next_watermark, more=more)

    def save_task_note(self, session: Any, request: SaveTaskNoteRequest) -> TaskNoteView:
        """Save a bounded private handoff note for the authenticated task family."""
        at = self._now()
        text = request.text
        if not text.strip():
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "task note text must not be blank")
        note_bytes = len(text.encode("utf-8"))
        max_note_bytes = int(getattr(self.config.limits, "task_note_max_bytes", MAX_TASK_NOTE_BYTES))
        if note_bytes > max_note_bytes:
            raise ServiceError(
                ErrorCode.BUDGET_EXCEEDED,
                f"task note exceeds the {max_note_bytes} byte limit",
                details={"note_bytes": note_bytes},
            )
        if _CONTROL_CHARS.search(text) or _HOSTILE_FORMATTING.search(text):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "control characters are not allowed")
        labels = scan_for_credentials(text)
        if labels:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "credential material is not allowed in task notes",
                details={"labels": labels},
            )
        ttl_seconds = int(
            getattr(self.config.limits, "task_note_ttl_s", int(TASK_NOTE_MAX_AGE.total_seconds()))
        )
        max_lifetime = timedelta(seconds=max(1, ttl_seconds))
        lifetime = (
            timedelta(seconds=request.expires_in_seconds)
            if request.expires_in_seconds is not None
            else max_lifetime
        )
        if lifetime <= timedelta(0) or lifetime > max_lifetime:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "task note expiry exceeds the configured limit",
            )
        with self.db.transaction() as conn:
            require_namespace(conn, request.namespace)
            require_write(conn, str(session.agent_id), request.namespace, at)
            root_id, task_binding = _task_binding(conn, session)
            conn.execute("DELETE FROM task_notes WHERE expires_at <= ?", (iso(at),))
            note_id = stable_id(
                "note", root_id, task_binding, request.namespace, iso(at), secrets.token_hex(8)
            )
            expires_at = at + lifetime
            conn.execute(
                """
                INSERT INTO task_notes
                    (note_id, root_id, task_binding, namespace, text, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    note_id,
                    root_id,
                    task_binding,
                    request.namespace,
                    text,
                    iso(at),
                    iso(expires_at),
                ),
            )
            self._audit(
                conn,
                actor=str(session.agent_id),
                action="task_note.save",
                object_type="task_note",
                object_id=note_id,
                details={"namespace": request.namespace, "expires_at": iso(expires_at)},
                at=at,
            )
            return TaskNoteView(
                note_id=note_id,
                namespace=request.namespace,
                text=text,
                created_at=at,
                expires_at=expires_at,
            )

    def get_task_notes(self, session: Any, *, namespace: str | None = None) -> TaskNotesResponse:
        """Return only active notes owned by the caller's task family."""
        at = self._now()
        with self.db.read_transaction() as conn:
            root_id, task_binding = _task_binding(conn, session)
            if namespace is not None:
                require_namespace(conn, namespace)
                require_read(conn, str(session.agent_id), namespace, at)
                namespaces = [namespace]
            else:
                namespaces = sorted(readable_namespaces(conn, str(session.agent_id), at))
            if not namespaces:
                return TaskNotesResponse()
            placeholders = ",".join("?" for _ in namespaces)
            rows = conn.execute(
                f"""
                SELECT note_id, namespace, text, created_at, expires_at
                FROM task_notes
                WHERE root_id = ? AND task_binding = ? AND expires_at > ?
                  AND namespace IN ({placeholders})
                ORDER BY created_at ASC, note_id ASC
                """,
                (root_id, task_binding, iso(at), *namespaces),
            ).fetchall()
            return TaskNotesResponse(
                notes=tuple(
                    TaskNoteView(
                        note_id=str(row["note_id"]),
                        namespace=str(row["namespace"]),
                        text=str(row["text"]),
                        created_at=parse_iso(str(row["created_at"])),
                        expires_at=parse_iso(str(row["expires_at"])),
                    )
                    for row in rows
                )
            )

    def record_feedback(self, session: Any, request: RecordFeedbackRequest) -> FeedbackView:
        """Record one effective vote per root/task/revision; replays dedupe."""
        at = self._now()
        material = json.dumps(
            {
                "revision_id": request.revision_id,
                "feedback": request.feedback.value,
                "reason": request.reason,
                "estimated_time_saved_minutes": request.estimated_time_saved_minutes,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        request_hash = hashlib.sha256(material.encode("utf-8")).hexdigest()
        scope_key = f"record_feedback:{session.agent_id}:{session.root_agent_id}"
        with self.db.transaction() as conn:
            revision = conn.execute(
                "SELECT r.lifecycle, r.valid_until, e.namespace FROM entry_revisions r "
                "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
                (request.revision_id,),
            ).fetchone()
            if revision is None:
                raise ServiceError(
                    ErrorCode.NOT_FOUND,
                    "revision not found",
                    details={"revision_id": request.revision_id},
                )
            namespace = str(revision["namespace"])
            require_read(conn, str(session.agent_id), namespace, at)
            lifecycle = Lifecycle(str(revision["lifecycle"]))
            if lifecycle == Lifecycle.ARCHIVED:
                raise ServiceError(
                    ErrorCode.NOT_FOUND,
                    "revision is not visible",
                    details={"revision_id": request.revision_id},
                )
            valid_until = revision["valid_until"]
            if valid_until is not None and parse_iso(str(valid_until)) <= at:
                raise ServiceError(
                    ErrorCode.NOT_FOUND,
                    "revision is no longer valid",
                    details={"revision_id": request.revision_id},
                )
            if request.idempotency_key:
                cached_data = self._idempotent_get_strict(
                    conn,
                    key=request.idempotency_key,
                    scope=scope_key,
                    request_hash=request_hash,
                )
                if cached_data is not None:
                    return FeedbackView.model_validate(cached_data).model_copy(update={"idempotent": True})
            root_id, task_binding = _task_binding(conn, session)
            existing = conn.execute(
                "SELECT * FROM feedback WHERE root_id = ? AND task_binding = ? AND revision_id = ?",
                (root_id, task_binding, request.revision_id),
            ).fetchone()
            if existing is None:
                feedback_id = stable_id("fbk", request.revision_id, root_id, task_binding, length=32)
                conn.execute(
                    """
                    INSERT INTO feedback
                        (feedback_id, revision_id, namespace, task_binding, root_id, category,
                         reason, estimated_time_saved_minutes, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        feedback_id,
                        request.revision_id,
                        namespace,
                        task_binding,
                        root_id,
                        request.feedback.value,
                        request.reason,
                        request.estimated_time_saved_minutes,
                        iso(at),
                        iso(at),
                    ),
                )
                created_at = at
            else:
                feedback_id = str(existing["feedback_id"])
                created_at = parse_iso(str(existing["created_at"]))
                conn.execute(
                    "UPDATE feedback SET category = ?, reason = ?, "
                    "estimated_time_saved_minutes = ?, updated_at = ? WHERE feedback_id = ?",
                    (
                        request.feedback.value,
                        request.reason,
                        request.estimated_time_saved_minutes,
                        iso(at),
                        feedback_id,
                    ),
                )
            view = FeedbackView(
                feedback_id=feedback_id,
                revision_id=request.revision_id,
                feedback=request.feedback,
                reason=request.reason,
                estimated_time_saved_minutes=request.estimated_time_saved_minutes,
                created_at=created_at,
                updated_at=at,
            )
            if request.idempotency_key:
                payload = json.dumps(view.model_dump(mode="json"), sort_keys=True)
                conn.execute(
                    "INSERT INTO idempotency_records "
                    "(key, scope, response, created_at, request_hash, operation, namespace, principal) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        request.idempotency_key,
                        scope_key,
                        payload,
                        iso(at),
                        request_hash,
                        "record_feedback",
                        namespace,
                        f"{session.agent_id}:{session.root_agent_id}",
                    ),
                )
            self._audit(
                conn,
                actor=str(session.agent_id),
                action="feedback.record",
                object_type="revision",
                object_id=request.revision_id,
                details={
                    "namespace": namespace,
                    "category": request.feedback.value,
                    "reason": request.reason,
                },
                at=at,
            )
            return view

    def record_outcome(self, session: Any, request: RecordOutcomeRequest) -> TaskOutcome:
        outcome = request.outcome.strip().lower()
        if outcome not in _OUTCOMES:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "outcome must be one of success, failure, unknown")
        at = self._now()
        revision_ids = tuple(dict.fromkeys(request.revision_ids))
        request_hash = self._canonical_request_hash(request)
        scope_key = f"outcome:{session.agent_id}"
        principal = f"{session.agent_id}:{session.root_agent_id}"
        with self.db.transaction() as conn:
            if request.idempotency_key:
                cached_data = self._idempotent_get_strict(
                    conn,
                    key=request.idempotency_key,
                    scope=scope_key,
                    request_hash=request_hash,
                )
                if cached_data is not None:
                    stored = TaskOutcome.model_validate(cached_data)
                    for revision_id in stored.revision_ids:
                        visible = conn.execute(
                            "SELECT r.lifecycle, e.namespace FROM entry_revisions r "
                            "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
                            (revision_id,),
                        ).fetchone()
                        if visible is None or str(visible["lifecycle"]) == Lifecycle.ARCHIVED.value:
                            raise ServiceError(
                                ErrorCode.NOT_FOUND,
                                "revision is not visible",
                                details={"revision_id": revision_id},
                            )
                        require_read(conn, session.agent_id, str(visible["namespace"]), at)
                    return stored
            for revision_id in revision_ids:
                row = conn.execute(
                    "SELECT r.lifecycle, e.namespace FROM entry_revisions r "
                    "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
                    (revision_id,),
                ).fetchone()
                if row is None:
                    raise ServiceError(
                        ErrorCode.NOT_FOUND,
                        "revision not found",
                        details={"revision_id": revision_id},
                    )
                if str(row["lifecycle"]) == Lifecycle.ARCHIVED.value:
                    raise ServiceError(
                        ErrorCode.NOT_FOUND,
                        "revision is not visible",
                        details={"revision_id": revision_id},
                    )
                require_read(conn, session.agent_id, str(row["namespace"]), at)
            outcome_id = stable_id("out", session.agent_id, session.session_id, iso(at), outcome)
            conn.execute(
                """
                INSERT INTO task_outcomes
                    (outcome_id, agent_id, session_id, task_label, outcome, revision_ids, notes,
                     created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    outcome_id,
                    session.agent_id,
                    session.session_id,
                    request.task_label,
                    outcome,
                    json.dumps(list(revision_ids)),
                    request.notes,
                    iso(at),
                ),
            )
            result = TaskOutcome(
                outcome_id=outcome_id,
                agent_id=session.agent_id,
                session_id=session.session_id,
                task_label=request.task_label,
                outcome=outcome,
                revision_ids=revision_ids,
                notes=request.notes,
                created_at=at,
            )
            if request.idempotency_key:
                self._idempotent_put_strict(
                    conn,
                    key=request.idempotency_key,
                    scope=scope_key,
                    request_hash=request_hash,
                    operation="record_outcome",
                    namespace=None,
                    principal=principal,
                    result=result,
                    at=at,
                )
            self._audit(
                conn,
                actor=session.agent_id,
                action="outcome.record",
                object_type="task_outcome",
                object_id=outcome_id,
                details={"outcome": outcome, "revision_ids": list(revision_ids)},
                at=at,
            )
            return result

    # -- operator memory path -------------------------------------------
    def memory_add(
        self,
        *,
        kind: str,
        namespace: str,
        text: str,
        title: str | None = None,
        source_role: str = "operator",
    ) -> WriteResult:
        at = self._now()
        try:
            parsed_kind = Kind(kind)
        except ValueError as exc:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"unknown kind: {kind!r}") from exc
        derived_title = title or " ".join(text.split())[:120] or "operator note"
        payload = EntryPayload(
            kind=parsed_kind,
            title=derived_title,
            claim=text,
            source_role=(source_role if source_role in _TRUSTED_SOURCE_ROLES else "operator"),
            evidence_class=EvidenceClass.OPERATOR_CONFIRMED,
            lifecycle=Lifecycle.PUBLISHED,
        )
        self._validate_payload(payload)
        digest = content_hash(namespace, parsed_kind, payload.title, payload.claim, payload.scope)
        with self.db.transaction() as conn:
            require_namespace(conn, namespace)
            entry_id = stable_id("ent", namespace, digest, iso(at))
            conn.execute(
                "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, "
                "current_revision_id) VALUES (?, ?, ?, 'operator', NULL)",
                (entry_id, namespace, iso(at)),
            )
            revision_id = self._insert_revision(
                conn,
                entry_id=entry_id,
                prev_revision_id=None,
                namespace=namespace,
                payload=payload,
                author_agent_id="operator",
                author_root_id="operator",
                lifecycle=Lifecycle.PUBLISHED,
                evidence_class=EvidenceClass.OPERATOR_CONFIRMED,
                last_verified_at=at,
                digest=digest,
                at=at,
            )
            conn.execute(
                "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
                (revision_id, entry_id),
            )
            self._audit(
                conn,
                actor=None,
                action="memory.add",
                object_type="entry",
                object_id=entry_id,
                details={"namespace": namespace, "revision_id": revision_id},
                at=at,
            )
            return WriteResult(entry=build_entry_detail(conn, entry_id, revision_id), created=True)

    def memory_correct(self, entry_id: str, expected_revision: str, text: str) -> WriteResult:
        at = self._now()
        with self.db.transaction() as conn:
            entry = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
            if entry is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
            current_id = entry["current_revision_id"]
            if current_id is None:
                raise ServiceError(ErrorCode.CONFLICT, "entry has no current revision")
            if str(current_id) != expected_revision:
                raise ServiceError(
                    ErrorCode.REVISION_CONFLICT,
                    "expected_revision does not match the current revision",
                    details={"current_revision_id": str(current_id)},
                )
            current = conn.execute(
                "SELECT * FROM entry_revisions WHERE revision_id = ?", (current_id,)
            ).fetchone()
            assert current is not None
            payload = EntryPayload(
                kind=Kind(str(current["kind"])),
                title=str(current["title"]),
                claim=text,
                conditions=current["conditions"],
                expected_result=current["expected_result"],
                limitations=current["limitations"],
                tags=_row_tags(current["tags"]),
                scope=_row_scope(current["scope"]),
                source_role="operator",
                evidence_class=EvidenceClass.OPERATOR_CONFIRMED,
                lifecycle=Lifecycle.PUBLISHED,
            )
            self._validate_payload(payload)
            namespace = str(entry["namespace"])
            digest = content_hash(namespace, payload.kind, payload.title, payload.claim, payload.scope)
            revision_id = self._insert_revision(
                conn,
                entry_id=entry_id,
                prev_revision_id=str(current_id),
                namespace=namespace,
                payload=payload,
                author_agent_id="operator",
                author_root_id="operator",
                lifecycle=Lifecycle.PUBLISHED,
                evidence_class=EvidenceClass.OPERATOR_CONFIRMED,
                last_verified_at=at,
                digest=digest,
                at=at,
            )
            if str(current["lifecycle"]) == Lifecycle.PUBLISHED.value:
                mark_revision_published(conn, str(current_id), at)
            conn.execute(
                "UPDATE entry_revisions SET lifecycle = 'superseded' WHERE revision_id = ?",
                (current_id,),
            )
            _invalidate_summaries_for_entry(conn, entry_id, at)
            self._insert_provenance(conn, revision_id, str(current_id), "supersedes", at)
            conn.execute(
                "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
                (revision_id, entry_id),
            )
            self._notify_write_hooks(
                conn,
                action=ChangeAction.SUPERSEDED,
                entry_id=entry_id,
                revision_id=str(current_id),
            )
            self._audit(
                conn,
                actor=None,
                action="memory.correct",
                object_type="entry",
                object_id=entry_id,
                details={"revision_id": revision_id, "previous_revision_id": str(current_id)},
                at=at,
            )
            return WriteResult(entry=build_entry_detail(conn, entry_id, revision_id), created=True)

    def memory_retract(self, entry_id: str, reason: str) -> dict[str, Any]:
        at = self._now()
        if not reason.strip():
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "a retraction reason is required")
        with self.db.transaction() as conn:
            entry = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
            if entry is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
            revisions = conn.execute(
                "SELECT revision_id, lifecycle FROM entry_revisions WHERE entry_id = ?", (entry_id,)
            ).fetchall()
            for revision_row in revisions:
                if str(revision_row["lifecycle"]) == Lifecycle.PUBLISHED.value:
                    mark_revision_published(conn, str(revision_row["revision_id"]), at)
            conn.execute("UPDATE entry_revisions SET lifecycle = 'archived' WHERE entry_id = ?", (entry_id,))
            conn.execute("DELETE FROM entry_fts WHERE entry_id = ?", (entry_id,))
            _invalidate_summaries_for_entry(conn, entry_id, at)
            for revision_row in revisions:
                self._notify_write_hooks(
                    conn,
                    action=ChangeAction.ARCHIVED,
                    entry_id=entry_id,
                    revision_id=str(revision_row["revision_id"]),
                )
            self._audit(
                conn,
                actor=None,
                action="memory.retract",
                object_type="entry",
                object_id=entry_id,
                details={"reason": reason, "revisions": [str(r["revision_id"]) for r in revisions]},
                at=at,
            )
            return {
                "entry_id": entry_id,
                "retracted": True,
                "reason": reason,
                "revisions": len(revisions),
            }

    def memory_forget(self, entry_id: str, dry_run: bool = False) -> dict[str, Any]:
        at = self._now()
        staged_evidence_paths: list[str] = []
        with self.db.transaction() as conn:
            entry = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
            if entry is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
            namespace = str(entry["namespace"])
            revisions = [
                str(row["revision_id"])
                for row in conn.execute(
                    "SELECT revision_id FROM entry_revisions WHERE entry_id = ?", (entry_id,)
                ).fetchall()
            ]
            evidence_rows = []
            source_count = 0
            review_count = 0
            feedback_count = 0
            summary_line_ids: list[str] = []
            outbox_count = 0
            corroboration_count = 0
            change_event_count = 0
            pending_count = 0
            if revisions:
                placeholders = ",".join("?" for _ in revisions)
                evidence_rows = conn.execute(
                    f"SELECT evidence_id, storage_path FROM evidence_objects "
                    f"WHERE revision_id IN ({placeholders})",
                    tuple(revisions),
                ).fetchall()
                source_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM sources WHERE revision_id IN ({placeholders})",
                        tuple(revisions),
                    ).fetchone()["n"]
                )
                review_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM reviews WHERE revision_id IN ({placeholders})",
                        tuple(revisions),
                    ).fetchone()["n"]
                )
                feedback_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM feedback WHERE revision_id IN ({placeholders})",
                        tuple(revisions),
                    ).fetchone()["n"]
                )
                summary_line_ids = [
                    str(row["line_id"])
                    for row in conn.execute(
                        f"SELECT DISTINCT line_id FROM summary_sources WHERE revision_id IN ({placeholders})",
                        tuple(revisions),
                    ).fetchall()
                ]
                outbox_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM outbox WHERE revision_id IN ({placeholders})",
                        tuple(revisions),
                    ).fetchone()["n"]
                )
                corroboration_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM revision_corroborations "
                        f"WHERE revision_id IN ({placeholders})",
                        tuple(revisions),
                    ).fetchone()["n"]
                )
                change_event_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM change_events "
                        f"WHERE entry_id = ? OR revision_id IN ({placeholders})",
                        (entry_id, *revisions),
                    ).fetchone()["n"]
                )
            pending_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM discovery WHERE entry_id = ? AND slot = 'pending'",
                    (entry_id,),
                ).fetchone()["n"]
            )
            counts = {
                "entry_id": entry_id,
                "revisions": len(revisions),
                "sources": source_count,
                "reviews": review_count,
                "evidence": len(evidence_rows),
                "feedback": feedback_count,
                "summaries": len(summary_line_ids),
                "outbox": outbox_count,
                "corroborations": corroboration_count,
                "change_events": change_event_count,
                "pending": pending_count,
            }
            if dry_run:
                return {**counts, "dry_run": True, "forgotten": False}
            # Idempotency responses are a cache of the purged content. Legacy
            # rows are removed; strict Phase B rows keep a content-free
            # invalidation tombstone so a retry cannot revive forgotten data.
            patterns = [f"%{entry_id}%", *(f"%{revision_id}%" for revision_id in revisions)]
            for pattern in patterns:
                conn.execute(
                    "UPDATE idempotency_records SET response = '{}', invalidated_at = ? "
                    "WHERE response LIKE ? AND request_hash IS NOT NULL AND invalidated_at IS NULL",
                    (iso(at), pattern),
                )
                conn.execute(
                    "DELETE FROM idempotency_records WHERE response LIKE ? AND request_hash IS NULL",
                    (pattern,),
                )
            # Purge summary lines that were derived from forgotten sources.
            if summary_line_ids:
                placeholders = ",".join("?" for _ in summary_line_ids)
                conn.execute(
                    f"DELETE FROM summary_lines WHERE line_id IN ({placeholders})",
                    tuple(summary_line_ids),
                )
            if revisions:
                placeholders = ",".join("?" for _ in revisions)
                conn.execute(
                    f"DELETE FROM feedback WHERE revision_id IN ({placeholders})",
                    tuple(revisions),
                )
                conn.execute(
                    f"DELETE FROM outbox WHERE revision_id IN ({placeholders})",
                    tuple(revisions),
                )
            # Change events are content-free, but forgotten references are
            # purged and replaced with IDs-only removal events. Rotating the
            # database epoch invalidates every stale cursor.
            conn.execute("DELETE FROM change_events WHERE entry_id = ?", (entry_id,))
            if revisions:
                placeholders = ",".join("?" for _ in revisions)
                conn.execute(
                    f"DELETE FROM change_events WHERE revision_id IN ({placeholders})",
                    tuple(revisions),
                )
            for revision_id in revisions:
                append_change_event(
                    conn,
                    namespace=namespace,
                    entry_id=entry_id,
                    revision_id=revision_id,
                    action=ChangeAction.REMOVED,
                    at=at,
                )
                self._notify_write_hooks(
                    conn,
                    action=ChangeAction.REMOVED,
                    entry_id=entry_id,
                    revision_id=revision_id,
                )
            if not revisions:
                append_change_event(
                    conn,
                    namespace=namespace,
                    entry_id=entry_id,
                    revision_id=None,
                    action=ChangeAction.REMOVED,
                    at=at,
                )
                self._notify_write_hooks(
                    conn,
                    action=ChangeAction.REMOVED,
                    entry_id=entry_id,
                    revision_id=None,
                )
            rotate_database_epoch(conn)
            # FTS and derived identifiers have no foreign key; remove rows explicitly.
            conn.execute("DELETE FROM entry_fts WHERE entry_id = ?", (entry_id,))
            for revision_id in revisions:
                conn.execute("DELETE FROM entry_fts WHERE revision_id = ?", (revision_id,))
            conn.execute("DELETE FROM entry_identifiers WHERE entry_id = ?", (entry_id,))
            for revision_id in revisions:
                conn.execute("DELETE FROM entry_identifiers WHERE revision_id = ?", (revision_id,))
                conn.execute(
                    "DELETE FROM metadata WHERE key = ?",
                    (f"{_PUBLISHED_STATE_PREFIX}{revision_id}",),
                )
            # Outcomes are free-form history; drop references to purged revisions.
            if revisions:
                placeholders = ",".join("?" for _ in revisions)
                conn.execute(
                    f"DELETE FROM task_outcomes WHERE EXISTS "
                    f"(SELECT 1 FROM json_each(task_outcomes.revision_ids) WHERE value IN ({placeholders}))",
                    tuple(revisions),
                )
            conn.execute("UPDATE entry_revisions SET prev_revision_id = NULL WHERE entry_id = ?", (entry_id,))
            conn.execute("DELETE FROM entry_revisions WHERE entry_id = ?", (entry_id,))
            conn.execute("DELETE FROM entries WHERE entry_id = ?", (entry_id,))
            deleted_evidence = 0
            for row in evidence_rows:
                evidence_id = str(row["evidence_id"])
                storage_path = str(row["storage_path"])
                conn.execute("DELETE FROM evidence_objects WHERE evidence_id = ?", (evidence_id,))
                conn.execute(
                    "INSERT OR IGNORE INTO deletion_ledger "
                    "(object_type, object_id, deleted_at, reason) VALUES ('evidence', ?, ?, ?)",
                    (evidence_id, iso(at), "forget"),
                )
                staged_evidence_paths.append(storage_path)
                deleted_evidence += 1
            if staged_evidence_paths:
                pending_paths = set(_pending_evidence_paths(conn))
                pending_paths.update(staged_evidence_paths)
                set_metadata(
                    conn,
                    _PENDING_EVIDENCE_UNLINKS_KEY,
                    json.dumps(sorted(pending_paths), separators=(",", ":")),
                )
            conn.execute(
                "INSERT OR REPLACE INTO deletion_ledger "
                "(object_type, object_id, deleted_at, reason) VALUES ('entry', ?, ?, ?)",
                (entry_id, iso(at), "forget"),
            )
            for revision_id in revisions:
                conn.execute(
                    "INSERT OR IGNORE INTO deletion_ledger "
                    "(object_type, object_id, deleted_at, reason) VALUES ('revision', ?, ?, ?)",
                    (revision_id, iso(at), "forget"),
                )
            self._audit(
                conn,
                actor=None,
                action="memory.forget",
                object_type="entry",
                object_id=entry_id,
                details={**counts, "evidence_deleted": deleted_evidence},
                at=at,
            )
            outcome = {
                **counts,
                "dry_run": False,
                "forgotten": True,
                "evidence_deleted": deleted_evidence,
            }
        # Files are unlinked only after the canonical transaction commits so a
        # rollback never loses bytes still referenced by restored rows. Nested
        # transactions leave the content-free path ledger for post-commit
        # cleanup once the outermost transaction commits.
        if not conn.in_transaction:
            self.flush_pending_evidence_unlinks()
        return outcome

    def flush_pending_evidence_unlinks(self) -> int:
        """Process the committed post-commit unlink ledger idempotently.

        The ledger is examined inside a serialized writer transaction and each
        path is re-checked against live ``evidence_objects.storage_path`` rows
        immediately before unlink. Paths still referenced (or whose unlink
        raised ``OSError``) stay queued for a later pass; a missing file or a
        successful unlink removes the ledger entry. Per-path failures never
        abort cleanup of the remaining paths.
        """
        conn = self.db.connect()
        if conn.in_transaction:
            return 0
        with self.db.transaction() as tx:
            pending = _pending_evidence_paths(tx)
            if not pending:
                return 0
            removed, retained = self.evidence.unlink_if_unreferenced(tx, pending)
            remaining = set(pending) & retained
            if remaining:
                set_metadata(
                    tx,
                    _PENDING_EVIDENCE_UNLINKS_KEY,
                    json.dumps(sorted(remaining), separators=(",", ":")),
                )
            else:
                tx.execute("DELETE FROM metadata WHERE key = ?", (_PENDING_EVIDENCE_UNLINKS_KEY,))
        return removed


def _group_counts(conn: sqlite3.Connection) -> list[tuple[str, str, str, int]]:
    rows = conn.execute(
        "SELECT e.namespace AS namespace, r.lifecycle AS lifecycle, "
        "r.evidence_class AS evidence_class, COUNT(*) AS n "
        "FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id "
        "GROUP BY e.namespace, r.lifecycle, r.evidence_class "
        "ORDER BY e.namespace, r.lifecycle, r.evidence_class"
    ).fetchall()
    return [
        (str(row["namespace"]), str(row["lifecycle"]), str(row["evidence_class"]), int(row["n"]))
        for row in rows
    ]


def _ancestry_reaches(
    revision_id: str,
    current_revision_id: str | None,
    revisions_by_id: Mapping[str, sqlite3.Row],
) -> bool:
    if current_revision_id is None:
        return False
    target = str(current_revision_id)
    visited: set[str] = {revision_id}
    row = revisions_by_id.get(revision_id)
    current = row["prev_revision_id"] if row is not None else None
    while current is not None:
        parent = str(current)
        if parent == target:
            return True
        if parent in visited:
            return False
        visited.add(parent)
        parent_row = revisions_by_id.get(parent)
        if parent_row is None:
            return False
        current = parent_row["prev_revision_id"]
    return False


def _write_backfilled_discovery(
    conn: sqlite3.Connection,
    *,
    revision_id: str,
    entry_id: str,
    namespace: str,
    slot: str,
    scope: Scope,
    claim: str,
    valid_from: str | None,
    valid_until: str | None,
) -> None:
    dims = normalized_scope_dimensions(scope)
    if slot == "base":
        conn.execute(
            "UPDATE discovery SET slot = 'pending' WHERE entry_id = ? AND slot = 'base' AND revision_id != ?",
            (entry_id, revision_id),
        )
    conn.execute(
        """
        INSERT INTO discovery
            (revision_id, entry_id, namespace, slot, repository, project, version,
             commit_ref, compiler, backend, host, claim_norm, valid_from, valid_until)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(revision_id) DO UPDATE SET
            entry_id = excluded.entry_id,
            namespace = excluded.namespace,
            slot = excluded.slot,
            repository = excluded.repository,
            project = excluded.project,
            version = excluded.version,
            commit_ref = excluded.commit_ref,
            compiler = excluded.compiler,
            backend = excluded.backend,
            host = excluded.host,
            claim_norm = excluded.claim_norm,
            valid_from = excluded.valid_from,
            valid_until = excluded.valid_until
        """,
        (
            revision_id,
            entry_id,
            namespace,
            slot,
            dims.get("repository"),
            dims.get("project"),
            dims.get("version"),
            dims.get("commit"),
            dims.get("compiler"),
            dims.get("backend"),
            dims.get("host"),
            _normalized_claim_text(claim),
            _canonical_instant(valid_from),
            _canonical_instant(valid_until),
        ),
    )


def _ensure_backfilled_fts(conn: sqlite3.Connection, revision: sqlite3.Row) -> None:
    revision_id = str(revision["revision_id"])
    existing = conn.execute(
        "SELECT 1 FROM entry_fts WHERE revision_id = ? LIMIT 1", (revision_id,)
    ).fetchone()
    if existing is not None:
        return
    conn.execute(
        "INSERT INTO entry_fts (entry_id, revision_id, title, claim, conditions, tags) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            str(revision["entry_id"]),
            revision_id,
            str(revision["title"]),
            str(revision["claim"]),
            revision["conditions"],
            str(revision["tags"] or "[]"),
        ),
    )


def _validate_persistence_v2(
    conn: sqlite3.Connection,
    before_counts: list[tuple[str, str, str, int]],
) -> None:
    after_counts = _group_counts(conn)
    if after_counts != before_counts:
        raise RuntimeError("backfill changed canonical entry/revision counts")
    foreign_key_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    if foreign_key_rows:
        raise RuntimeError(f"backfill left {len(foreign_key_rows)} foreign key violations")
    integrity_rows = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    if integrity_rows != ["ok"]:
        raise RuntimeError("integrity check failed after backfill")
    orphan_queries = (
        (
            "discovery_entry_missing",
            "SELECT COUNT(*) AS n FROM discovery d LEFT JOIN entries e "
            "ON e.entry_id = d.entry_id WHERE e.entry_id IS NULL",
        ),
        (
            "discovery_revision_missing",
            "SELECT COUNT(*) AS n FROM discovery d LEFT JOIN entry_revisions r "
            "ON r.revision_id = d.revision_id WHERE r.revision_id IS NULL",
        ),
        (
            "discovery_namespace_mismatch",
            "SELECT COUNT(*) AS n FROM discovery d JOIN entries e ON e.entry_id = d.entry_id "
            "WHERE e.namespace != d.namespace",
        ),
        (
            "discovery_entry_mismatch",
            "SELECT COUNT(*) AS n FROM discovery d JOIN entry_revisions r "
            "ON r.revision_id = d.revision_id WHERE r.entry_id != d.entry_id",
        ),
        (
            "discovery_inactive_revision",
            "SELECT COUNT(*) AS n FROM discovery d JOIN entry_revisions r "
            "ON r.revision_id = d.revision_id "
            "WHERE r.lifecycle IN ('archived', 'superseded')",
        ),
        (
            "policy_revision_missing",
            "SELECT COUNT(*) AS n FROM revision_policy p LEFT JOIN entry_revisions r "
            "ON r.revision_id = p.revision_id WHERE r.revision_id IS NULL",
        ),
        (
            "summary_source_line_missing",
            "SELECT COUNT(*) AS n FROM summary_sources s LEFT JOIN summary_lines l "
            "ON l.line_id = s.line_id WHERE l.line_id IS NULL",
        ),
        (
            "summary_source_revision_missing",
            "SELECT COUNT(*) AS n FROM summary_sources s LEFT JOIN entry_revisions r "
            "ON r.revision_id = s.revision_id WHERE r.revision_id IS NULL",
        ),
        (
            "revision_topic_revision_missing",
            "SELECT COUNT(*) AS n FROM revision_topics t LEFT JOIN entry_revisions r "
            "ON r.revision_id = t.revision_id WHERE r.revision_id IS NULL",
        ),
        (
            "feedback_revision_missing",
            "SELECT COUNT(*) AS n FROM feedback f LEFT JOIN entry_revisions r "
            "ON r.revision_id = f.revision_id WHERE r.revision_id IS NULL",
        ),
        (
            "outbox_revision_missing",
            "SELECT COUNT(*) AS n FROM outbox o LEFT JOIN entry_revisions r "
            "ON r.revision_id = o.revision_id "
            "WHERE o.revision_id IS NOT NULL AND r.revision_id IS NULL",
        ),
        (
            "corroboration_revision_missing",
            "SELECT COUNT(*) AS n FROM revision_corroborations c LEFT JOIN entry_revisions r "
            "ON r.revision_id = c.revision_id WHERE r.revision_id IS NULL",
        ),
        (
            "task_note_namespace_missing",
            "SELECT COUNT(*) AS n FROM task_notes n LEFT JOIN namespaces s "
            "ON s.name = n.namespace WHERE s.name IS NULL",
        ),
        (
            "topic_parent_missing",
            "SELECT COUNT(*) AS n FROM topics t LEFT JOIN topics p "
            "ON p.topic_id = t.parent_id "
            "WHERE t.parent_id IS NOT NULL AND p.topic_id IS NULL",
        ),
    )
    issues: dict[str, int] = {}
    for name, query in orphan_queries:
        row = conn.execute(query).fetchone()
        count = 0 if row is None else int(row["n"])
        if count:
            issues[name] = count
    if issues:
        raise RuntimeError(f"backfill orphan checks failed: {issues}")
    duplicate_bases = conn.execute(
        "SELECT COUNT(*) AS n FROM (SELECT entry_id FROM discovery WHERE slot = 'base' "
        "GROUP BY entry_id HAVING COUNT(*) > 1)"
    ).fetchone()
    if duplicate_bases is not None and int(duplicate_bases["n"]) > 0:
        raise RuntimeError("discovery has more than one base row for an entry")
    namespaces = [
        str(row["namespace"]) for row in conn.execute("SELECT DISTINCT namespace FROM discovery").fetchall()
    ]
    for namespace in namespaces:
        discovered = conn.execute(
            "SELECT COUNT(*) AS n FROM discovery WHERE namespace = ?", (namespace,)
        ).fetchone()
        joined = conn.execute(
            "SELECT COUNT(*) AS n FROM discovery d "
            "JOIN entry_revisions r ON r.revision_id = d.revision_id "
            "JOIN entries e ON e.entry_id = d.entry_id "
            "WHERE d.namespace = ? AND e.namespace = d.namespace",
            (namespace,),
        ).fetchone()
        if int(discovered["n"]) != int(joined["n"]):
            raise RuntimeError(f"representative discovery lookup failed for namespace {namespace!r}")


def backfill_entry_identifiers(conn: sqlite3.Connection) -> int:
    """Populate ``entry_identifiers`` for existing revisions idempotently.

    Uses the canonical retrieval tokenizer and field precedence
    (conditions < claim < title) so the derived identifier index matches what
    ``index_rebuild`` produces. All lifecycles are included, matching
    ``index_rebuild``; ``INSERT OR IGNORE`` keeps repeated runs stable. The
    caller owns the transaction.
    """
    from .retrieval import RetrievalManager

    rows = conn.execute(
        "SELECT entry_id, revision_id, title, claim, conditions "
        "FROM entry_revisions ORDER BY entry_id, revision_id"
    ).fetchall()
    inserted = 0
    for row in rows:
        tokens = RetrievalManager._identifier_field_tokens(
            str(row["title"]), str(row["claim"]), row["conditions"]
        )
        if not tokens:
            continue
        values = [
            (token, str(row["revision_id"]), str(row["entry_id"]), field_name)
            for token, field_name in sorted(tokens.items())
        ]
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO entry_identifiers (token, revision_id, entry_id, field) "
            "VALUES (?, ?, ?, ?)",
            values,
        )
        inserted += conn.total_changes - before
    return inserted


def backfill_persistence_v2(conn: sqlite3.Connection, at: datetime | None = None) -> dict[str, int]:
    """Backfill Phase B tables idempotently and validate before activation.

    The caller owns the transaction. Only legitimate active proposals become
    pending discovery rows; ambiguous history is quarantined for an operator.
    Re-running with unchanged data leaves counts and IDs unchanged.
    """
    now = at if at is not None else datetime.now(UTC)
    before_counts = _group_counts(conn)
    entries = {
        str(row["entry_id"]): row
        for row in conn.execute(
            "SELECT entry_id, namespace, current_revision_id FROM entries ORDER BY entry_id"
        ).fetchall()
    }
    revision_rows = conn.execute(
        "SELECT * FROM entry_revisions ORDER BY entry_id, created_at, revision_id"
    ).fetchall()
    revisions_by_id: dict[str, sqlite3.Row] = {}
    revisions_by_entry: dict[str, list[sqlite3.Row]] = {}
    for row in revision_rows:
        revision_id = str(row["revision_id"])
        entry_id = str(row["entry_id"])
        revisions_by_id[revision_id] = row
        revisions_by_entry.setdefault(entry_id, []).append(row)
    review_states: dict[str, set[str]] = {}
    for row in conn.execute("SELECT revision_id, state FROM review_jobs").fetchall():
        review_states.setdefault(str(row["revision_id"]), set()).add(str(row["state"]))
    review_results: dict[str, set[str]] = {}
    for row in conn.execute("SELECT revision_id, result FROM reviews").fetchall():
        review_results.setdefault(str(row["revision_id"]), set()).add(str(row["result"]))

    for entry_id, entry in entries.items():
        namespace = str(entry["namespace"])
        current_revision_id = (
            None if entry["current_revision_id"] is None else str(entry["current_revision_id"])
        )
        entry_revisions = revisions_by_entry.get(entry_id, [])
        current_revision = (
            revisions_by_id.get(current_revision_id) if current_revision_id is not None else None
        )
        current_valid = (
            current_revision is not None
            and str(current_revision["entry_id"]) == entry_id
            and str(current_revision["lifecycle"]) in ("candidate", "published", "disputed")
        )
        inactive_current_valid = (
            current_revision is not None
            and str(current_revision["entry_id"]) == entry_id
            and str(current_revision["lifecycle"]) in ("archived", "superseded")
        )
        if current_revision_id is not None and not current_valid and not inactive_current_valid:
            quarantine_record(
                conn,
                object_type="entry",
                object_id=entry_id,
                reason="current_pointer_invalid",
                details={
                    "entry_id": entry_id,
                    "current_revision_id": current_revision_id,
                    "namespace": namespace,
                },
                at=now,
            )
        for revision in entry_revisions:
            revision_id = str(revision["revision_id"])
            lifecycle = str(revision["lifecycle"])
            scope = _row_scope(revision["scope"])
            applicability = build_applicability(scope, ())
            semantic = semantic_hash(
                namespace,
                str(revision["kind"]),
                str(revision["title"]),
                str(revision["claim"]),
                scope,
                conditions=revision["conditions"],
                expected_result=revision["expected_result"],
                limitations=revision["limitations"],
                applicability=applicability,
                valid_from=revision["valid_from"],
                valid_until=revision["valid_until"],
            )
            existing_policy = conn.execute(
                "SELECT semantic_hash FROM revision_policy WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
            if existing_policy is None:
                conn.execute(
                    """
                    INSERT INTO revision_policy
                        (revision_id, applicability, importance, scope_mode, review_after,
                         semantic_hash, schema_version)
                    VALUES (?, ?, 3, 'exact', NULL, ?, ?)
                    """,
                    (
                        revision_id,
                        canonical_applicability_json(applicability),
                        semantic,
                        SEMANTIC_HASH_VERSION,
                    ),
                )
            elif str(existing_policy["semantic_hash"]).startswith("legacy:"):
                conn.execute(
                    "UPDATE revision_policy SET applicability = ?, semantic_hash = ?, "
                    "schema_version = ? WHERE revision_id = ?",
                    (
                        canonical_applicability_json(applicability),
                        semantic,
                        SEMANTIC_HASH_VERSION,
                        revision_id,
                    ),
                )
            if lifecycle in ("superseded", "archived"):
                conn.execute("DELETE FROM discovery WHERE revision_id = ?", (revision_id,))
                continue
            if current_valid and revision_id == current_revision_id:
                _write_backfilled_discovery(
                    conn,
                    revision_id=revision_id,
                    entry_id=entry_id,
                    namespace=namespace,
                    slot="base",
                    scope=scope,
                    claim=str(revision["claim"]),
                    valid_from=revision["valid_from"],
                    valid_until=revision["valid_until"],
                )
                _ensure_backfilled_fts(conn, revision)
                continue
            quarantine_reason: str | None = None
            if lifecycle not in ("candidate", "disputed"):
                quarantine_reason = "unexpected_active_non_current_lifecycle"
            elif not current_valid:
                quarantine_reason = "current_pointer_missing_or_invalid"
            else:
                states = review_states.get(revision_id, set())
                results = review_results.get(revision_id, set())
                ancestry_ok = _ancestry_reaches(revision_id, current_revision_id, revisions_by_id)
                active_job = bool(states & {"queued", "leased", "exhausted"})
                disputed_conflict = lifecycle == "disputed" and "contradicts" in results
                if not ancestry_ok:
                    quarantine_reason = "ancestry_mismatch"
                elif not (active_job or disputed_conflict):
                    quarantine_reason = "review_state_inactive_or_unknown"
            if quarantine_reason is not None:
                conn.execute("DELETE FROM discovery WHERE revision_id = ?", (revision_id,))
                quarantine_record(
                    conn,
                    object_type="revision",
                    object_id=revision_id,
                    reason=quarantine_reason,
                    details={
                        "entry_id": entry_id,
                        "revision_id": revision_id,
                        "lifecycle": lifecycle,
                        "current_revision_id": current_revision_id,
                        "namespace": namespace,
                    },
                    at=now,
                )
                continue
            _write_backfilled_discovery(
                conn,
                revision_id=revision_id,
                entry_id=entry_id,
                namespace=namespace,
                slot="pending",
                scope=scope,
                claim=str(revision["claim"]),
                valid_from=revision["valid_from"],
                valid_until=revision["valid_until"],
            )
            _ensure_backfilled_fts(conn, revision)
    backfill_entry_identifiers(conn)
    _validate_persistence_v2(conn, before_counts)
    policy_count = int(conn.execute("SELECT COUNT(*) AS n FROM revision_policy").fetchone()["n"])
    discovery_count = int(conn.execute("SELECT COUNT(*) AS n FROM discovery").fetchone()["n"])
    quarantine_count = int(conn.execute("SELECT COUNT(*) AS n FROM quarantine_records").fetchone()["n"])
    return {
        "revision_policy": policy_count,
        "discovery": discovery_count,
        "quarantine": quarantine_count,
    }


__all__ = [
    "CHANGE_EVENT_RETENTION_DAYS",
    "MAX_TASK_NOTE_BYTES",
    "SEMANTIC_HASH_VERSION",
    "KnowledgeManager",
    "append_change_event",
    "backfill_entry_identifiers",
    "backfill_persistence_v2",
    "build_applicability",
    "build_entry_detail",
    "bump_counter",
    "canonical_applicability_json",
    "canonical_scope",
    "content_hash",
    "current_change_sequence",
    "enqueue_outbox",
    "ensure_topic",
    "invalidate_summaries_for_revisions",
    "link_revision_topics",
    "normalize_text",
    "normalized_scope_dimensions",
    "purge_expired_change_events",
    "quarantine_record",
    "resolve_topic",
    "semantic_hash",
    "set_topic_parent",
]
