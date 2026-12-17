# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Online SQLite snapshots with versioned manifests, verification, and ledger-safe restore.

Manifest version 2 records the schema and protocol versions, database and
evidence checksums, the independently retained deletion ledger, the database
epoch and the grant generation. Restore validates every checksum first, copies
into an isolated temporary directory, reapplies the merged deletion ledger
(manifest + live + extra independently retained ledger) across all persistence
v2 tables before serving, rotates the database epoch and grant generation, and
revokes sessions, leases, cursors and derived index state. Backups live on the
configured storage; optional off-host copies happen only to a configured local
path and never over a network.

Backup expiry and replay limitations: retention pruning can remove old
snapshots, and a snapshot only covers writes acknowledged before it was taken.
A restore must be paired with the latest independently retained deletion ledger
because a snapshot taken before a forget still contains the forgotten rows.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from . import PROTOCOL_VERSION, __version__
from .config import Config
from .db import (
    Database,
    DatabaseLockedError,
    database_epoch,
    get_metadata,
    iso,
    lock_file,
    rotate_database_epoch,
    set_metadata,
)
from .evidence import EvidenceStore
from .models import ErrorCode, ServiceError
from .policy import now_from

_MANIFEST_NAME = "manifest.json"
_DB_NAME = "knowledge.sqlite3"
_EVIDENCE_DIR = "evidence"
#: Current manifest schema version. Version 1 manifests without the field are
#: still verified read-only for compatibility.
MANIFEST_VERSION = 2
#: Snapshot directory prefix and the compact UTC timestamp in its name.
_SNAPSHOT_PREFIX = "snapshot-"
_SNAPSHOT_TIMESTAMP = re.compile(
    r"^snapshot-(\d{8}T\d{6}|\d{4}-\d{2}-\d{2}T\d{2}[:\-]\d{2}[:\-]\d{2}(?:\.\d+)?Z?)-",
    re.ASCII,
)
_MAX_LEDGER_BYTES = 32 * 1024 * 1024
_EVIDENCE_ID_RE = re.compile(r"^ev_([0-9a-f]{64})$")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _storage_error(exc: OSError) -> ServiceError:
    """Map filesystem failures to structured, redacted storage errors."""
    if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
        return ServiceError(ErrorCode.STORAGE_FULL, "backup storage is full")
    if exc.errno in {errno.EROFS, errno.EACCES, errno.EPERM}:
        return ServiceError(ErrorCode.STORAGE_FULL, "backup storage is read-only")
    return ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "backup storage is unavailable")


def _safe_relative(value: str) -> bool:
    if not value:
        return False
    candidate = Path(value)
    if candidate.is_absolute():
        return False
    return ".." not in candidate.parts


def _normalize_ledger_row(row: Mapping[str, Any]) -> dict[str, str] | None:
    object_type = row.get("object_type")
    object_id = row.get("object_id")
    deleted_at = row.get("deleted_at")
    if not isinstance(object_type, str) or not object_type.strip():
        return None
    if not isinstance(object_id, str) or not object_id.strip():
        return None
    if not isinstance(deleted_at, str) or not deleted_at.strip():
        return None
    reason_raw = row.get("reason")
    reason = None if reason_raw is None else str(reason_raw)
    if len(object_type) > 64 or len(object_id) > 256 or len(deleted_at) > 64:
        return None
    if reason is not None and len(reason) > 256:
        reason = reason[:256]
    return {
        "object_type": object_type.strip(),
        "object_id": object_id.strip(),
        "deleted_at": deleted_at.strip(),
        "reason": reason or "",
    }


def read_deletion_ledger(path: str | Path) -> list[dict[str, str]]:
    """Read a deletion ledger JSONL or JSON-array file safely."""
    ledger_path = Path(path)
    if ledger_path.is_symlink() or not ledger_path.is_file():
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger is missing or not a regular file")
    try:
        if ledger_path.stat().st_size > _MAX_LEDGER_BYTES:
            raise ServiceError(ErrorCode.BUDGET_EXCEEDED, "deletion ledger exceeds the 32 MiB bound")
        text = ledger_path.read_text(encoding="utf-8")
    except ServiceError:
        raise
    except OSError as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger could not be read") from exc
    stripped = text.strip()
    if not stripped:
        return []
    parsed_rows: list[Any]
    if stripped.startswith("["):
        try:
            decoded = json.loads(stripped)
        except ValueError as exc:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger is not valid JSON") from exc
        if not isinstance(decoded, list):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger must be a JSON array")
        parsed_rows = decoded
    else:
        parsed_rows = []
        for line in text.splitlines():
            candidate = line.strip()
            if not candidate:
                continue
            try:
                decoded = json.loads(candidate)
            except ValueError as exc:
                raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger is not valid JSONL") from exc
            if not isinstance(decoded, dict):
                raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger rows must be objects")
            parsed_rows.append(decoded)
    rows: list[dict[str, str]] = []
    for item in parsed_rows:
        if not isinstance(item, Mapping):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger rows must be objects")
        normalized = _normalize_ledger_row(item)
        if normalized is None:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "deletion ledger row is malformed")
        rows.append(normalized)
    return rows


def _merge_ledger_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    merged: dict[tuple[str, str], dict[str, str]] = {}
    for raw in rows:
        normalized = _normalize_ledger_row(raw)
        if normalized is None:
            continue
        key = (normalized["object_type"], normalized["object_id"])
        existing = merged.get(key)
        if existing is None or normalized["deleted_at"] >= existing["deleted_at"]:
            merged[key] = normalized
    return sorted(
        merged.values(),
        key=lambda item: (item["deleted_at"], item["object_type"], item["object_id"]),
    )


def _table_names(conn: sqlite3.Connection) -> set[str]:
    try:
        return {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
    except sqlite3.DatabaseError:
        return set()


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    except sqlite3.DatabaseError:
        return set()


def _unlink_evidence_file(evidence_root: Path, storage_path: str, evidence_id: str) -> bool:
    candidates: list[Path] = []
    if storage_path and _safe_relative(storage_path):
        candidates.append(evidence_root / storage_path)
    match = _EVIDENCE_ID_RE.match(evidence_id)
    if match is not None:
        sha = match.group(1)
        candidates.append(evidence_root / sha[:2] / sha[2:4] / sha)
    root = evidence_root.resolve()
    removed = False
    for candidate in candidates:
        try:
            if candidate.is_dir():
                continue
            parent = candidate.parent
            if parent.exists() and not parent.resolve().is_relative_to(root):
                continue
            # Unlinking a symlink removes the link, never the target.
            if candidate.exists() or candidate.is_symlink():
                candidate.unlink()
                removed = True
                break
        except OSError:
            continue
    return removed


def _purge_revisions(
    conn: sqlite3.Connection,
    *,
    revision_ids: Sequence[str],
    entry_ids: Sequence[str],
    evidence_root: Path,
    tables: set[str],
    counts: dict[str, int],
    ledger_additions: list[dict[str, str]],
    at: datetime,
) -> bool:
    revisions = list(dict.fromkeys(str(item) for item in revision_ids if item))
    entries = list(dict.fromkeys(str(item) for item in entry_ids if item))
    namespaces: dict[str, str] = {}
    revision_entries: dict[str, str] = {}
    for entry_id in entries:
        row = conn.execute("SELECT namespace FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
        if row is not None:
            namespaces[entry_id] = str(row["namespace"])
    for revision_id in revisions:
        row = conn.execute(
            "SELECT e.entry_id, e.namespace FROM entry_revisions r "
            "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
            (revision_id,),
        ).fetchone()
        if row is not None:
            revision_entries[revision_id] = str(row["entry_id"])
            namespaces[str(row["entry_id"])] = str(row["namespace"])
    # Collect and purge evidence bound to the forgotten revisions before the
    # ON DELETE SET NULL foreign key detaches it.
    if revisions and "evidence_objects" in tables:
        placeholders = ",".join("?" for _ in revisions)
        evidence_rows = conn.execute(
            f"SELECT evidence_id, storage_path FROM evidence_objects WHERE revision_id IN ({placeholders})",
            tuple(revisions),
        ).fetchall()
        for evidence_row in evidence_rows:
            evidence_id = str(evidence_row["evidence_id"])
            storage_path = str(evidence_row["storage_path"])
            _unlink_evidence_file(evidence_root, storage_path, evidence_id)
            conn.execute("DELETE FROM evidence_objects WHERE evidence_id = ?", (evidence_id,))
            counts["evidence"] = counts.get("evidence", 0) + 1
            ledger_additions.append(
                {
                    "object_type": "evidence",
                    "object_id": evidence_id,
                    "deleted_at": iso(at),
                    "reason": "forget",
                }
            )
    if revisions:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(f"DELETE FROM entry_fts WHERE revision_id IN ({placeholders})", tuple(revisions))
        if "entry_identifiers" in tables:
            conn.execute(
                f"DELETE FROM entry_identifiers WHERE revision_id IN ({placeholders})",
                tuple(revisions),
            )
    if entries:
        placeholders = ",".join("?" for _ in entries)
        conn.execute(f"DELETE FROM entry_fts WHERE entry_id IN ({placeholders})", tuple(entries))
        if "entry_identifiers" in tables:
            conn.execute(
                f"DELETE FROM entry_identifiers WHERE entry_id IN ({placeholders})",
                tuple(entries),
            )
    if revisions and "summary_sources" in tables:
        placeholders = ",".join("?" for _ in revisions)
        line_ids = [
            str(row["line_id"])
            for row in conn.execute(
                f"SELECT DISTINCT line_id FROM summary_sources WHERE revision_id IN ({placeholders})",
                tuple(revisions),
            ).fetchall()
        ]
        if line_ids and "summary_lines" in tables:
            line_placeholders = ",".join("?" for _ in line_ids)
            counts["summaries"] = counts.get("summaries", 0) + int(
                conn.execute(
                    f"DELETE FROM summary_lines WHERE line_id IN ({line_placeholders})",
                    tuple(line_ids),
                ).rowcount
                or 0
            )
    # Content-free rows and derived caches tied to the revisions.
    if revisions and "feedback" in tables:
        placeholders = ",".join("?" for _ in revisions)
        counts["feedback"] = counts.get("feedback", 0) + int(
            conn.execute(
                f"DELETE FROM feedback WHERE revision_id IN ({placeholders})", tuple(revisions)
            ).rowcount
            or 0
        )
    if revisions and "outbox" in tables:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(f"DELETE FROM outbox WHERE revision_id IN ({placeholders})", tuple(revisions))
    if revisions and "revision_corroborations" in tables:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(
            f"DELETE FROM revision_corroborations WHERE revision_id IN ({placeholders})",
            tuple(revisions),
        )
    if revisions and "revision_topics" in tables:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(f"DELETE FROM revision_topics WHERE revision_id IN ({placeholders})", tuple(revisions))
    if revisions and "discovery" in tables:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(f"DELETE FROM discovery WHERE revision_id IN ({placeholders})", tuple(revisions))
    if revisions and "revision_policy" in tables:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(f"DELETE FROM revision_policy WHERE revision_id IN ({placeholders})", tuple(revisions))
    if revisions and "entry_index_state" in tables:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(f"DELETE FROM entry_index_state WHERE revision_id IN ({placeholders})", tuple(revisions))
    if revisions and "task_outcomes" in tables:
        placeholders = ",".join("?" for _ in revisions)
        counts["task_outcomes"] = counts.get("task_outcomes", 0) + int(
            conn.execute(
                f"DELETE FROM task_outcomes WHERE EXISTS "
                f"(SELECT 1 FROM json_each(task_outcomes.revision_ids) WHERE value IN ({placeholders}))",
                tuple(revisions),
            ).rowcount
            or 0
        )
    entry_filter = entries
    if revisions:
        placeholders = ",".join("?" for _ in revisions)
        extra_entries = [
            str(row["entry_id"])
            for row in conn.execute(
                f"SELECT DISTINCT entry_id FROM entry_revisions WHERE revision_id IN ({placeholders})",
                tuple(revisions),
            ).fetchall()
        ]
        entry_filter = list(dict.fromkeys([*entry_filter, *extra_entries]))
    # Review and provenance rows cascade, but delete explicitly so a restore
    # works even if a caller opens the restored file without foreign keys on.
    if revisions:
        placeholders = ",".join("?" for _ in revisions)
        if "reviews" in tables:
            conn.execute(f"DELETE FROM reviews WHERE revision_id IN ({placeholders})", tuple(revisions))
        if "review_jobs" in tables:
            conn.execute(f"DELETE FROM review_jobs WHERE revision_id IN ({placeholders})", tuple(revisions))
        if "extraction_proposals" in tables:
            conn.execute(
                f"DELETE FROM extraction_proposals WHERE revision_id IN ({placeholders})",
                tuple(revisions),
            )
        if "provenance_edges" in tables:
            conn.execute(
                f"DELETE FROM provenance_edges WHERE from_revision_id IN ({placeholders}) "
                f"OR to_revision_id IN ({placeholders})",
                (*revisions, *revisions),
            )
        if "sources" in tables:
            conn.execute(f"DELETE FROM sources WHERE revision_id IN ({placeholders})", tuple(revisions))
    if entry_filter:
        placeholders = ",".join("?" for _ in entry_filter)
        if "reviews" in tables:
            conn.execute(f"DELETE FROM reviews WHERE entry_id IN ({placeholders})", tuple(entry_filter))
        if "review_jobs" in tables:
            conn.execute(f"DELETE FROM review_jobs WHERE entry_id IN ({placeholders})", tuple(entry_filter))
        if "extraction_proposals" in tables:
            conn.execute(
                f"DELETE FROM extraction_proposals WHERE entry_id IN ({placeholders})",
                tuple(entry_filter),
            )
    if "change_events" in tables:
        deleted_events = 0
        if revisions:
            placeholders = ",".join("?" for _ in revisions)
            deleted_events += int(
                conn.execute(
                    f"DELETE FROM change_events WHERE revision_id IN ({placeholders})", tuple(revisions)
                ).rowcount
                or 0
            )
        if entry_filter:
            placeholders = ",".join("?" for _ in entry_filter)
            deleted_events += int(
                conn.execute(
                    f"DELETE FROM change_events WHERE entry_id IN ({placeholders})",
                    tuple(entry_filter),
                ).rowcount
                or 0
            )
        counts["change_events"] = counts.get("change_events", 0) + deleted_events
        for entry_id, namespace in namespaces.items():
            entry_revisions = [
                revision_id for revision_id in revisions if revision_entries.get(revision_id) == entry_id
            ]
            if entry_revisions:
                for revision_id in entry_revisions:
                    conn.execute(
                        "INSERT INTO change_events "
                        "(namespace, entry_id, revision_id, action, committed_at) "
                        "VALUES (?, ?, ?, 'removed', ?)",
                        (namespace, entry_id, revision_id, iso(at)),
                    )
            else:
                conn.execute(
                    "INSERT INTO change_events "
                    "(namespace, entry_id, revision_id, action, committed_at) "
                    "VALUES (?, ?, NULL, 'removed', ?)",
                    (namespace, entry_id, iso(at)),
                )
    # Idempotency responses are a cache of purged content and IDs.
    if "idempotency_records" in tables:
        patterns: list[str] = [f"%{entry_id}%" for entry_id in entry_filter]
        patterns.extend(f"%{revision_id}%" for revision_id in revisions)
        cols = _columns(conn, "idempotency_records")
        for pattern in patterns:
            if "request_hash" in cols:
                if "invalidated_at" in cols:
                    counts["idempotency_invalidated"] = counts.get("idempotency_invalidated", 0) + int(
                        conn.execute(
                            "UPDATE idempotency_records SET response = '{}', invalidated_at = ? "
                            "WHERE response LIKE ? AND request_hash IS NOT NULL "
                            "AND invalidated_at IS NULL",
                            (iso(at), pattern),
                        ).rowcount
                        or 0
                    )
                conn.execute(
                    "DELETE FROM idempotency_records WHERE response LIKE ? AND request_hash IS NULL",
                    (pattern,),
                )
            else:
                conn.execute("DELETE FROM idempotency_records WHERE response LIKE ?", (pattern,))
    if revisions:
        placeholders = ",".join("?" for _ in revisions)
        conn.execute(
            f"UPDATE entry_revisions SET prev_revision_id = NULL WHERE prev_revision_id IN ({placeholders})",
            tuple(revisions),
        )
        conn.execute(
            f"UPDATE entry_revisions SET prev_revision_id = NULL WHERE revision_id IN ({placeholders})",
            tuple(revisions),
        )
        conn.execute(
            f"UPDATE entries SET current_revision_id = NULL WHERE current_revision_id IN ({placeholders})",
            tuple(revisions),
        )
        counts["revisions"] = counts.get("revisions", 0) + int(
            conn.execute(
                f"DELETE FROM entry_revisions WHERE revision_id IN ({placeholders})", tuple(revisions)
            ).rowcount
            or 0
        )
    if entries:
        placeholders = ",".join("?" for _ in entries)
        conn.execute(
            f"UPDATE entry_revisions SET prev_revision_id = NULL WHERE entry_id IN ({placeholders})",
            tuple(entries),
        )
        conn.execute(
            f"DELETE FROM entry_revisions WHERE entry_id IN ({placeholders})",
            tuple(entries),
        )
        counts["entries"] = counts.get("entries", 0) + int(
            conn.execute(f"DELETE FROM entries WHERE entry_id IN ({placeholders})", tuple(entries)).rowcount
            or 0
        )
    return bool(revisions or entries)


def _revision_entry(conn: sqlite3.Connection, revision_id: str) -> str | None:
    row = conn.execute(
        "SELECT entry_id FROM entry_revisions WHERE revision_id = ?", (revision_id,)
    ).fetchone()
    return None if row is None else str(row["entry_id"])


def apply_deletion_ledger(
    conn: sqlite3.Connection,
    ledger: Sequence[Mapping[str, Any]],
    evidence_root: str | Path,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Apply a merged content-free deletion ledger to a restored database.

    The caller owns the transaction and should enable ``PRAGMA foreign_keys``.
    Forgotten rows are purged from canonical knowledge, FTS, discovery,
    revision policy, reviews, summaries, feedback, outbox, change events,
    task outcomes, idempotency responses, vector/index state and evidence
    files. Only content-free deletion-ledger tombstones and IDs-only removal
    events remain.
    """
    at = now or datetime.now(UTC)
    root = Path(evidence_root)
    merged = _merge_ledger_rows(ledger)
    counts: dict[str, int] = {
        "entries": 0,
        "revisions": 0,
        "evidence": 0,
        "summaries": 0,
        "feedback": 0,
        "change_events": 0,
        "task_outcomes": 0,
        "task_notes": 0,
        "idempotency_invalidated": 0,
    }
    tables = _table_names(conn)
    ledger_additions: list[dict[str, str]] = []
    for row in merged:
        object_type = row["object_type"]
        object_id = row["object_id"]
        deleted_at = row["deleted_at"]
        reason = row["reason"]
        if object_type == "entry" and "entries" in tables:
            revision_ids = [
                str(item["revision_id"])
                for item in conn.execute(
                    "SELECT revision_id FROM entry_revisions WHERE entry_id = ?", (object_id,)
                ).fetchall()
            ]
            _purge_revisions(
                conn,
                revision_ids=revision_ids,
                entry_ids=[object_id],
                evidence_root=root,
                tables=tables,
                counts=counts,
                ledger_additions=ledger_additions,
                at=at,
            )
            for revision_id in revision_ids:
                ledger_additions.append(
                    {
                        "object_type": "revision",
                        "object_id": revision_id,
                        "deleted_at": deleted_at,
                        "reason": reason or "forget",
                    }
                )
        elif object_type == "revision" and "entry_revisions" in tables:
            _purge_revisions(
                conn,
                revision_ids=[object_id],
                entry_ids=[],
                evidence_root=root,
                tables=tables,
                counts=counts,
                ledger_additions=ledger_additions,
                at=at,
            )
        elif object_type == "evidence" and "evidence_objects" in tables:
            found = conn.execute(
                "SELECT storage_path FROM evidence_objects WHERE evidence_id = ?", (object_id,)
            ).fetchone()
            storage_path = "" if found is None else str(found["storage_path"])
            _unlink_evidence_file(root, storage_path, object_id)
            if found is not None:
                conn.execute("DELETE FROM evidence_objects WHERE evidence_id = ?", (object_id,))
                counts["evidence"] = counts.get("evidence", 0) + 1
        elif object_type == "task_note" and "task_notes" in tables:
            counts["task_notes"] = counts.get("task_notes", 0) + int(
                conn.execute("DELETE FROM task_notes WHERE note_id = ?", (object_id,)).rowcount or 0
            )
        ledger_additions.append(
            {
                "object_type": object_type,
                "object_id": object_id,
                "deleted_at": deleted_at,
                "reason": reason,
            }
        )
    if "deletion_ledger" in tables:
        for addition in _merge_ledger_rows([*merged, *ledger_additions]):
            conn.execute(
                "INSERT INTO deletion_ledger (object_type, object_id, deleted_at, reason) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(object_type, object_id) DO UPDATE SET "
                "deleted_at = excluded.deleted_at, reason = excluded.reason",
                (
                    addition["object_type"],
                    addition["object_id"],
                    addition["deleted_at"],
                    addition["reason"] or None,
                ),
            )
    return counts


def invalidate_restored_state(
    conn: sqlite3.Connection,
    *,
    at: datetime | None = None,
) -> dict[str, Any]:
    """Rotate epochs and invalidate sessions, leases, cursors and derived caches."""
    moment = at or datetime.now(UTC)
    tables = _table_names(conn)
    counts: dict[str, Any] = {
        "sessions_revoked": 0,
        "leases_released": 0,
        "cursors_cleared": 0,
        "index_generations_stale": 0,
    }
    new_epoch = rotate_database_epoch(conn)
    previous_generation: int
    if "metadata" in tables:
        raw_generation = get_metadata(conn, "grant_generation", "0") or "0"
        try:
            previous_generation = int(raw_generation)
        except ValueError:
            previous_generation = 0
        set_metadata(conn, "grant_generation", str(previous_generation + 1))
    if "sessions" in tables:
        counts["sessions_revoked"] = int(
            conn.execute(
                "UPDATE sessions SET revoked_at = COALESCE(revoked_at, ?) WHERE revoked_at IS NULL",
                (iso(moment),),
            ).rowcount
            or 0
        )
    if "review_jobs" in tables:
        counts["leases_released"] = int(
            conn.execute(
                "UPDATE review_jobs SET state = 'queued', lease_owner = NULL, lease_id = NULL, "
                "lease_expires_at = NULL WHERE state = 'leased'"
            ).rowcount
            or 0
        )
    if "change_cursors" in tables:
        counts["cursors_cleared"] = int(conn.execute("DELETE FROM change_cursors").rowcount or 0)
    for legacy_table in ("watermark_handles", "page_snapshots"):
        if legacy_table in tables:
            conn.execute(f'DELETE FROM "{legacy_table}"')
    if "index_generations" in tables:
        counts["index_generations_stale"] = int(
            conn.execute(
                "UPDATE index_generations SET state = 'stale', updated_at = ? "
                "WHERE state IN ('ready', 'building')",
                (iso(moment),),
            ).rowcount
            or 0
        )
    counts["db_epoch"] = new_epoch
    counts["grant_generation"] = previous_generation + 1
    return counts


class BackupManager:
    """Create, verify, and restore gateway snapshots.

    A snapshot is a directory containing ``knowledge.sqlite3``, an ``evidence``
    tree, and ``manifest.json``. Restore never writes into an existing database
    or a running gateway and reapplies the merged deletion ledger before the
    restored copy can be served.
    """

    def __init__(
        self,
        config: Config,
        db: Database,
        evidence: EvidenceStore,
        *,
        clock: Callable[[], float],
    ) -> None:
        self.config = config
        self.db = db
        self.evidence = evidence
        self._clock = clock

    def _now(self) -> datetime:
        return now_from(self._clock)

    # -- create ----------------------------------------------------------
    def create(self) -> dict[str, Any]:
        backup_dir = Path(self.config.storage.backup_dir)
        if backup_dir.is_symlink():
            raise ServiceError(ErrorCode.CONFLICT, "backup directory must not be a symlink")
        try:
            backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise _storage_error(exc) from exc
        at = self._now()
        stamp = iso(at).replace(":", "").replace("-", "").replace(".", "")[:15]
        temporary = Path(tempfile.mkdtemp(dir=backup_dir, prefix=".snapshot-"))
        final: Path | None = None
        try:
            db_target = temporary / _DB_NAME
            try:
                self.db.backup_to(db_target)
            except sqlite3.DatabaseError as exc:
                raise ServiceError(
                    ErrorCode.STORAGE_FULL, "database backup failed; storage may be full"
                ) from exc
            except OSError as exc:
                raise _storage_error(exc) from exc
            inventory: list[dict[str, Any]] = []
            evidence_root = Path(self.evidence.root)
            if evidence_root.exists():
                for source in sorted(evidence_root.rglob("*")):
                    if source.is_symlink():
                        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "backup source contains a symlink")
                    if not source.is_file() or source.name.endswith(".part"):
                        continue
                    relative = source.relative_to(evidence_root)
                    destination = temporary / _EVIDENCE_DIR / relative
                    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    try:
                        shutil.copy2(source, destination)
                    except OSError as exc:
                        raise _storage_error(exc) from exc
                    inventory.append(
                        {
                            "path": relative.as_posix(),
                            "sha256": _sha256_file(destination),
                            "size_bytes": destination.stat().st_size,
                        }
                    )
            connection = self.db.connect()
            if _table_names(connection) >= {"deletion_ledger"}:
                ledger = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT object_type, object_id, deleted_at, reason FROM deletion_ledger "
                        "ORDER BY deleted_at"
                    ).fetchall()
                ]
            else:
                ledger = []
            try:
                epoch = database_epoch(connection) if "metadata" in _table_names(connection) else ""
            except sqlite3.DatabaseError:
                epoch = ""
            try:
                grant_generation = (
                    get_metadata(connection, "grant_generation", "0") or "0"
                    if "metadata" in _table_names(connection)
                    else "0"
                )
            except sqlite3.DatabaseError:
                grant_generation = "0"
            database_hash = _sha256_file(db_target)
            manifest = {
                "manifest_version": MANIFEST_VERSION,
                "schema_version": self.db.schema_version(),
                "protocol_version": PROTOCOL_VERSION,
                "app_version": __version__,
                "created_at": iso(at),
                "database": {
                    "path": _DB_NAME,
                    "sha256": database_hash,
                    "size_bytes": db_target.stat().st_size,
                },
                "database_sha256": database_hash,
                "evidence": inventory,
                "deletion_ledger": ledger,
                "db_epoch": epoch,
                "grant_generation": grant_generation,
            }
            manifest_path = temporary / _MANIFEST_NAME
            manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(manifest_path, 0o600)
            final = backup_dir / f"{_SNAPSHOT_PREFIX}{stamp}-{uuid.uuid4().hex}"
            if final.exists():
                raise ServiceError(ErrorCode.CONFLICT, "backup snapshot already exists")
            os.replace(temporary, final)
            temporary = final
            offhost_raw = getattr(self.config.storage, "offhost_backup_dir", None)
            if offhost_raw:
                self._copy_offhost(final, Path(offhost_raw))
            return {
                "path": str(final),
                "created_at": iso(at),
                "schema_version": manifest["schema_version"],
                "protocol_version": manifest["protocol_version"],
                "app_version": manifest["app_version"],
                "manifest_version": manifest["manifest_version"],
                "db_epoch": epoch,
                "evidence_objects": len(inventory),
                "deletion_ledger_entries": len(ledger),
            }
        except ServiceError:
            if final is not None and temporary == final:
                shutil.rmtree(final, ignore_errors=True)
            else:
                shutil.rmtree(temporary, ignore_errors=True)
            raise
        except sqlite3.DatabaseError as exc:
            if final is not None and temporary == final:
                shutil.rmtree(final, ignore_errors=True)
            else:
                shutil.rmtree(temporary, ignore_errors=True)
            raise ServiceError(ErrorCode.STORAGE_FULL, "backup failed; storage may be full") from exc
        except OSError as exc:
            if final is not None and temporary == final:
                shutil.rmtree(final, ignore_errors=True)
            else:
                shutil.rmtree(temporary, ignore_errors=True)
            raise _storage_error(exc) from exc
        except BaseException:
            if final is not None and temporary == final:
                shutil.rmtree(final, ignore_errors=True)
            else:
                shutil.rmtree(temporary, ignore_errors=True)
            raise

    def _copy_offhost(self, snapshot: Path, target_dir: Path) -> None:
        if target_dir.is_symlink():
            raise ServiceError(ErrorCode.CONFLICT, "off-host backup directory must not be a symlink")
        try:
            target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = Path(tempfile.mkdtemp(dir=target_dir, prefix=".offhost-"))
        except OSError as exc:
            raise _storage_error(exc) from exc
        try:
            destination = temporary / snapshot.name
            shutil.copytree(snapshot, destination)
            verify_snapshot = destination / _MANIFEST_NAME
            if not verify_snapshot.is_file():
                raise ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "off-host backup copy is incomplete")
            target = target_dir / snapshot.name
            if target.exists():
                raise ServiceError(ErrorCode.CONFLICT, "off-host backup snapshot already exists")
            os.replace(destination, target)
            if temporary.exists():
                shutil.rmtree(temporary, ignore_errors=True)
        except ServiceError:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        except OSError as exc:
            shutil.rmtree(temporary, ignore_errors=True)
            raise _storage_error(exc) from exc
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

    # -- verify ----------------------------------------------------------
    def verify(self, path: str | Path) -> dict[str, Any]:
        snapshot = Path(path)
        if snapshot.is_symlink():
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "backup snapshot must not be a symlink")
        manifest_path = snapshot / _MANIFEST_NAME
        if not snapshot.is_dir() or not manifest_path.is_file():
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "backup snapshot or manifest is missing")
        if manifest_path.is_symlink():
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "backup manifest must not be a symlink")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "backup manifest is not valid JSON") from exc
        errors: list[str] = []
        checks: dict[str, Any] = {}
        manifest_valid = isinstance(manifest, dict)
        checks["manifest"] = manifest_valid
        if not manifest_valid:
            errors.append("manifest is not a JSON object")
            return {
                "ok": False,
                "path": str(snapshot),
                "checks": checks,
                "manifest": {},
                "errors": errors,
            }
        manifest_version_raw = manifest.get("manifest_version", 1)
        try:
            manifest_version = int(manifest_version_raw)
        except (TypeError, ValueError):
            manifest_version = 0
        checks["manifest_version"] = manifest_version
        checks["manifest_version_supported"] = manifest_version in {1, 2}
        if not checks["manifest_version_supported"]:
            errors.append("unsupported backup manifest version")
        if manifest_version >= 2:
            required = (
                "schema_version",
                "protocol_version",
                "app_version",
                "created_at",
                "database",
                "database_sha256",
                "evidence",
                "deletion_ledger",
                "db_epoch",
                "grant_generation",
            )
            missing = [key for key in required if key not in manifest]
            checks["manifest_fields"] = not missing
            if missing:
                errors.append("manifest is missing required fields")
        else:
            checks["manifest_fields"] = True
        checks["manifest_valid"] = bool(checks["manifest_version_supported"] and checks["manifest_fields"])
        database_meta = manifest.get("database")
        db_relative = _DB_NAME
        expected_db_hash = str(manifest.get("database_sha256", ""))
        if isinstance(database_meta, dict):
            candidate = database_meta.get("path", _DB_NAME)
            if isinstance(candidate, str) and _safe_relative(candidate):
                db_relative = candidate
            expected_from_database = database_meta.get("sha256")
            if expected_from_database is not None:
                checks["database_sha256_field"] = str(expected_from_database) == expected_db_hash
                if not checks["database_sha256_field"]:
                    errors.append("database checksum fields disagree")
        db_path = snapshot / db_relative
        if db_path.is_symlink():
            checks["database_present"] = False
            errors.append("database file must not be a symlink")
        elif not db_path.is_file():
            checks["database_present"] = False
            errors.append("database file is missing")
        else:
            checks["database_present"] = True
            actual_hash = _sha256_file(db_path)
            checks["database_sha256"] = bool(expected_db_hash) and actual_hash == expected_db_hash
            if not checks["database_sha256"]:
                errors.append("database checksum mismatch")
            if isinstance(database_meta, dict) and isinstance(database_meta.get("size_bytes"), int):
                checks["database_size"] = db_path.stat().st_size == int(database_meta["size_bytes"])
            else:
                checks["database_size"] = True
            if not checks["database_size"]:
                errors.append("database size mismatch")
            connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()
                checks["integrity"] = bool(integrity is not None and str(integrity[0]) == "ok")
                if not checks["integrity"]:
                    errors.append("database integrity check failed")
                version_row = connection.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
                ).fetchone()
                checks["schema_version"] = int(version_row[0]) if version_row is not None else 0
                manifest_schema = manifest.get("schema_version")
                checks["schema_version_matches"] = manifest_schema is not None and int(
                    checks["schema_version"]
                ) == int(manifest_schema)
                if not checks["schema_version_matches"]:
                    errors.append("database schema version does not match manifest")
            except (sqlite3.DatabaseError, TypeError, ValueError):
                checks["integrity"] = False
                checks["schema_version_matches"] = False
                errors.append("database is not readable as SQLite")
            finally:
                connection.close()
        ledger_valid = True
        raw_ledger = manifest.get("deletion_ledger", [])
        if manifest_version >= 2 and not isinstance(raw_ledger, list):
            ledger_valid = False
            errors.append("deletion ledger is not a list")
        elif isinstance(raw_ledger, list):
            for item in raw_ledger:
                if not isinstance(item, Mapping) or _normalize_ledger_row(item) is None:
                    ledger_valid = False
                    errors.append("deletion ledger contains a malformed entry")
                    break
        checks["ledger"] = ledger_valid
        evidence_entries = manifest.get("evidence", [])
        evidence_ok = True
        if not isinstance(evidence_entries, list):
            evidence_ok = False
            errors.append("evidence inventory is not a list")
            evidence_entries = []
        expected_paths: set[str] = set()
        evidence_root = snapshot / _EVIDENCE_DIR
        for entry in evidence_entries:
            if not isinstance(entry, Mapping):
                evidence_ok = False
                errors.append("evidence inventory contains a malformed entry")
                break
            relative = str(entry.get("path", ""))
            if not _safe_relative(relative):
                evidence_ok = False
                errors.append("evidence inventory contains an unsafe path")
                break
            expected_paths.add(relative)
            candidate = evidence_root / relative
            if candidate.is_symlink() or not candidate.is_file():
                evidence_ok = False
                errors.append("evidence object is missing")
                break
            if _sha256_file(candidate) != str(entry.get("sha256", "")):
                evidence_ok = False
                errors.append("evidence checksum mismatch")
                break
            size = entry.get("size_bytes")
            if isinstance(size, int) and candidate.stat().st_size != size:
                evidence_ok = False
                errors.append("evidence size mismatch")
                break
        if evidence_ok and evidence_root.is_dir():
            actual_paths: set[str] = set()
            for candidate in evidence_root.rglob("*"):
                if candidate.is_symlink():
                    evidence_ok = False
                    errors.append("evidence directory contains a symlink")
                    break
                if candidate.is_file():
                    actual_paths.add(candidate.relative_to(evidence_root).as_posix())
            if evidence_ok and actual_paths != expected_paths:
                evidence_ok = False
                errors.append("evidence inventory does not match snapshot contents")
        checks["evidence"] = evidence_ok
        ok = (
            checks.get("manifest_valid") is True
            and checks.get("database_present") is True
            and checks.get("database_sha256") is True
            and checks.get("database_sha256_field", True) is True
            and checks.get("database_size", True) is True
            and checks.get("integrity") is True
            and checks.get("schema_version_matches") is True
            and evidence_ok
            and ledger_valid
        )
        return {
            "ok": bool(ok),
            "path": str(snapshot),
            "checks": checks,
            "manifest": manifest,
            "errors": errors,
        }

    # -- restore ---------------------------------------------------------
    @staticmethod
    def _apply_ledger(
        conn: sqlite3.Connection,
        ledger: list[dict[str, Any]],
        evidence_root: Path,
    ) -> dict[str, int]:
        return apply_deletion_ledger(conn, ledger, evidence_root)

    def restore(
        self,
        path: str | Path,
        destination: str | Path,
        *,
        extra_ledger: str | Path | None = None,
        ledger: str | Path | None = None,
    ) -> dict[str, Any]:
        snapshot = Path(path)
        target = Path(destination)
        running_db = Path(self.db.path).resolve()
        if target.is_symlink():
            raise ServiceError(ErrorCode.CONFLICT, "restore destination must not be a symlink")
        if target.exists():
            if not target.is_dir():
                raise ServiceError(ErrorCode.CONFLICT, "restore destination exists and is not a directory")
            if any(target.iterdir()):
                raise ServiceError(ErrorCode.CONFLICT, "restore destination is not empty")
        if (target / _DB_NAME).resolve() == running_db:
            raise ServiceError(ErrorCode.CONFLICT, "refusing to overwrite the running database")
        lock_path = target.parent / f".{target.name}.restore.lock"
        try:
            with lock_file(lock_path):
                pass
        except DatabaseLockedError as exc:
            raise ServiceError(
                ErrorCode.CONFLICT, "a gateway is already running against the restore destination"
            ) from exc
        finally:
            with contextlib.suppress(FileNotFoundError):
                lock_path.unlink()

        verification = self.verify(snapshot)
        if not verification["ok"]:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "backup snapshot failed verification",
                details={"errors": list(verification.get("errors", []))[:8]},
            )
        manifest = verification["manifest"]
        extra_rows: list[dict[str, Any]] = []
        for candidate in (extra_ledger, ledger):
            if candidate is not None:
                extra_rows.extend(read_deletion_ledger(candidate))
        configured_ledger = getattr(self.config.storage, "deletion_ledger_path", None)
        if configured_ledger:
            configured_path = Path(configured_ledger)
            if configured_path.is_file() and configured_path.resolve() not in {
                Path(item).resolve()
                for item in (extra_ledger, ledger)
                if item is not None and Path(item).exists()
            }:
                extra_rows.extend(read_deletion_ledger(configured_path))
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = Path(tempfile.mkdtemp(dir=target.parent, prefix=".restore-"))
        except OSError as exc:
            raise _storage_error(exc) from exc
        try:
            db_source = snapshot / str((manifest.get("database") or {}).get("path", _DB_NAME))
            try:
                shutil.copy2(db_source, temporary / _DB_NAME)
                source_evidence = snapshot / _EVIDENCE_DIR
                restored_evidence = temporary / _EVIDENCE_DIR
                if source_evidence.is_dir():
                    shutil.copytree(source_evidence, restored_evidence)
                else:
                    restored_evidence.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise _storage_error(exc) from exc
            ledger_rows: list[dict[str, Any]] = list(manifest.get("deletion_ledger", []) or [])
            try:
                live_ledger = [
                    dict(row)
                    for row in self.db.connect()
                    .execute("SELECT object_type, object_id, deleted_at, reason FROM deletion_ledger")
                    .fetchall()
                ]
            except sqlite3.DatabaseError:
                live_ledger = []
            # The live ledger and any independently retained ledger are
            # authoritative: a snapshot taken before a deletion must not
            # resurrect that object after restore.
            merged_rows = _merge_ledger_rows([*ledger_rows, *live_ledger, *extra_rows])
            connection = sqlite3.connect(temporary / _DB_NAME)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("BEGIN IMMEDIATE")
                restored_at = self._now()
                counts = apply_deletion_ledger(connection, merged_rows, restored_evidence, now=restored_at)
                invalidation = invalidate_restored_state(connection, at=restored_at)
                fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
                integrity = connection.execute("PRAGMA integrity_check").fetchone()
                if fk_rows or integrity is None or str(integrity[0]) != "ok":
                    raise ServiceError(ErrorCode.CONFLICT, "restored database failed post-ledger validation")
                connection.commit()
            except ServiceError:
                connection.rollback()
                raise
            except sqlite3.DatabaseError as exc:
                connection.rollback()
                raise ServiceError(
                    ErrorCode.CONFLICT, "restored database could not apply the deletion ledger"
                ) from exc
            finally:
                connection.close()
            if target.exists():
                target.rmdir()
            try:
                os.replace(temporary, target)
            except OSError as exc:
                raise _storage_error(exc) from exc
            return {
                "restored": True,
                "destination": str(target),
                "ledger_reapplied": counts,
                "ledger_entries": len(merged_rows),
                "schema_version": manifest.get(
                    "schema_version", verification["checks"].get("schema_version")
                ),
                "app_version": manifest.get("app_version", __version__),
                "manifest_version": manifest.get("manifest_version", 1),
                "db_epoch": invalidation.get("db_epoch"),
                "grant_generation": invalidation.get("grant_generation"),
                "sessions_revoked": invalidation.get("sessions_revoked", 0),
                "leases_released": invalidation.get("leases_released", 0),
                "cursors_cleared": invalidation.get("cursors_cleared", 0),
            }
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise


def create_pre_upgrade_backup(
    config: Config,
    db: Database,
    evidence: EvidenceStore,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any] | None:
    """Create a consistent backup before applying pending migrations.

    Returns ``None`` when the database is new or already at the target schema.
    Callers must abort the upgrade if this raises.
    """
    from .migrations import MAX_VERSION

    current = db.schema_version()
    if current <= 0 or current >= MAX_VERSION:
        return None
    if not bool(getattr(config.storage, "migration_backup_before_upgrade", True)):
        return None
    manager = BackupManager(config, db, evidence, clock=clock)
    return manager.create()


def _snapshot_time(path: Path) -> datetime:
    """Return the UTC time encoded in a snapshot name, falling back to mtime."""
    match = _SNAPSHOT_TIMESTAMP.match(path.name)
    if match is not None:
        raw = match.group(1)
        try:
            if re.fullmatch(r"\d{8}T\d{6}", raw):
                return datetime.strptime(raw, "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
            date_part, time_part = raw.split("T", 1)
            normalized = raw.replace("Z", "+00:00")
            if ":" in time_part or "-" in time_part:
                normalized = f"{date_part}T{time_part.replace('-', ':')}".replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def _snapshots(backup_dir: Path) -> list[tuple[Path, datetime]]:
    """List real snapshot directories, newest first, without following symlinks."""
    if backup_dir.is_symlink() or not backup_dir.is_dir():
        return []
    found: list[tuple[Path, datetime]] = []
    for path in backup_dir.iterdir():
        # ``is_dir`` follows symlinks; a symlinked snapshot is never a candidate.
        if path.is_symlink() or not path.name.startswith(_SNAPSHOT_PREFIX):
            continue
        if not path.is_dir():
            continue
        try:
            found.append((path, _snapshot_time(path)))
        except OSError:
            continue
    found.sort(key=lambda item: (item[1], item[0].name), reverse=True)
    return found


def prune_backups(
    backup_dir: Path,
    keep_daily: int,
    keep_weekly: int,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply daily and weekly retention to a snapshot directory.

    One snapshot per day is kept for the ``keep_daily`` most recent days and
    one snapshot per ISO week for the ``keep_weekly`` most recent weeks. The
    newest snapshot is always kept, even when both limits are zero. Symlinked
    snapshot directories are ignored and never removed. With ``dry_run`` the
    would-be removal set is reported but nothing is deleted.
    """
    if keep_daily < 0 or keep_weekly < 0:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "keep_daily and keep_weekly must not be negative")
    snapshots = _snapshots(Path(backup_dir))
    keep: set[Path] = set()
    if snapshots:
        # Never delete the newest snapshot, regardless of the retention limits.
        keep.add(snapshots[0][0])
    days: set[date] = set()
    for path, at in snapshots:
        if len(days) >= keep_daily:
            break
        day = at.date()
        if day in days:
            continue
        days.add(day)
        keep.add(path)
    weeks: set[tuple[int, int]] = set()
    for path, at in snapshots:
        if len(weeks) >= keep_weekly:
            break
        iso_week = at.isocalendar()
        key = (iso_week.year, iso_week.week)
        if key in weeks:
            continue
        weeks.add(key)
        keep.add(path)
    removed: list[Path] = []
    for path, _at in snapshots:
        if path in keep:
            continue
        removed.append(path)
        if not dry_run:
            shutil.rmtree(path)
    return {
        "removed": sorted(str(path) for path in removed),
        "kept": sorted(str(path) for path in keep),
        "dry_run": dry_run,
        "keep_daily": keep_daily,
        "keep_weekly": keep_weekly,
    }


__all__ = [
    "MANIFEST_VERSION",
    "BackupManager",
    "apply_deletion_ledger",
    "create_pre_upgrade_backup",
    "invalidate_restored_state",
    "prune_backups",
    "read_deletion_ledger",
]
