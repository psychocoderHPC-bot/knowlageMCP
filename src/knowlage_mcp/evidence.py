# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Bounded evidence object store with hashing, quota, and secret redaction."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .db import parse_iso, utcnow
from .models import ErrorCode, ServiceError

#: Evidence identifiers are derived from the stored SHA-256 digest.
_EVIDENCE_ID_RE = re.compile(r"^ev_[0-9a-f]{64}$")
#: Metadata key holding content-free storage paths staged for post-commit unlink.
PENDING_EVIDENCE_UNLINKS_KEY = "pending_evidence_unlinks"

_TEXT_MEDIA_TYPES = {
    "application/json",
    "application/x-ndjson",
    "application/yaml",
    "application/x-yaml",
    "application/xml",
    "application/toml",
    "application/sql",
    "application/x-sh",
}
_BINARY_MEDIA_TYPES = {
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "application/gzip",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
}

# Ordered from specific to generic. The label becomes ``<redacted:label>``.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_fine_grained_token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("openai_key", re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}")),
    ("aws_access_key", re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")),
    (
        "secret_assignment",
        re.compile(r"(?i)\b(?:password|passwd|secret|token|api[_-]?key)\b\s*[:=]\s*[\"']?[^\s\"',;]{8,}"),
    ),
    ("long_base64", re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])")),
)


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    evidence_id: str
    sha256: str
    size_bytes: int
    media_type: str
    storage_path: str
    redacted: bool = False
    name: str | None = None
    created_at: datetime = field(default_factory=utcnow)


@dataclass(frozen=True, slots=True)
class OrphanCleanupPlan:
    """Database-staged orphan deletions awaiting post-commit filesystem cleanup."""

    staged_paths: tuple[str, ...] = ()
    known_paths: frozenset[str] = frozenset()
    protected_ids: frozenset[str] = frozenset()
    db_deleted: int = 0
    #: Connection used to recheck live references before post-commit unlinks.
    connection: sqlite3.Connection | None = field(default=None, repr=False, compare=False)


def _is_text(media_type: str, data: bytes) -> bool:
    normalized = (media_type or "").split(";", 1)[0].strip().lower()
    if normalized.startswith("text/"):
        return True
    if normalized in _TEXT_MEDIA_TYPES or normalized.endswith(("+json", "+xml")):
        return True
    if normalized in _BINARY_MEDIA_TYPES:
        return False
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def redact_text(text: str) -> str:
    """Replace recognized credential patterns with ``<redacted:label>``."""
    redacted = text
    for label, pattern in _SECRET_PATTERNS:
        redacted = pattern.sub(f"<redacted:{label}>", redacted)
    return redacted


def scan_for_secrets(text: str) -> list[str]:
    """Return the labels of credential patterns found in ``text``, once each."""
    found: list[str] = []
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text) and label not in found:
            found.append(label)
    return found


#: High-confidence credential labels safe to reject in prose fields. The broad
#: base64 and ``Bearer <word>`` heuristics are excluded because commit hashes
#: and ordinary prose such as "Bearer authentication" are not secrets.
_HIGH_CONFIDENCE_SECRET_LABELS = frozenset(
    {
        "private_key",
        "github_fine_grained_token",
        "github_token",
        "openai_key",
        "aws_access_key",
        "slack_token",
        "secret_assignment",
    }
)


def scan_for_credentials(text: str) -> list[str]:
    """Return high-confidence credential labels; never include hashes or prose."""
    return [label for label in scan_for_secrets(text) if label in _HIGH_CONFIDENCE_SECRET_LABELS]


def _storage_error(exc: OSError) -> ServiceError:
    """Map filesystem failures to structured storage errors."""
    if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
        return ServiceError(ErrorCode.STORAGE_FULL, "evidence storage is full")
    if exc.errno in {errno.EROFS, errno.EACCES, errno.EPERM}:
        return ServiceError(ErrorCode.STORAGE_FULL, "evidence storage is read-only")
    return ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "evidence storage is unavailable")


def _load_pending_unlinks(conn: sqlite3.Connection) -> set[str]:
    has_metadata = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metadata'").fetchone()
        is not None
    )
    if not has_metadata:
        return set()
    existing_row = conn.execute(
        "SELECT value FROM metadata WHERE key = ?", (PENDING_EVIDENCE_UNLINKS_KEY,)
    ).fetchone()
    pending: set[str] = set()
    if existing_row is not None:
        try:
            parsed = json.loads(str(existing_row["value"]))
        except (TypeError, ValueError):
            parsed = []
        if isinstance(parsed, list):
            pending.update(str(item) for item in parsed if isinstance(item, str))
    return pending


def _store_pending_unlinks(conn: sqlite3.Connection, paths: Iterable[str]) -> None:
    has_metadata = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metadata'").fetchone()
        is not None
    )
    if not has_metadata:
        return
    pending = {str(path) for path in paths if str(path)}
    if pending:
        conn.execute(
            "INSERT INTO metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (
                PENDING_EVIDENCE_UNLINKS_KEY,
                json.dumps(sorted(pending), separators=(",", ":")),
            ),
        )
    else:
        conn.execute("DELETE FROM metadata WHERE key = ?", (PENDING_EVIDENCE_UNLINKS_KEY,))


def queue_pending_unlinks(conn: sqlite3.Connection, paths: Iterable[str]) -> None:
    """Record staged storage paths for idempotent post-commit cleanup."""
    additions = {str(path) for path in paths if str(path)}
    if not additions:
        return
    pending = _load_pending_unlinks(conn)
    pending.update(additions)
    _store_pending_unlinks(conn, pending)


@contextlib.contextmanager
def _writer_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialize filesystem cleanup with database writers.

    The connection is put in ``BEGIN IMMEDIATE`` unless the caller already
    holds a writer transaction. Cleanup callers use this only for paths whose
    owning rows were deleted by an already-committed transaction, so a
    rollback cannot resurrect a row that points at an unlinked file.
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    try:
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _referenced_storage_paths(conn: sqlite3.Connection, paths: Iterable[str]) -> set[str]:
    candidates = list(dict.fromkeys(str(path) for path in paths if str(path)))
    referenced: set[str] = set()
    for start in range(0, len(candidates), 500):
        chunk = candidates[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT DISTINCT storage_path FROM evidence_objects WHERE storage_path IN ({placeholders})",
            tuple(chunk),
        ).fetchall()
        referenced.update(str(row[0]) for row in rows)
    return referenced


def _unlink_after_recheck(
    conn: sqlite3.Connection,
    root: Path,
    paths: Iterable[str],
) -> tuple[int, set[str]]:
    """Unlink paths with no live ``evidence_objects`` reference.

    Callers must hold the writer transaction so no concurrent writer can
    insert a new reference between the check and the unlink. Returns the
    number of paths processed (including already-missing files) and the set of
    paths retained because a live row references them or unlink failed.
    """
    unique = list(dict.fromkeys(str(path) for path in paths if str(path)))
    if not unique:
        return 0, set()
    referenced = _referenced_storage_paths(conn, unique)
    removed = 0
    retained: set[str] = set()
    for storage_path in unique:
        if storage_path in referenced:
            retained.add(storage_path)
            continue
        try:
            (root / storage_path).unlink()
        except FileNotFoundError:
            removed += 1
        except OSError:
            retained.add(storage_path)
        else:
            removed += 1
    return removed, retained


def _update_pending_after_unlink(
    conn: sqlite3.Connection,
    staged: Iterable[str],
    retained: set[str],
) -> None:
    staged_set = {str(path) for path in staged if str(path)}
    if not staged_set:
        return
    retained_staged = staged_set & retained
    processed = staged_set - retained_staged
    pending = _load_pending_unlinks(conn)
    pending.difference_update(processed)
    pending.update(retained_staged)
    _store_pending_unlinks(conn, pending)


class EvidenceStore:
    """Content-addressed evidence storage under a private root directory."""

    def __init__(self, root: str | Path, quota_bytes: int, max_object_bytes: int) -> None:
        if quota_bytes <= 0:
            raise ValueError("quota_bytes must be positive")
        if max_object_bytes <= 0:
            raise ValueError("max_object_bytes must be positive")
        self.root = Path(root)
        self.quota_bytes = quota_bytes
        self.max_object_bytes = max_object_bytes

    @staticmethod
    def evidence_id_for_sha256(sha256_hex: str) -> str:
        return f"ev_{sha256_hex}"

    @staticmethod
    def _relpath(sha256_hex: str) -> str:
        return f"{sha256_hex[:2]}/{sha256_hex[2:4]}/{sha256_hex}"

    @staticmethod
    def _validate_evidence_id(evidence_id: str) -> str:
        if not _EVIDENCE_ID_RE.match(evidence_id):
            raise ServiceError(ErrorCode.NOT_FOUND, "evidence object not found")
        return evidence_id[3:]

    def _path_for_sha(self, sha256_hex: str) -> Path:
        return self.root / self._relpath(sha256_hex)

    def _safe_path(self, sha256_hex: str) -> Path:
        """Return the content path, refusing symlinks and root escapes.

        Evidence is content-addressed, so a crafted symlink inside the root
        must not turn an evidence id into an arbitrary host file read or write.
        """
        path = self._path_for_sha(sha256_hex)
        root = self.root.resolve()
        if path.is_symlink():
            raise ServiceError(ErrorCode.NOT_FOUND, "evidence object not found")
        try:
            parent = path.parent
            if parent.exists() and not parent.resolve().is_relative_to(root):
                raise ServiceError(ErrorCode.NOT_FOUND, "evidence object not found")
        except OSError as exc:
            raise ServiceError(ErrorCode.NOT_FOUND, "evidence object not found") from exc
        return path

    def put(
        self,
        data: bytes,
        media_type: str,
        name: str | None = None,
        revision_id: str | None = None,
    ) -> EvidenceRecord:
        """Store bytes, deduplicating by content hash.

        Text-like objects are scanned and redacted before hashing and storage.
        The size cap applies to the supplied bytes; the quota applies to the
        stored bytes.
        """
        if not isinstance(data, bytes):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "evidence data must be bytes")
        original_size = len(data)
        if original_size > self.max_object_bytes:
            raise ServiceError(
                ErrorCode.BUDGET_EXCEEDED,
                f"evidence object exceeds the {self.max_object_bytes} byte limit",
                details={"size_bytes": original_size, "max_object_bytes": self.max_object_bytes},
            )

        normalized_media = media_type or "application/octet-stream"
        payload = data
        redacted = False
        if _is_text(normalized_media, data):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = None
            if text is not None:
                cleaned = redact_text(text)
                if cleaned != text:
                    payload = cleaned.encode("utf-8")
                    redacted = True

        sha256_hex = hashlib.sha256(payload).hexdigest()
        evidence_id = self.evidence_id_for_sha256(sha256_hex)
        relative = self._relpath(sha256_hex)
        target = self._safe_path(sha256_hex)

        if target.exists() and target.stat().st_size == len(payload):
            return EvidenceRecord(
                evidence_id=evidence_id,
                sha256=sha256_hex,
                size_bytes=len(payload),
                media_type=normalized_media,
                storage_path=relative,
                redacted=redacted,
                name=name,
            )

        if not target.exists() and self.total_bytes() + len(payload) > self.quota_bytes:
            raise ServiceError(
                ErrorCode.STORAGE_FULL,
                "evidence storage quota exhausted",
                details={"quota_bytes": self.quota_bytes, "used_bytes": self.total_bytes()},
            )

        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".upload-", suffix=".part")
            tmp_path = Path(tmp_name)
            try:
                os.fchmod(fd, 0o644)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, target)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_path)
                raise
        except OSError as exc:
            raise _storage_error(exc) from exc
        # ``revision_id`` is persisted by the knowledge layer in evidence_objects;
        # the file store keeps only content so that it stays content-addressed.
        return EvidenceRecord(
            evidence_id=evidence_id,
            sha256=sha256_hex,
            size_bytes=len(payload),
            media_type=normalized_media,
            storage_path=relative,
            redacted=redacted,
            name=name,
        )

    def get(self, evidence_id: str) -> bytes:
        """Read one stored object. Invalid or missing identifiers are NOT_FOUND."""
        sha256_hex = self._validate_evidence_id(evidence_id)
        path = self._safe_path(sha256_hex)
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise ServiceError(ErrorCode.NOT_FOUND, "evidence object not found") from exc
        except OSError as exc:
            raise ServiceError(ErrorCode.INTERNAL, "evidence object could not be read") from exc

    def exists(self, evidence_id: str) -> bool:
        try:
            sha256_hex = self._validate_evidence_id(evidence_id)
            return self._safe_path(sha256_hex).is_file()
        except ServiceError:
            return False

    def delete_unreferenced(
        self,
        conn: sqlite3.Connection,
        ledger: Iterable[tuple[str, str]] | None = None,
    ) -> int:
        """Delete evidence rows and files no revision references.

        ``ledger`` carries ``(object_type, object_id)`` tombstones; evidence
        listed there is preserved even when currently unreferenced. When the
        caller owns a transaction, filesystem cleanup is deferred to the
        pending-unlink ledger and committed ledger flushes; otherwise row
        deletion commits first and files are unlinked only after re-checking
        live references inside a fresh writer transaction.
        """
        protected = {object_id for object_type, object_id in (ledger or ()) if object_type == "evidence"}
        caller_transaction = conn.in_transaction
        deleted = 0
        staged: list[str] = []
        with _writer_transaction(conn) as tx:
            rows = tx.execute(
                """
                SELECT evidence_id, storage_path
                FROM evidence_objects
                WHERE revision_id IS NULL
                   OR revision_id NOT IN (SELECT revision_id FROM entry_revisions)
                """
            ).fetchall()
            for row in rows:
                evidence_id = str(row[0])
                if evidence_id in protected:
                    continue
                storage_path = str(row[1])
                tx.execute("DELETE FROM evidence_objects WHERE evidence_id = ?", (evidence_id,))
                staged.append(storage_path)
                deleted += 1
            if caller_transaction:
                queue_pending_unlinks(tx, staged)
        if not caller_transaction and staged:
            with _writer_transaction(conn) as tx:
                _removed, retained = _unlink_after_recheck(tx, self.root, staged)
                _update_pending_after_unlink(tx, staged, retained)
        return deleted

    def stage_orphaned_uploads(
        self,
        conn: sqlite3.Connection,
        now: datetime,
        *,
        grace_seconds: int = 3600,
    ) -> OrphanCleanupPlan:
        """Delete expired unreferenced rows; stage files for post-commit unlink.

        Runs inside the caller's writer transaction and touches only database
        state. Call :meth:`finalize_orphaned_uploads` after the transaction
        commits so a rollback never removes files still referenced by rows.
        """
        if grace_seconds < 0:
            raise ValueError("grace_seconds must not be negative")
        cutoff = now.timestamp() - grace_seconds
        protected = {
            str(row[0])
            for row in conn.execute(
                "SELECT object_id FROM deletion_ledger WHERE object_type = 'evidence'"
            ).fetchall()
        }
        corroborated: set[str] = set()
        has_corroborations = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'revision_corroborations'"
            ).fetchone()
            is not None
        )
        if has_corroborations:
            corroborated = {
                str(row[0])
                for row in conn.execute(
                    "SELECT evidence_id FROM revision_corroborations WHERE evidence_id IS NOT NULL"
                ).fetchall()
            }
        known_paths = {
            str(row[0]) for row in conn.execute("SELECT storage_path FROM evidence_objects").fetchall()
        }
        rows = conn.execute(
            "SELECT evidence_id, storage_path, created_at FROM evidence_objects WHERE revision_id IS NULL"
        ).fetchall()
        staged: list[str] = []
        changed = 0
        for row in rows:
            evidence_id = str(row["evidence_id"])
            if evidence_id in corroborated or evidence_id in protected:
                continue
            try:
                created = parse_iso(str(row["created_at"])).timestamp()
            except (TypeError, ValueError):
                continue
            if created > cutoff:
                continue
            storage_path = str(row["storage_path"])
            conn.execute("DELETE FROM evidence_objects WHERE evidence_id = ?", (evidence_id,))
            known_paths.discard(storage_path)
            staged.append(storage_path)
            changed += 1
        return OrphanCleanupPlan(
            staged_paths=tuple(staged),
            known_paths=frozenset(known_paths),
            protected_ids=frozenset(protected),
            db_deleted=changed,
            connection=conn,
        )

    def finalize_orphaned_uploads(
        self,
        plan: OrphanCleanupPlan,
        now: datetime,
        *,
        grace_seconds: int = 3600,
    ) -> int:
        """Unlink staged files and scan unregistered files after commit.

        Runs outside the canonical writer transaction. Immediately before each
        unlink the live ``evidence_objects`` references are re-checked inside a
        serialized writer transaction, so a concurrent re-registration of the
        content-addressed path retains the file and requeues the path. A
        missing staged file is ignored so repeated finalization stays safe, and
        per-path ``OSError`` failures leave the remaining cleanup running.
        """
        if grace_seconds < 0:
            raise ValueError("grace_seconds must not be negative")
        cutoff = now.timestamp() - grace_seconds
        changed = plan.db_deleted
        skip_paths = set(plan.known_paths) | set(plan.staged_paths)
        stray_candidates: list[str] = []
        if self.root.exists():
            for current, _dirs, files in os.walk(self.root, followlinks=False):
                for filename in files:
                    path = Path(current) / filename
                    try:
                        if path.is_symlink() or not path.is_file():
                            continue
                        relative = path.relative_to(self.root).as_posix()
                    except (OSError, ValueError):
                        continue
                    if relative in skip_paths:
                        continue
                    evidence_id = f"ev_{path.name}"
                    if evidence_id in plan.protected_ids:
                        continue
                    try:
                        modified = path.stat().st_mtime
                    except OSError:
                        continue
                    if modified > cutoff:
                        continue
                    stray_candidates.append(relative)
        staged = list(plan.staged_paths)
        conn = plan.connection
        if conn is None:
            # Direct plan construction has no connection to re-check against;
            # keep the previous per-path isolated behavior for that fallback.
            for storage_path in [*staged, *stray_candidates]:
                try:
                    (self.root / storage_path).unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                else:
                    if storage_path in stray_candidates:
                        changed += 1
            return changed
        if conn.in_transaction:
            # A caller transaction is not a safe unlink boundary: a rollback
            # could restore rows referencing bytes removed in the same block.
            queue_pending_unlinks(conn, staged)
            return changed
        with _writer_transaction(conn) as tx:
            _removed, retained = _unlink_after_recheck(
                tx,
                self.root,
                [*staged, *stray_candidates],
            )
            _update_pending_after_unlink(tx, staged, retained)
        retained_stray = retained & set(stray_candidates)
        changed += len(set(stray_candidates)) - len(retained_stray)
        return changed

    def cleanup_orphaned_uploads(
        self,
        conn: sqlite3.Connection,
        now: datetime,
        *,
        grace_seconds: int = 3600,
    ) -> int:
        """Delete unbound uploads and unregistered files older than a grace period.

        Fresh uploads may be staged before a write transaction binds them, so a
        grace window protects in-flight writers. Evidence listed in the
        deletion ledger is preserved, matching :meth:`delete_unreferenced`.
        Callers that already own a writer transaction must use
        :meth:`stage_orphaned_uploads` and finalize after commit instead.
        """
        if conn.in_transaction:
            plan = self.stage_orphaned_uploads(conn, now, grace_seconds=grace_seconds)
            queue_pending_unlinks(conn, plan.staged_paths)
            return plan.db_deleted
        with _writer_transaction(conn):
            plan = self.stage_orphaned_uploads(conn, now, grace_seconds=grace_seconds)
        return self.finalize_orphaned_uploads(plan, now, grace_seconds=grace_seconds)

    def unlink_if_unreferenced(
        self,
        conn: sqlite3.Connection,
        paths: Iterable[str],
    ) -> tuple[int, set[str]]:
        """Recheck live references and unlink paths inside the caller's writer transaction."""
        return _unlink_after_recheck(conn, self.root, paths)

    def total_bytes(self) -> int:
        if not self.root.exists():
            return 0
        total = 0
        for current, _dirs, files in os.walk(self.root, followlinks=False):
            for filename in files:
                if filename.endswith(".part"):
                    continue
                try:
                    total += os.stat(Path(current) / filename).st_size
                except OSError:
                    continue
        return total


__all__ = [
    "PENDING_EVIDENCE_UNLINKS_KEY",
    "EvidenceRecord",
    "EvidenceStore",
    "OrphanCleanupPlan",
    "queue_pending_unlinks",
    "redact_text",
    "scan_for_credentials",
    "scan_for_secrets",
]
