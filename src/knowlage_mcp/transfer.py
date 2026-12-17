# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Version 2 JSONL export/import with rebuildable derived state.

Schema version 2 records every canonical knowledge field, the versioned
revision policy, namespaces, topics, provenance and sanitized feedback, while
excluding task notes, aggregate counters, change-feed cursors/events,
watermark handles, idempotency responses, audit logs and derived summaries.
Import rebuilds discovery, policy, FTS, topics and summaries, preserves IDs,
trust labels, evidence hashes and timestamps, never reactivates archived,
superseded or deletion-ledger objects, and is idempotent.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .db import Database, iso
from .models import (
    ErrorCode,
    EvidenceClass,
    FeedbackCategory,
    Kind,
    Lifecycle,
    Scope,
    ServiceError,
)
from .ops import rebuild_topic_summary

SCHEMA_VERSION = 2
MAX_IMPORT_BYTES = 32 * 1024 * 1024
MAX_IMPORT_RECORDS = 50000
_CLAIM_BYTES_DEFAULT = 8192
_EXPORT_EXCLUDED = (
    "task_notes",
    "counters",
    "change_events",
    "change_cursors",
    "watermark_handles",
    "page_snapshots",
    "idempotency_records",
    "audit_events",
    "summary_lines",
    "summary_sources",
)


class _DryRunRollback(Exception):
    """Internal sentinel that rolls back a dry-run import transaction."""


def _safe_relative(value: str) -> bool:
    if not value:
        return True
    path = Path(value)
    if path.is_absolute():
        return False
    return ".." not in path.parts


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
        is not None
    )


def sync_revision_identifiers(
    conn: sqlite3.Connection,
    *,
    entry_id: str,
    revision_id: str,
    title: str,
    claim: str,
    conditions: object | None,
) -> None:
    """Insert derived identifier rows for one imported revision.

    Uses the same tokenizer and field precedence as ``index_entry_revision`` so
    an import followed by ``index_rebuild`` leaves the identifier index
    unchanged. The caller owns the transaction, preserving atomicity.
    """
    from .retrieval import RetrievalManager

    conditions_text = None if conditions is None else str(conditions)
    tokens = RetrievalManager._identifier_field_tokens(title, claim, conditions_text)
    if not tokens:
        return
    rows = [(token, revision_id, entry_id, field_name) for token, field_name in sorted(tokens.items())]
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO entry_identifiers (token, revision_id, entry_id, field) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
    except sqlite3.OperationalError as exc:
        # Schema-4 databases created before the identifier table existed still
        # rely on the bounded FTS document-frequency fallback. Only that
        # missing-table case is tolerated; lock and I/O errors must roll back
        # the import transaction.
        message = str(exc).lower()
        if "no such table" in message and "entry_identifiers" in message:
            return
        raise


def _json_value(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str) or not value:
        return default
    try:
        parsed = json.loads(value)
    except ValueError:
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _ledger_sets(
    conn: sqlite3.Connection, extra_ledger: str | Path | None = None
) -> tuple[set[str], set[str], set[str]]:
    entries: set[str] = set()
    revisions: set[str] = set()
    evidence: set[str] = set()
    rows: list[Mapping[str, Any]] = []
    if _table_exists(conn, "deletion_ledger"):
        rows.extend(
            dict(row) for row in conn.execute("SELECT object_type, object_id FROM deletion_ledger").fetchall()
        )
    if extra_ledger is not None:
        from .backup import read_deletion_ledger

        rows.extend(read_deletion_ledger(extra_ledger))
    for row in rows:
        object_type = str(row.get("object_type", ""))
        object_id = str(row.get("object_id", ""))
        if object_type == "entry":
            entries.add(object_id)
        elif object_type == "revision":
            revisions.add(object_id)
        elif object_type == "evidence":
            evidence.add(object_id)
    return entries, revisions, evidence


def export_jsonl_v2(
    db: Database,
    *,
    namespace: str | None,
    path: str | Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Export canonical knowledge as schema-version-2 JSONL atomically."""
    target = Path(path)
    if target.exists() and target.is_dir():
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "export path must be a file")
    at = now or datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    entries: list[str] = []
    revision_count = 0
    namespace_count = 0
    with db.read_transaction() as conn:
        if namespace is not None:
            exists = conn.execute("SELECT 1 FROM namespaces WHERE name = ?", (namespace,)).fetchone()
            if exists is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "namespace not found")
        deleted_entries, deleted_revisions, deleted_evidence = _ledger_sets(conn)
        has_policy = _table_exists(conn, "revision_policy")
        has_topics = _table_exists(conn, "revision_topics") and _table_exists(conn, "topics")
        has_feedback = _table_exists(conn, "feedback")
        has_corroborations = _table_exists(conn, "revision_corroborations")
        entries.append(
            json.dumps(
                {
                    "type": "header",
                    "schema_version": SCHEMA_VERSION,
                    "app_version": __version__,
                    "created_at": iso(at),
                },
                sort_keys=True,
            )
        )
        if namespace is None:
            namespace_rows = conn.execute(
                "SELECT name, kind, description, created_at FROM namespaces ORDER BY name"
            ).fetchall()
            entry_rows = conn.execute("SELECT * FROM entries ORDER BY created_at, entry_id").fetchall()
        else:
            namespace_rows = conn.execute(
                "SELECT name, kind, description, created_at FROM namespaces WHERE name = ?",
                (namespace,),
            ).fetchall()
            entry_rows = conn.execute(
                "SELECT * FROM entries WHERE namespace = ? ORDER BY created_at, entry_id",
                (namespace,),
            ).fetchall()
        for row in namespace_rows:
            namespace_count += 1
            entries.append(
                json.dumps(
                    {
                        "type": "namespace",
                        "name": str(row["name"]),
                        "kind": str(row["kind"]),
                        "description": row["description"],
                        "created_at": row["created_at"],
                    },
                    sort_keys=True,
                )
            )
        export_entries = 0
        for entry in entry_rows:
            entry_id = str(entry["entry_id"])
            if entry_id in deleted_entries:
                continue
            entry_namespace = str(entry["namespace"])
            revision_rows = conn.execute(
                "SELECT * FROM entry_revisions WHERE entry_id = ? ORDER BY created_at, revision_id",
                (entry_id,),
            ).fetchall()
            exported_revisions: list[dict[str, Any]] = []
            for revision in revision_rows:
                revision_id = str(revision["revision_id"])
                if revision_id in deleted_revisions:
                    continue
                sources = [
                    {
                        "source_id": str(source["source_id"]),
                        "kind": str(source["kind"]),
                        "role": str(source["role"]),
                        "identity": source["identity"],
                        "uri": source["uri"],
                        "snapshot_hash": source["snapshot_hash"],
                        "trust": str(source["trust"]),
                        "detail": source["detail"],
                        "created_at": source["created_at"],
                    }
                    for source in conn.execute(
                        "SELECT * FROM sources WHERE revision_id = ? ORDER BY created_at, source_id",
                        (revision_id,),
                    ).fetchall()
                ]
                reviews = [
                    {
                        "review_id": str(review["review_id"]),
                        "reviewer_agent_id": str(review["reviewer_agent_id"]),
                        "reviewer_root_id": str(review["reviewer_root_id"]),
                        "result": str(review["result"]),
                        "method": str(review["method"]),
                        "evidence": review["evidence"],
                        "conditions": review["conditions"],
                        "limitations": review["limitations"],
                        "created_at": review["created_at"],
                    }
                    for review in conn.execute(
                        "SELECT * FROM reviews WHERE revision_id = ? ORDER BY created_at, review_id",
                        (revision_id,),
                    ).fetchall()
                ]
                policy: dict[str, Any] = {}
                if has_policy:
                    policy_row = conn.execute(
                        "SELECT applicability, importance, scope_mode, review_after, "
                        "semantic_hash, schema_version FROM revision_policy WHERE revision_id = ?",
                        (revision_id,),
                    ).fetchone()
                    if policy_row is not None:
                        applicability = _json_value(policy_row["applicability"], {})
                        policy = {
                            "applicability": applicability,
                            "importance": int(policy_row["importance"]),
                            "scope_mode": str(policy_row["scope_mode"]),
                            "review_after": policy_row["review_after"],
                            "semantic_hash": str(policy_row["semantic_hash"]),
                            "schema_version": int(policy_row["schema_version"]),
                        }
                topics: list[str] = []
                if has_topics:
                    topics = [
                        str(row["slug"])
                        for row in conn.execute(
                            "SELECT t.slug FROM revision_topics rt "
                            "JOIN topics t ON t.topic_id = rt.topic_id "
                            "WHERE rt.revision_id = ? ORDER BY t.slug",
                            (revision_id,),
                        ).fetchall()
                    ]
                provenance = [
                    {
                        "to_revision_id": str(row["to_revision_id"]),
                        "relation": str(row["relation"]),
                        "created_at": row["created_at"],
                    }
                    for row in conn.execute(
                        "SELECT to_revision_id, relation, created_at FROM provenance_edges "
                        "WHERE from_revision_id = ? ORDER BY created_at, edge_id",
                        (revision_id,),
                    ).fetchall()
                ]
                corroborations: list[dict[str, Any]] = []
                if has_corroborations:
                    corroborations = [
                        {
                            "corroboration_id": str(row["corroboration_id"]),
                            "evidence_id": row["evidence_id"],
                            "sha256": row["sha256"],
                            "author_agent_id": str(row["author_agent_id"]),
                            "author_root_id": str(row["author_root_id"]),
                            "detail_hash": str(row["detail_hash"]),
                            "provenance": _json_value(row["provenance"], {}),
                            "created_at": row["created_at"],
                        }
                        for row in conn.execute(
                            "SELECT * FROM revision_corroborations WHERE revision_id = ? "
                            "ORDER BY created_at, corroboration_id",
                            (revision_id,),
                        ).fetchall()
                    ]
                feedback: list[dict[str, Any]] = []
                if has_feedback:
                    feedback = [
                        {
                            "feedback_id": str(row["feedback_id"]),
                            "category": str(row["category"]),
                            "reason": row["reason"],
                            "estimated_time_saved_minutes": row["estimated_time_saved_minutes"],
                            "created_at": row["created_at"],
                        }
                        for row in conn.execute(
                            "SELECT feedback_id, category, reason, estimated_time_saved_minutes, "
                            "created_at FROM feedback WHERE revision_id = ? ORDER BY created_at",
                            (revision_id,),
                        ).fetchall()
                    ]
                evidence_meta = [
                    {
                        "evidence_id": str(row["evidence_id"]),
                        "sha256": str(row["sha256"]),
                        "size_bytes": int(row["size_bytes"]),
                        "media_type": str(row["media_type"]),
                        "storage_path": str(row["storage_path"]),
                        "redacted": int(row["redacted"]),
                        "name": row["name"],
                        "created_at": row["created_at"],
                    }
                    for row in conn.execute(
                        "SELECT evidence_id, sha256, size_bytes, media_type, storage_path, "
                        "redacted, name, created_at FROM evidence_objects WHERE revision_id = ? "
                        "ORDER BY created_at, evidence_id",
                        (revision_id,),
                    ).fetchall()
                    if str(row["evidence_id"]) not in deleted_evidence
                ]
                exported_revisions.append(
                    {
                        "revision_id": revision_id,
                        "prev_revision_id": revision["prev_revision_id"],
                        "kind": str(revision["kind"]),
                        "title": str(revision["title"]),
                        "claim": str(revision["claim"]),
                        "conditions": revision["conditions"],
                        "expected_result": revision["expected_result"],
                        "limitations": revision["limitations"],
                        "tags": _json_value(revision["tags"], []),
                        "scope": _json_value(revision["scope"], {}),
                        "observed_at": revision["observed_at"],
                        "valid_from": revision["valid_from"],
                        "valid_until": revision["valid_until"],
                        "last_verified_at": revision["last_verified_at"],
                        "author_agent_id": str(revision["author_agent_id"]),
                        "author_root_id": str(revision["author_root_id"]),
                        "contributors": _json_value(revision["contributors"], []),
                        "source_role": str(revision["source_role"]),
                        "evidence_class": str(revision["evidence_class"]),
                        "sensitivity": str(revision["sensitivity"]),
                        "lifecycle": str(revision["lifecycle"]),
                        "content_hash": str(revision["content_hash"]),
                        "created_at": revision["created_at"],
                        "sources": sources,
                        "reviews": reviews,
                        "policy": policy,
                        "topics": topics,
                        "provenance": provenance,
                        "corroborations": corroborations,
                        "feedback": feedback,
                        "evidence": evidence_meta,
                    }
                )
                revision_count += 1
            if not exported_revisions and entry["current_revision_id"] in deleted_revisions:
                continue
            entries.append(
                json.dumps(
                    {
                        "type": "entry",
                        "entry_id": entry_id,
                        "namespace": entry_namespace,
                        "created_at": entry["created_at"],
                        "created_by_agent_id": str(entry["created_by_agent_id"]),
                        "current_revision_id": entry["current_revision_id"],
                        "revisions": exported_revisions,
                    },
                    sort_keys=True,
                )
            )
            export_entries += 1
            if len(entries) > MAX_IMPORT_RECORDS:
                raise ServiceError(
                    ErrorCode.BUDGET_EXCEEDED,
                    "export exceeds the 50000 record bound",
                    details={"max_records": MAX_IMPORT_RECORDS},
                )
    payload = "\n".join(entries) + "\n"
    if len(payload.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ServiceError(
            ErrorCode.BUDGET_EXCEEDED,
            "export exceeds the 32 MiB bound",
            details={"max_bytes": MAX_IMPORT_BYTES},
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".export-", suffix=".jsonl")
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()
            raise
    except ServiceError:
        raise
    except OSError as exc:
        from .backup import _storage_error

        raise _storage_error(exc) from exc
    return {
        "path": str(target),
        "schema_version": SCHEMA_VERSION,
        "entries": export_entries,
        "revisions": revision_count,
        "namespaces": namespace_count,
        "exported_at": iso(at),
        "excluded": list(_EXPORT_EXCLUDED),
    }


def _validate_scope(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    try:
        return Scope.model_validate(value).model_dump(mode="json", exclude_none=True)
    except Exception:
        return {}


def _policy_values(
    *,
    namespace: str,
    revision: Mapping[str, Any],
    kind: Kind,
    scope: Scope,
    policy_raw: Any,
) -> tuple[str, int, str, str | None, str, int]:
    from .knowledge import build_applicability, canonical_applicability_json, semantic_hash

    policy = policy_raw if isinstance(policy_raw, dict) else {}
    applicability_raw = policy.get("applicability")
    if isinstance(applicability_raw, dict) and applicability_raw:
        applicability: dict[str, Any] = dict(applicability_raw)
        applies_all = applicability.get("applies_all")
        if not isinstance(applies_all, list) and isinstance(applicability.get("dimensions"), dict):
            applies_all = [
                str(dimension)
                for dimension, entry in applicability["dimensions"].items()
                if isinstance(entry, dict) and entry.get("state") == "all"
            ]
        try:
            applicability = build_applicability(scope, applies_all if isinstance(applies_all, list) else ())
        except ServiceError:
            applicability = build_applicability(scope, ())
    else:
        applicability = build_applicability(scope, ())
    importance_raw = policy.get("importance", 3)
    try:
        importance = int(importance_raw)
    except (TypeError, ValueError):
        importance = 3
    importance = min(5, max(1, importance))
    scope_mode_raw = str(policy.get("scope_mode", "exact"))
    applies = applicability.get("applies_all", [])
    if scope_mode_raw not in {"exact", "explicit"}:
        scope_mode_raw = "explicit" if applies else "exact"
    review_after = policy.get("review_after")
    review_after_text = str(review_after) if isinstance(review_after, str) and review_after else None
    semantic_raw = policy.get("semantic_hash")
    if isinstance(semantic_raw, str) and semantic_raw:
        semantic = semantic_raw
    else:
        semantic = semantic_hash(
            namespace,
            kind,
            str(revision.get("title", "")),
            str(revision.get("claim", "")),
            scope,
            conditions=revision.get("conditions"),
            expected_result=revision.get("expected_result"),
            limitations=revision.get("limitations"),
            applicability=applicability,
            valid_from=revision.get("valid_from"),
            valid_until=revision.get("valid_until"),
        )
    schema_version_raw = policy.get("schema_version", 1)
    try:
        policy_schema = max(1, int(schema_version_raw))
    except (TypeError, ValueError):
        policy_schema = 1
    return (
        canonical_applicability_json(applicability),
        importance,
        scope_mode_raw,
        review_after_text,
        semantic,
        policy_schema,
    )


def _move_current_pointer(conn: sqlite3.Connection, entry_id: str, target_revision_id: str) -> bool:
    entry = conn.execute("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
    if entry is None:
        return False
    current = None if entry["current_revision_id"] is None else str(entry["current_revision_id"])
    if current == target_revision_id:
        return True
    target = conn.execute(
        "SELECT lifecycle, prev_revision_id FROM entry_revisions WHERE revision_id = ? AND entry_id = ?",
        (target_revision_id, entry_id),
    ).fetchone()
    if target is None or str(target["lifecycle"]) in {
        Lifecycle.ARCHIVED.value,
        Lifecycle.SUPERSEDED.value,
    }:
        return False
    if current is None:
        try:
            conn.execute(
                "UPDATE entries SET current_revision_id = ? "
                "WHERE entry_id = ? AND current_revision_id IS NULL",
                (target_revision_id, entry_id),
            )
        except sqlite3.IntegrityError:
            return False
        return True
    chain: list[str] = []
    cursor: str | None = target_revision_id
    seen: set[str] = set()
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        if cursor == current:
            break
        chain.append(cursor)
        row = conn.execute(
            "SELECT prev_revision_id, entry_id FROM entry_revisions WHERE revision_id = ?",
            (cursor,),
        ).fetchone()
        if row is None or str(row["entry_id"]) != entry_id or row["prev_revision_id"] is None:
            return False
        cursor = str(row["prev_revision_id"])
    if cursor != current:
        return False
    try:
        for next_revision in reversed(chain):
            conn.execute(
                "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
                (next_revision, entry_id),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def import_jsonl_v2(
    db: Database,
    path: str | Path,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    config: Any | None = None,
    evidence_root: str | Path | None = None,
    extra_ledger: str | Path | None = None,
) -> dict[str, Any]:
    """Import a schema-version-1 or schema-version-2 JSONL file idempotently."""
    source = Path(path)
    if not source.is_file() or source.is_symlink():
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "import path must be an existing regular file")
    if source.stat().st_size > MAX_IMPORT_BYTES:
        raise ServiceError(
            ErrorCode.BUDGET_EXCEEDED,
            "import file exceeds the 32 MiB bound",
            details={"max_bytes": MAX_IMPORT_BYTES},
        )
    records: list[dict[str, Any]] = []
    malformed_lines = 0
    try:
        with source.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                if len(records) + malformed_lines + 1 > MAX_IMPORT_RECORDS:
                    raise ServiceError(
                        ErrorCode.BUDGET_EXCEEDED,
                        "import file exceeds the 50000 record bound",
                        details={"max_records": MAX_IMPORT_RECORDS},
                    )
                parsed = json.loads(text)
                if not isinstance(parsed, dict):
                    malformed_lines += 1
                    continue
                records.append(parsed)
    except ServiceError:
        raise
    except (OSError, ValueError) as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "import file is not valid JSONL") from exc
    if not records:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "import file is missing a header")
    header = records[0]
    if header.get("type") != "header" and header.get("kind") != "header":
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "import file is missing a header")
    try:
        schema_version = int(header.get("schema_version", 0))
    except (TypeError, ValueError) as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid import schema version") from exc
    if schema_version < 1 or schema_version > SCHEMA_VERSION:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "unsupported import schema version")
    v2 = schema_version >= 2
    at = now or datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    max_claim_bytes = _CLAIM_BYTES_DEFAULT
    if config is not None and hasattr(config, "limits"):
        max_claim_bytes = int(getattr(config.limits, "claim_body_bytes", _CLAIM_BYTES_DEFAULT))

    def valid_namespace_name(name: str) -> bool:
        return (
            bool(name) and name not in {".", ".."} and not any(char in name for char in ("/", "\\", "\x00"))
        )

    def validate_revision(revision: Any) -> dict[str, Any] | None:
        if not isinstance(revision, dict):
            return None
        revision_id = revision.get("revision_id")
        if not isinstance(revision_id, str) or not revision_id.strip():
            return None
        tags = revision.get("tags") or []
        scope = revision.get("scope") or {}
        if not isinstance(tags, list) or not isinstance(scope, dict):
            return None
        sources = revision.get("sources") or []
        if not isinstance(sources, list):
            return None
        for source_ref in sources:
            if not isinstance(source_ref, dict):
                return None
            for key in ("storage_path", "path"):
                if key in source_ref and not _safe_relative(str(source_ref[key])):
                    return None
        if len(str(revision.get("claim", "")).encode("utf-8")) > max_claim_bytes:
            return None
        if v2 and "lifecycle" in revision:
            try:
                Lifecycle(str(revision.get("lifecycle")))
            except ValueError:
                return None
        return revision

    counts: dict[str, Any] = {
        "created_entries": 0,
        "created_revisions": 0,
        "skipped": 0,
        "skipped_deleted": 0,
        "conflicts": 0,
        "malformed": malformed_lines,
        "downgraded": 0,
        "namespaces_created": 0,
        "reviews": 0,
        "topics": 0,
        "summaries_rebuilt": 0,
        "feedback": 0,
        "corroborations": 0,
        "provenance": 0,
        "evidence": 0,
        "dry_run": dry_run,
    }
    from .knowledge import link_revision_topics, mark_revision_published, stable_id

    try:
        with db.transaction() as conn:
            deleted_entries, deleted_revisions, deleted_evidence = _ledger_sets(conn, extra_ledger)
            seen_revision_ids: set[str] = set()
            deferred_prev: list[tuple[str, str, str]] = []
            deferred_provenance: list[tuple[str, str, str, str]] = []
            deferred_current: list[tuple[str, str]] = []
            touched_topics: set[str] = set()
            for record in records[1:]:
                record_type = record.get("type")
                if record_type == "namespace":
                    raw_name = record.get("name")
                    name = raw_name.strip() if isinstance(raw_name, str) else ""
                    if not valid_namespace_name(name):
                        counts["malformed"] += 1
                        continue
                    if conn.execute("SELECT 1 FROM namespaces WHERE name = ?", (name,)).fetchone() is None:
                        conn.execute(
                            "INSERT INTO namespaces (name, kind, description, created_at) "
                            "VALUES (?, ?, ?, ?)",
                            (
                                name,
                                str(record.get("kind", "shared")),
                                record.get("description"),
                                iso(at),
                            ),
                        )
                        counts["namespaces_created"] += 1
                    continue
                if record_type != "entry":
                    counts["malformed"] += 1
                    continue
                raw_namespace = record.get("namespace")
                raw_entry_id = record.get("entry_id")
                namespace = raw_namespace.strip() if isinstance(raw_namespace, str) else ""
                entry_id = raw_entry_id.strip() if isinstance(raw_entry_id, str) else ""
                if not valid_namespace_name(namespace) or not entry_id:
                    counts["malformed"] += 1
                    continue
                if entry_id in deleted_entries:
                    raw_revisions = record.get("revisions") or []
                    counts["skipped_deleted"] += max(
                        1, len(raw_revisions) if isinstance(raw_revisions, list) else 1
                    )
                    continue
                entry_row = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
                if entry_row is not None and str(entry_row["namespace"]) != namespace:
                    counts["conflicts"] += 1
                    continue
                raw_revisions = record.get("revisions") or []
                if not isinstance(raw_revisions, list):
                    counts["malformed"] += 1
                    continue
                revisions: list[dict[str, Any]] = []
                for revision in raw_revisions:
                    validated = validate_revision(revision)
                    if validated is None:
                        counts["malformed"] += 1
                        continue
                    revision_id = str(validated["revision_id"]).strip()
                    if revision_id in deleted_revisions:
                        counts["skipped_deleted"] += 1
                        continue
                    if (
                        conn.execute(
                            "SELECT 1 FROM entry_revisions WHERE revision_id = ?", (revision_id,)
                        ).fetchone()
                        is not None
                    ):
                        counts["skipped"] += 1
                        continue
                    if revision_id in seen_revision_ids:
                        counts["malformed"] += 1
                        continue
                    seen_revision_ids.add(revision_id)
                    revisions.append(validated)
                if entry_row is None and not revisions:
                    continue
                if conn.execute("SELECT 1 FROM namespaces WHERE name = ?", (namespace,)).fetchone() is None:
                    conn.execute(
                        "INSERT INTO namespaces (name, kind, description, created_at) VALUES (?, ?, NULL, ?)",
                        (namespace, "shared", iso(at)),
                    )
                    counts["namespaces_created"] += 1
                if entry_row is None:
                    conn.execute(
                        "INSERT INTO entries (entry_id, namespace, created_at, "
                        "created_by_agent_id, current_revision_id) VALUES (?, ?, ?, ?, NULL)",
                        (
                            entry_id,
                            namespace,
                            str(record.get("created_at") or iso(at)),
                            str(record.get("created_by_agent_id") or "import"),
                        ),
                    )
                    counts["created_entries"] += 1
                    entry_current: str | None = None
                else:
                    current_raw = entry_row["current_revision_id"]
                    entry_current = None if current_raw is None else str(current_raw)
                for revision in revisions:
                    revision_id = str(revision["revision_id"]).strip()
                    kind_value = str(revision.get("kind", "observation"))
                    try:
                        kind = Kind(kind_value)
                    except ValueError:
                        kind = Kind.OBSERVATION
                    tags = revision.get("tags") or []
                    scope_data = _validate_scope(revision.get("scope"))
                    try:
                        scope_model = Scope.model_validate(scope_data)
                    except Exception:
                        scope_model = Scope()
                    claim_text = str(revision.get("claim", ""))
                    title_text = str(revision.get("title", "")) or "imported entry"
                    prev_candidate = revision.get("prev_revision_id")
                    prev_revision_id: str | None = None
                    if (
                        prev_candidate
                        and conn.execute(
                            "SELECT 1 FROM entry_revisions WHERE revision_id = ?",
                            (str(prev_candidate),),
                        ).fetchone()
                        is not None
                    ):
                        prev_revision_id = str(prev_candidate)
                    if v2:
                        try:
                            lifecycle = Lifecycle(str(revision.get("lifecycle", "candidate")))
                        except ValueError:
                            lifecycle = Lifecycle.CANDIDATE
                        try:
                            evidence_class = EvidenceClass(str(revision.get("evidence_class", "unverified")))
                        except ValueError:
                            evidence_class = EvidenceClass.UNVERIFIED
                        last_verified = revision.get("last_verified_at")
                        last_verified_text = (
                            str(last_verified) if isinstance(last_verified, str) and last_verified else None
                        )
                    else:
                        lifecycle = Lifecycle.CANDIDATE
                        evidence_class = EvidenceClass.UNVERIFIED
                        last_verified_text = None
                        if revision.get("lifecycle") not in {None, "candidate"} or revision.get(
                            "evidence_class"
                        ) not in {None, "unverified"}:
                            counts["downgraded"] += 1
                    conn.execute(
                        """
                        INSERT INTO entry_revisions
                            (revision_id, entry_id, prev_revision_id, kind, title, claim,
                             conditions, expected_result, limitations, tags, scope, observed_at,
                             valid_from, valid_until, last_verified_at, author_agent_id,
                             author_root_id, contributors, source_role, evidence_class,
                             sensitivity, lifecycle, content_hash, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            revision_id,
                            entry_id,
                            prev_revision_id,
                            kind.value,
                            title_text,
                            claim_text,
                            revision.get("conditions"),
                            revision.get("expected_result"),
                            revision.get("limitations"),
                            json.dumps([str(tag) for tag in tags]),
                            json.dumps(scope_data),
                            str(revision.get("observed_at") or iso(at)),
                            revision.get("valid_from"),
                            revision.get("valid_until"),
                            last_verified_text,
                            str(revision.get("author_agent_id") or "import"),
                            str(revision.get("author_root_id") or "import"),
                            json.dumps([str(item) for item in revision.get("contributors", []) or []]),
                            str(revision.get("source_role") or "imported"),
                            evidence_class.value,
                            str(revision.get("sensitivity") or "normal"),
                            lifecycle.value,
                            str(revision.get("content_hash") or revision_id),
                            str(revision.get("created_at") or iso(at)),
                        ),
                    )
                    counts["created_revisions"] += 1
                    if lifecycle is Lifecycle.PUBLISHED:
                        mark_revision_published(conn, revision_id, at)
                    if prev_candidate and prev_revision_id is None and str(prev_candidate) != revision_id:
                        deferred_prev.append((revision_id, entry_id, str(prev_candidate)))
                    applicability_json, importance, scope_mode, review_after, semantic, policy_schema = (
                        _policy_values(
                            namespace=namespace,
                            revision=revision,
                            kind=kind,
                            scope=scope_model,
                            policy_raw=revision.get("policy") if v2 else None,
                        )
                    )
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
                            applicability_json,
                            importance,
                            scope_mode,
                            review_after,
                            semantic,
                            policy_schema,
                        ),
                    )
                    if lifecycle not in {Lifecycle.ARCHIVED, Lifecycle.SUPERSEDED}:
                        conn.execute(
                            "INSERT INTO entry_fts "
                            "(entry_id, revision_id, title, claim, conditions, tags) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                entry_id,
                                revision_id,
                                title_text,
                                claim_text,
                                revision.get("conditions"),
                                json.dumps([str(tag) for tag in tags]),
                            ),
                        )
                    sync_revision_identifiers(
                        conn,
                        entry_id=entry_id,
                        revision_id=revision_id,
                        title=title_text,
                        claim=claim_text,
                        conditions=revision.get("conditions"),
                    )
                    for source_ref in revision.get("sources", []) or []:
                        source_id = str(
                            source_ref.get("source_id")
                            or "src_"
                            + hashlib.sha256(
                                (revision_id + str(source_ref.get("kind"))).encode()
                            ).hexdigest()[:24]
                        )
                        if (
                            conn.execute("SELECT 1 FROM sources WHERE source_id = ?", (source_id,)).fetchone()
                            is not None
                        ):
                            continue
                        conn.execute(
                            "INSERT INTO sources (source_id, revision_id, kind, role, "
                            "identity, uri, snapshot_hash, trust, detail, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                source_id,
                                revision_id,
                                str(source_ref.get("kind") or "imported"),
                                str(source_ref.get("role") or "supporting"),
                                source_ref.get("identity"),
                                source_ref.get("uri"),
                                source_ref.get("snapshot_hash"),
                                str(source_ref.get("trust") or "unverified"),
                                source_ref.get("detail"),
                                str(source_ref.get("created_at") or iso(at)),
                            ),
                        )
                    for review in revision.get("reviews", []) or []:
                        if not isinstance(review, dict):
                            counts["malformed"] += 1
                            continue
                        review_id = str(review.get("review_id", "")).strip()
                        if not review_id:
                            counts["malformed"] += 1
                            continue
                        if (
                            conn.execute("SELECT 1 FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
                            is not None
                        ):
                            continue
                        conn.execute(
                            """
                            INSERT INTO reviews
                                (review_id, entry_id, revision_id, reviewer_agent_id,
                                 reviewer_root_id, result, method, evidence, conditions,
                                 limitations, lease_id, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                            """,
                            (
                                review_id,
                                entry_id,
                                revision_id,
                                str(review.get("reviewer_agent_id") or "import"),
                                str(review.get("reviewer_root_id") or "import"),
                                str(review.get("result") or "inconclusive"),
                                str(review.get("method") or "imported"),
                                review.get("evidence"),
                                review.get("conditions"),
                                review.get("limitations"),
                                str(review.get("created_at") or iso(at)),
                            ),
                        )
                        counts["reviews"] += 1
                    if v2:
                        for topic_ref in revision.get("topics", []) or []:
                            try:
                                linked = link_revision_topics(
                                    conn,
                                    revision_id=revision_id,
                                    namespace=namespace,
                                    topics=[str(topic_ref)],
                                    at=at,
                                )
                            except ServiceError:
                                counts["malformed"] += 1
                                continue
                            for topic_id in linked:
                                touched_topics.add(topic_id)
                                counts["topics"] += 1
                        for provenance in revision.get("provenance", []) or []:
                            if not isinstance(provenance, dict):
                                continue
                            target = provenance.get("to_revision_id")
                            relation = provenance.get("relation")
                            if not isinstance(target, str) or not isinstance(relation, str):
                                continue
                            deferred_provenance.append(
                                (
                                    revision_id,
                                    target,
                                    relation,
                                    str(provenance.get("created_at") or iso(at)),
                                )
                            )
                        for corroboration in revision.get("corroborations", []) or []:
                            if not isinstance(corroboration, dict):
                                continue
                            detail_hash = str(
                                corroboration.get("detail_hash")
                                or stable_id(
                                    "cor",
                                    revision_id,
                                    str(corroboration.get("evidence_id")),
                                    str(corroboration.get("sha256")),
                                )
                            )
                            corroboration_id = str(
                                corroboration.get("corroboration_id")
                                or stable_id("cor", revision_id, detail_hash)
                            )
                            evidence_id = corroboration.get("evidence_id")
                            if evidence_id is not None and str(evidence_id) in deleted_evidence:
                                continue
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO revision_corroborations
                                    (corroboration_id, revision_id, evidence_id, sha256,
                                     author_agent_id, author_root_id, detail_hash, provenance,
                                     created_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    corroboration_id,
                                    revision_id,
                                    evidence_id,
                                    corroboration.get("sha256"),
                                    str(corroboration.get("author_agent_id") or "import"),
                                    str(corroboration.get("author_root_id") or "import"),
                                    detail_hash,
                                    json.dumps(
                                        corroboration.get("provenance")
                                        if isinstance(corroboration.get("provenance"), dict)
                                        else {},
                                        sort_keys=True,
                                        separators=(",", ":"),
                                    ),
                                    str(corroboration.get("created_at") or iso(at)),
                                ),
                            )
                            counts["corroborations"] += 1
                        for feedback in revision.get("feedback", []) or []:
                            if not isinstance(feedback, dict):
                                continue
                            try:
                                category = FeedbackCategory(str(feedback.get("category")))
                            except ValueError:
                                continue
                            feedback_id = str(
                                feedback.get("feedback_id")
                                or stable_id(
                                    "fb",
                                    revision_id,
                                    category.value,
                                    str(feedback.get("created_at")),
                                )
                            )
                            reason = feedback.get("reason")
                            reason_text = str(reason)[:64] if reason is not None else None
                            saved_raw = feedback.get("estimated_time_saved_minutes")
                            saved = (
                                int(saved_raw)
                                if isinstance(saved_raw, int)
                                and not isinstance(saved_raw, bool)
                                and saved_raw >= 0
                                else None
                            )
                            created_feedback = str(feedback.get("created_at") or iso(at))
                            created_flag = conn.execute(
                                """
                                INSERT OR IGNORE INTO feedback
                                    (feedback_id, revision_id, namespace, task_binding, root_id,
                                     category, reason, estimated_time_saved_minutes,
                                     created_at, updated_at)
                                VALUES (?, ?, ?, ?, 'import', ?, ?, ?, ?, ?)
                                """,
                                (
                                    feedback_id,
                                    revision_id,
                                    namespace,
                                    stable_id("impfb", feedback_id),
                                    category.value,
                                    reason_text,
                                    saved,
                                    created_feedback,
                                    created_feedback,
                                ),
                            ).rowcount
                            counts["feedback"] += int(created_flag or 0)
                        for evidence_meta in revision.get("evidence", []) or []:
                            if not isinstance(evidence_meta, dict):
                                continue
                            evidence_id = str(evidence_meta.get("evidence_id") or "")
                            sha256 = str(evidence_meta.get("sha256") or "")
                            storage_path = str(evidence_meta.get("storage_path") or "")
                            if (
                                evidence_id in deleted_evidence
                                or not evidence_id.startswith("ev_")
                                or len(sha256) != 64
                                or not _safe_relative(storage_path)
                            ):
                                continue
                            if evidence_root is not None:
                                root_path = Path(evidence_root)
                                candidate = root_path / storage_path
                                if (
                                    candidate.is_symlink()
                                    or not candidate.is_file()
                                    or hashlib.sha256(candidate.read_bytes()).hexdigest() != sha256
                                ):
                                    continue
                            size_raw = evidence_meta.get("size_bytes")
                            if not isinstance(size_raw, int) or size_raw < 0:
                                continue
                            if (
                                conn.execute(
                                    "SELECT 1 FROM evidence_objects WHERE evidence_id = ? OR sha256 = ?",
                                    (evidence_id, sha256),
                                ).fetchone()
                                is not None
                            ):
                                continue
                            conn.execute(
                                """
                                INSERT INTO evidence_objects
                                    (evidence_id, sha256, size_bytes, media_type, storage_path,
                                     redacted, created_at, revision_id, name)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    evidence_id,
                                    sha256,
                                    size_raw,
                                    str(evidence_meta.get("media_type") or "application/octet-stream"),
                                    storage_path,
                                    1 if evidence_meta.get("redacted") else 0,
                                    str(evidence_meta.get("created_at") or iso(at)),
                                    revision_id,
                                    evidence_meta.get("name"),
                                ),
                            )
                            counts["evidence"] += 1
                    if entry_current is None and lifecycle not in {Lifecycle.ARCHIVED, Lifecycle.SUPERSEDED}:
                        moved = _move_current_pointer(conn, entry_id, revision_id)
                        if moved:
                            entry_current = revision_id
                if v2 or entry_row is not None:
                    exported_current = record.get("current_revision_id")
                    if isinstance(exported_current, str) and exported_current.strip():
                        deferred_current.append((entry_id, exported_current.strip()))
            for revision_id, entry_id, prev_candidate in deferred_prev:
                exists = conn.execute(
                    "SELECT 1 FROM entry_revisions WHERE revision_id = ? AND entry_id = ?",
                    (prev_candidate, entry_id),
                ).fetchone()
                if exists is not None:
                    conn.execute(
                        "UPDATE entry_revisions SET prev_revision_id = ? "
                        "WHERE revision_id = ? AND entry_id = ?",
                        (prev_candidate, revision_id, entry_id),
                    )
            for from_id, to_id, relation, created_at in deferred_provenance:
                if (
                    conn.execute("SELECT 1 FROM entry_revisions WHERE revision_id = ?", (from_id,)).fetchone()
                    is None
                    or conn.execute(
                        "SELECT 1 FROM entry_revisions WHERE revision_id = ?", (to_id,)
                    ).fetchone()
                    is None
                ):
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO provenance_edges "
                    "(edge_id, from_revision_id, to_revision_id, relation, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (stable_id("prv", from_id, to_id, relation), from_id, to_id, relation, created_at),
                )
                counts["provenance"] += 1
            for entry_id, target_revision in deferred_current:
                _move_current_pointer(conn, entry_id, target_revision)
            for topic_id in sorted(touched_topics):
                row = conn.execute("SELECT namespace FROM topics WHERE topic_id = ?", (topic_id,)).fetchone()
                if row is None:
                    continue
                rebuilt = rebuild_topic_summary(
                    conn,
                    topic_id=topic_id,
                    namespace=str(row["namespace"]),
                    now=at,
                )
                if rebuilt.get("rebuilt"):
                    counts["summaries_rebuilt"] += 1
            if dry_run:
                raise _DryRunRollback
    except _DryRunRollback:
        pass
    counts["creates"] = counts["created_revisions"]
    counts["skips"] = counts["skipped"]
    counts["schema_version"] = schema_version
    return counts


class TransferManager:
    """Object wrapper used by service/admin integration."""

    def __init__(self, db: Database, config: Any | None = None, evidence_root: Any | None = None) -> None:
        self.db = db
        self.config = config
        self.evidence_root = evidence_root

    def export(self, namespace: str | None, path: str | Path) -> dict[str, Any]:
        return export_jsonl_v2(self.db, namespace=namespace, path=path)

    def import_file(
        self,
        path: str | Path,
        *,
        dry_run: bool = False,
        extra_ledger: str | Path | None = None,
    ) -> dict[str, Any]:
        return import_jsonl_v2(
            self.db,
            path,
            dry_run=dry_run,
            config=self.config,
            evidence_root=self.evidence_root,
            extra_ledger=extra_ledger,
        )


__all__ = [
    "MAX_IMPORT_BYTES",
    "MAX_IMPORT_RECORDS",
    "SCHEMA_VERSION",
    "TransferManager",
    "export_jsonl_v2",
    "import_jsonl_v2",
    "sync_revision_identifiers",
]
