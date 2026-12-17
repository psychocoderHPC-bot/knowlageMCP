# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Operator diagnostics and admin command helpers that do not require HTTP/MCP."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .db import database_epoch, get_metadata, iso, utcnow
from .evidence import redact_text
from .migrations import MAX_VERSION
from .models import ErrorCode, ServiceError
from .stats import compute_memory_stats

_REASON_MAX = 256


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def _count(conn: sqlite3.Connection, table: str, where: str = "", params: Sequence[Any] = ()) -> int:
    if not _table_exists(conn, table):
        return 0
    suffix = f" WHERE {where}" if where else ""
    try:
        row = conn.execute(f'SELECT COUNT(*) FROM "{table}"{suffix}', tuple(params)).fetchone()
    except sqlite3.DatabaseError:
        return 0
    return int(row[0]) if row is not None else 0


def _service_now(service: Any) -> datetime:
    resolver = getattr(service, "_now", None)
    if callable(resolver):
        try:
            value = resolver()
            if isinstance(value, datetime):
                return value
        except Exception:
            pass
    return utcnow()


def _clean_reason(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        text = "operator requeue"
    text = redact_text(text)
    if len(text) > _REASON_MAX:
        text = text[:_REASON_MAX]
    return text


def validate_identity_profile(config: Any) -> list[str]:
    """Return redacted configuration problems for the identity trust profile."""
    problems: list[str] = []
    identity = getattr(config, "identity", None)
    if identity is None:
        return ["identity configuration is missing"]
    hardened = bool(getattr(identity, "hardened", False))
    provider = str(getattr(identity, "auth_provider", "none") or "none").strip().lower()
    if provider not in {"none", "trusted_transport"}:
        problems.append("identity.auth_provider is not supported")
    if hardened and provider == "none":
        problems.append("identity.auth_provider must be 'trusted_transport' in hardened mode")
    allow_raw = getattr(identity, "allow_anonymous_enrollment", None)
    if hardened and allow_raw is True:
        problems.append("identity.allow_anonymous_enrollment must not be true in hardened mode")
    return problems


def diagnostics(service: Any, *, verify_backup: bool = False) -> dict[str, Any]:
    """Return a redacted operational snapshot without claims, tokens or paths."""
    db = service.db
    config = service.config
    now = _service_now(service)
    conn = db.connect()
    outbox_counts: dict[str, int] = {}
    if _table_exists(conn, "outbox"):
        for state in ("pending", "leased", "done", "failed", "dead"):
            outbox_counts[state] = _count(conn, "outbox", "status = ?", (state,))
        outbox_counts["total"] = _count(conn, "outbox")
    else:
        outbox_counts = {state: 0 for state in ("pending", "leased", "done", "failed", "dead", "total")}
    review_exhausted = _count(conn, "review_jobs", "state = 'exhausted'")
    review_pending = _count(conn, "review_jobs", "state IN ('queued','leased')")
    quarantine = _count(conn, "quarantine_records", "resolved_at IS NULL") + _count(
        conn, "migration_quarantine"
    )
    expired_notes = _count(conn, "task_notes", "expires_at <= ?", (iso(now),))
    ledger_count = _count(conn, "deletion_ledger")
    cursors = (
        _count(conn, "change_cursors") + _count(conn, "watermark_handles") + _count(conn, "page_snapshots")
    )
    epoch = ""
    try:
        epoch = database_epoch(conn)
    except sqlite3.DatabaseError:
        epoch = ""
    grant_generation = "0"
    try:
        grant_generation = get_metadata(conn, "grant_generation", "0") or "0"
    except sqlite3.DatabaseError:
        grant_generation = "0"

    identity_status: dict[str, Any]
    identity = getattr(service, "identity", None)
    status_fn = getattr(identity, "identity_status", None)
    if callable(status_fn):
        try:
            identity_status = dict(status_fn())
        except Exception:
            identity_status = {"hardened": False, "status": "unavailable"}
    else:
        identity_config = config.identity
        provider = str(getattr(identity_config, "auth_provider", "none") or "none")
        identity_status = {
            "hardened": bool(getattr(identity_config, "hardened", False)),
            "auth_provider": provider,
            "provider_supported": provider in {"none", "trusted_transport"},
            "anonymous_enrollment_allowed": bool(identity_config.allow_self_registration),
            "verified_transport_required": bool(getattr(identity_config, "hardened", False)),
        }

    integrations_config = config.integrations
    embedding_provider = str(getattr(integrations_config.embedding, "provider", "none"))
    vector_backend = str(getattr(integrations_config.vector, "backend", "none"))
    reranker_provider = str(getattr(integrations_config.reranker, "provider", "none"))
    external_processing = False
    may_send = getattr(integrations_config, "embedding_may_send", None)
    if callable(may_send):
        try:
            external_processing = bool(may_send("shared"))
        except Exception:
            external_processing = False
    integration_summary = {
        "enabled": bool(integrations_config.enabled),
        "embedding_provider": embedding_provider,
        "vector_backend": vector_backend,
        "reranker_provider": reranker_provider,
        "remote_embeddings_enabled": bool(
            integrations_config.enabled and embedding_provider not in {"none", "hash"}
        ),
        "remote_reranking_enabled": bool(
            integrations_config.enabled and reranker_provider not in {"none", "lexical"}
        ),
        "remote_extraction_enabled": False,
        "external_processing_permitted": external_processing,
    }

    backup_dir = Path(config.storage.backup_dir)
    latest_snapshot: str | None = None
    latest_created_at: str | None = None
    latest_manifest_version: int | None = None
    backup_verified: bool | None = None
    try:
        if backup_dir.is_dir() and not backup_dir.is_symlink():
            candidates = sorted(
                (
                    path
                    for path in backup_dir.iterdir()
                    if not path.is_symlink() and path.is_dir() and path.name.startswith("snapshot-")
                ),
                key=lambda item: item.name,
                reverse=True,
            )
            if candidates:
                latest = candidates[0]
                latest_snapshot = latest.name
                manifest_file = latest / "manifest.json"
                if manifest_file.is_file() and not manifest_file.is_symlink():
                    try:
                        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        manifest = {}
                    if isinstance(manifest, dict):
                        latest_created_at = manifest.get("created_at")
                        version = manifest.get("manifest_version", 1)
                        latest_manifest_version = int(version) if isinstance(version, int) else None
                if verify_backup and latest.is_dir():
                    verifier = getattr(service, "backup", None)
                    if verifier is not None and hasattr(verifier, "verify"):
                        checked = verifier.verify(latest)
                        backup_verified = bool(checked.get("ok"))
    except OSError:
        latest_snapshot = None

    disk_free_bytes: int | None = None
    disk_free_fraction: float | None = None
    try:
        usage = shutil.disk_usage(Path(db.path).parent)
        disk_free_bytes = int(usage.free)
        disk_free_fraction = float(usage.free / usage.total) if usage.total else None
    except OSError:
        pass

    socket_path = Path(config.storage.runtime_socket)
    socket_ok = False
    socket_mode: str | None = None
    try:
        socket_status = socket_path.stat()
        socket_mode = f"{stat.S_IMODE(socket_status.st_mode):04o}"
        socket_ok = bool(
            stat.S_ISSOCK(socket_status.st_mode)
            and socket_status.st_uid == os.geteuid()
            and socket_mode == "0600"
        )
    except OSError:
        socket_ok = False

    schema_actual = db.schema_version()
    return {
        "version": __version__,
        "generated_at": iso(now),
        "redacted": True,
        "schema_version": schema_actual,
        "schema_version_target": MAX_VERSION,
        "schema_up_to_date": schema_actual == MAX_VERSION,
        "migration_quarantine": quarantine,
        "quarantine_records": quarantine,
        "outbox": outbox_counts,
        "jobs": {
            "outbox_pending": outbox_counts.get("pending", 0),
            "outbox_leased": outbox_counts.get("leased", 0),
            "outbox_failed": outbox_counts.get("failed", 0),
            "outbox_dead": outbox_counts.get("dead", 0),
            "review_pending": review_pending,
            "review_exhausted": review_exhausted,
        },
        "exhausted_review_jobs": review_exhausted,
        "expired_task_notes": expired_notes,
        "deletion_ledger_entries": ledger_count,
        "open_cursors": cursors,
        "db_epoch": epoch,
        "grant_generation": grant_generation,
        "hardened_identity": identity_status,
        "identity": identity_status,
        "integrations": integration_summary,
        "backup": {
            "configured": bool(getattr(config.storage, "backup_dir", None)),
            "offhost_configured": bool(getattr(config.storage, "offhost_backup_dir", None)),
            "latest_snapshot": latest_snapshot,
            "latest_created_at": latest_created_at,
            "manifest_version": latest_manifest_version,
            "verified": backup_verified,
            "verify_requested": bool(verify_backup),
        },
        "disk": {
            "free_bytes": disk_free_bytes,
            "free_fraction": disk_free_fraction,
        },
        "admin_socket": {
            "present": socket_mode is not None,
            "mode": socket_mode,
            "ok": socket_ok,
        },
        "external_processing": {
            "embeddings": integration_summary["remote_embeddings_enabled"],
            "reranking": integration_summary["remote_reranking_enabled"],
            "extraction": False,
            "namespace_permission_required": True,
        },
    }


def _parse_days(arguments: Mapping[str, Any]) -> int:
    raw = arguments.get("days", 30)
    if isinstance(raw, bool):
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "days must be an integer")
    try:
        days = int(raw)
    except (TypeError, ValueError) as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "days must be an integer") from exc
    if days < 1 or days > 365:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "days must be between 1 and 365")
    return days


def _parse_namespaces(service: Any, arguments: Mapping[str, Any]) -> list[str] | None:
    raw = arguments.get("namespaces", arguments.get("namespace"))
    if raw is None:
        return None
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(item) for item in raw]
    else:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "namespaces must be a list of names")
    cleaned = [item.strip() for item in values if item.strip()]
    if not cleaned:
        return None
    unique = list(dict.fromkeys(cleaned))
    for name in unique:
        if len(name.encode("utf-8")) > 128 or any(ord(char) < 32 for char in name):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid namespace name")
    conn = service.db.connect()
    existing = {str(row["name"]) for row in conn.execute("SELECT name FROM namespaces").fetchall()}
    missing = [name for name in unique if name not in existing]
    if missing:
        raise ServiceError(
            ErrorCode.NOT_FOUND,
            "requested namespace does not exist",
            details={"missing": missing[:8]},
        )
    return unique


def admin_knowledge_stats(service: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Admin command ``knowledge.stats``: read-only aggregate statistics."""
    arguments = dict(arguments or {})
    days = _parse_days(arguments)
    namespaces = _parse_namespaces(service, arguments)
    limits = service.config.limits
    min_group_raw = getattr(limits, "effective_vote_min_group", 5)
    try:
        min_group = int(min_group_raw)
    except (TypeError, ValueError):
        min_group = 5
    if min_group < 1:
        min_group = 5
    return compute_memory_stats(
        service.db,
        days=days,
        namespaces=namespaces,
        now=_service_now(service),
        min_group=min_group,
    )


def admin_review_requeue(service: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Admin command ``review.requeue``: audited requeue with reset attempts."""
    arguments = dict(arguments or {})
    job_id = arguments.get("job_id") or arguments.get("job") or arguments.get("id")
    if not job_id:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "job_id is required")
    job_id_text = str(job_id).strip()
    if not job_id_text:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "job_id is required")
    reason = _clean_reason(arguments.get("reason"))
    review = getattr(service, "review", None)
    requeue = getattr(review, "requeue_job", None)
    if callable(requeue):
        result = requeue(job_id_text, reason)
        if isinstance(result, dict):
            return {**result, "requeued": True, "reason": reason}
    now = _service_now(service)
    with service.db.transaction() as conn:
        row = conn.execute(
            "SELECT job_id, state, attempts FROM review_jobs WHERE job_id = ?", (job_id_text,)
        ).fetchone()
        if row is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "review job not found")
        previous_state = str(row["state"])
        previous_attempts = int(row["attempts"])
        conn.execute(
            "UPDATE review_jobs SET state = 'queued', attempts = 0, lease_owner = NULL, "
            "lease_id = NULL, lease_expires_at = NULL WHERE job_id = ?",
            (job_id_text,),
        )
        conn.execute(
            "INSERT INTO audit_events (ts, actor_agent_id, action, object_type, object_id, details) "
            "VALUES (?, NULL, 'review.requeue', 'review_job', ?, ?)",
            (
                iso(now),
                job_id_text,
                json.dumps(
                    {
                        "reason": reason,
                        "previous_state": previous_state,
                        "previous_attempts": previous_attempts,
                    },
                    sort_keys=True,
                ),
            ),
        )
    return {
        "requeued": True,
        "job_id": job_id_text,
        "state": "queued",
        "attempts": 0,
        "previous_state": previous_state,
        "previous_attempts": previous_attempts,
        "reason": reason,
    }


_EVIDENCE_RANK = {
    "unverified": 0,
    "source_checked": 1,
    "reproduced": 2,
    "operator_confirmed": 3,
}
_EVIDENCE_LABEL = {value: key for key, value in _EVIDENCE_RANK.items()}


def _short_statement(claim: str, limit: int = 240) -> str:
    collapsed = " ".join(str(claim).split())
    if not collapsed:
        return "empty claim"
    sentence_end = re.search(r"[.!?](?:\s|$)", collapsed)
    if sentence_end is not None:
        collapsed = collapsed[: sentence_end.end()].strip()
    encoded = collapsed.encode("utf-8")
    if len(encoded) <= limit:
        return collapsed
    cut = encoded[:limit].decode("utf-8", errors="ignore").rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "…"


def rebuild_topic_summary(
    conn: sqlite3.Connection,
    *,
    topic_id: str,
    namespace: str,
    now: datetime,
    expected_generation: int | None = None,
) -> dict[str, Any]:
    """Fallback deterministic summary rebuild used when TopicManager is absent.

    Short complete statements come only from published linked revisions; every
    line carries exact source revision IDs. A compare-and-swap on the current
    summary generation prevents a delayed worker publishing a stale generation.
    """
    topic = conn.execute(
        "SELECT topic_id, namespace, slug FROM topics WHERE topic_id = ?", (topic_id,)
    ).fetchone()
    if topic is None:
        raise ServiceError(ErrorCode.NOT_FOUND, "topic not found")
    if str(topic["namespace"]) != namespace:
        raise ServiceError(ErrorCode.FORBIDDEN, "topic namespace mismatch")
    generation_row = conn.execute(
        "SELECT COALESCE(MAX(generation), -1) AS generation FROM summary_lines WHERE topic_id = ?",
        (topic_id,),
    ).fetchone()
    current_generation = -1 if generation_row is None else int(generation_row["generation"])
    if expected_generation is not None and int(expected_generation) != current_generation:
        return {
            "rebuilt": False,
            "reason": "stale_generation",
            "topic_id": topic_id,
            "generation": current_generation,
            "lines": 0,
        }
    rows = conn.execute(
        "SELECT r.revision_id, r.claim, r.scope, r.conditions, r.evidence_class, r.valid_until, "
        "e.namespace FROM revision_topics rt "
        "JOIN entry_revisions r ON r.revision_id = rt.revision_id "
        "JOIN entries e ON e.entry_id = r.entry_id "
        "WHERE rt.topic_id = ? AND e.namespace = ? AND r.lifecycle = 'published' "
        "ORDER BY r.revision_id",
        (topic_id, namespace),
    ).fetchall()
    live_rows: list[sqlite3.Row] = []
    for row in rows:
        revision_id = str(row["revision_id"])
        valid_until = row["valid_until"]
        if valid_until is not None:
            from .db import parse_iso

            try:
                if parse_iso(str(valid_until)) <= now:
                    continue
            except ValueError:
                continue
        deleted = conn.execute(
            "SELECT 1 FROM deletion_ledger WHERE object_type = 'revision' AND object_id = ?",
            (revision_id,),
        ).fetchone()
        if deleted is not None:
            continue
        live_rows.append(row)
    conn.execute(
        "UPDATE summary_lines SET status = 'invalidated', updated_at = ? "
        "WHERE topic_id = ? AND status IN ('current', 'ready')",
        (iso(now), topic_id),
    )
    new_generation = current_generation + 1
    from .knowledge import stable_id

    line_count = 0
    for ordinal, row in enumerate(live_rows):
        revision_id = str(row["revision_id"])
        line_id = stable_id("sml", topic_id, str(new_generation), str(ordinal), revision_id)
        evidence_class = str(row["evidence_class"])
        rank = _EVIDENCE_RANK.get(evidence_class, 0)
        scope_text = str(row["scope"] or "{}")
        try:
            scope_obj = json.loads(scope_text)
            if not isinstance(scope_obj, dict):
                scope_obj = {}
        except ValueError:
            scope_obj = {}
        scope_json = json.dumps(scope_obj, sort_keys=True, separators=(",", ":"))
        statement = _short_statement(str(row["claim"]))
        conn.execute(
            """
            INSERT INTO summary_lines
                (line_id, topic_id, namespace, generation, source_generation, statement,
                 ordinal, scope, conditions, weakest_evidence_class, lifetime_until, status,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'current', ?, ?)
            """,
            (
                line_id,
                topic_id,
                namespace,
                new_generation,
                current_generation,
                statement,
                ordinal,
                scope_json,
                row["conditions"],
                _EVIDENCE_LABEL.get(rank, "unverified"),
                row["valid_until"],
                iso(now),
                iso(now),
            ),
        )
        conn.execute(
            "INSERT OR IGNORE INTO summary_sources (line_id, revision_id) VALUES (?, ?)",
            (line_id, revision_id),
        )
        line_count += 1
    conn.execute("UPDATE topics SET updated_at = ? WHERE topic_id = ?", (iso(now), topic_id))
    return {
        "rebuilt": True,
        "topic_id": topic_id,
        "namespace": namespace,
        "generation": new_generation,
        "lines": line_count,
    }


def admin_topic_rebuild(service: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Admin command ``topic.rebuild`` delegate."""
    arguments = dict(arguments or {})
    topic_id = arguments.get("topic_id") or arguments.get("topic")
    namespace = arguments.get("namespace")
    if not topic_id:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "topic_id is required")
    topic_id_text = str(topic_id).strip()
    now = _service_now(service)
    with service.db.transaction() as conn:
        identity = conn.execute(
            "SELECT namespace FROM topics WHERE topic_id = ?", (topic_id_text,)
        ).fetchone()
        if identity is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "topic not found")
        resolved_namespace = str(namespace).strip() if namespace else str(identity["namespace"])
        expected = arguments.get("expected_generation")
        expected_int = None if expected is None else int(expected)
    topics = getattr(service, "topics", None)
    rebuild = getattr(topics, "rebuild_topic", None)
    if callable(rebuild):
        rebuild_kwargs: dict[str, Any] = {
            "worker_owner": str(arguments.get("worker_owner") or "admin"),
        }
        if expected_int is not None:
            # The fallback helper numbers the first generation 0; Phase E's
            # manager numbers it 1. Translate at this adapter boundary only.
            rebuild_kwargs["expected_generation"] = expected_int + 1
        try:
            result = rebuild(
                topic_id_text,
                resolved_namespace,
                **rebuild_kwargs,
            )
        except ServiceError as exc:
            if exc.code is ErrorCode.STALE_SNAPSHOT:
                details = exc.details or {}
                current = details.get("current_generation")
                generation = int(current) - 1 if isinstance(current, int) else None
                return {
                    "rebuilt": False,
                    "reason": "stale_generation",
                    "topic_id": topic_id_text,
                    "namespace": resolved_namespace,
                    "generation": max(0, generation) if generation is not None else None,
                    "lines": 0,
                }
            raise
        if isinstance(result, dict):
            normalized = dict(result)
            normalized.setdefault("rebuilt", True)
            generation = normalized.get("generation")
            if isinstance(generation, int):
                normalized["generation"] = max(0, generation - 1)
            return normalized
    with service.db.transaction() as conn:
        return rebuild_topic_summary(
            conn,
            topic_id=topic_id_text,
            namespace=resolved_namespace,
            now=now,
            expected_generation=expected_int,
        )


def admin_backup_restore(service: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Admin command ``backup.restore`` with an optional merged ledger path."""
    arguments = dict(arguments or {})
    snapshot = arguments.get("path") or arguments.get("snapshot")
    destination = arguments.get("destination")
    if not snapshot or not destination:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "path and destination are required")
    ledger = arguments.get("ledger") or arguments.get("extra_ledger")
    backup = getattr(service, "backup", None)
    restore = getattr(backup, "restore", None)
    if callable(restore):
        result = restore(
            str(snapshot),
            str(destination),
            extra_ledger=str(ledger) if ledger else None,
        )
        if isinstance(result, dict):
            return result
        return {"restored": bool(result)}
    raise ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "backup restore is unavailable")


__all__ = [
    "admin_backup_restore",
    "admin_knowledge_stats",
    "admin_review_requeue",
    "admin_topic_rebuild",
    "diagnostics",
    "rebuild_topic_summary",
    "validate_identity_profile",
]
