# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Operational diagnostics: redacted aggregates with exact denominators.

Counters store only aggregate buckets and keyed task pseudonyms. No raw query,
claim, task label, token, or evidence content is persisted or rendered here.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import statistics
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .db import Database, iso, parse_iso, utcnow
from .models import ErrorCode, ServiceError

#: Latency buckets, aligned with the persistence-layer counter helper.
LATENCY_BUCKETS: tuple[tuple[float, str], ...] = (
    (10.0, "<10ms"),
    (50.0, "10-50ms"),
    (150.0, "50-150ms"),
    (500.0, "150-500ms"),
    (2000.0, "500-2000ms"),
)
LATENCY_OVERFLOW_BUCKET = ">=2000ms"
#: Byte buckets, aligned with the persistence-layer counter helper.
BYTE_BUCKETS: tuple[tuple[int, str], ...] = (
    (2000, "<2000"),
    (2400, "2000-2400"),
    (8000, "2400-8000"),
    (32000, "8000-32000"),
)
BYTE_OVERFLOW_BUCKET = ">=32000"

_LATENCY_MIDPOINTS: dict[str, float] = {
    "<10ms": 5.0,
    "10-50ms": 30.0,
    "50-150ms": 100.0,
    "150-500ms": 325.0,
    "500-2000ms": 1250.0,
    ">=2000ms": 3000.0,
}
_BYTE_MIDPOINTS: dict[str, int] = {
    "<2000": 1000,
    "2000-2400": 2200,
    "2400-8000": 5200,
    "8000-32000": 20000,
    ">=32000": 32000,
}
_ALLOWED_OPERATIONS = frozenset(
    {
        "read",
        "match",
        "filtered",
        "returned",
        "expanded",
        "used",
        "helpful",
        "misleading",
        "never_returned",
        "write",
        "capture",
        "review",
        "error",
    }
)
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:/@+ -]{1,64}$")
_ERROR_STATUSES = (
    "error",
    "fail",
    "denied",
    "forbidden",
    "auth",
    "expired",
    "rate_limit",
    "budget",
    "storage_full",
    "backend_unavailable",
    "invalid",
)
_SUBSTANTIVE_AUDIT_ACTIONS = frozenset(
    {
        "checkpoint.capture",
        "entry.record",
        "entry.propose_revision",
        "memory.add",
        "memory.correct",
        "evidence.upload",
        "feedback.record",
    }
)


def _now(at: datetime | float | None) -> datetime:
    if at is None:
        return utcnow()
    if isinstance(at, datetime):
        return at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return datetime.fromtimestamp(float(at), tz=UTC)


def bucket_latency(value_ms: float | None) -> str:
    if value_ms is None:
        return "unknown"
    for upper, label in LATENCY_BUCKETS:
        if value_ms < upper:
            return label
    return LATENCY_OVERFLOW_BUCKET


def bucket_bytes(value: int | None) -> str:
    if value is None:
        return "unknown"
    for upper, label in BYTE_BUCKETS:
        if value < upper:
            return label
    return BYTE_OVERFLOW_BUCKET


def _resolve_day(value: str | date | datetime | None, at: datetime) -> str:
    if value is None:
        return at.date().isoformat()
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    cleaned = str(value).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "day must be a YYYY-MM-DD date")
    return cleaned


def _validate_token(value: str, name: str) -> str:
    cleaned = str(value).strip()
    if not _TOKEN_RE.match(cleaned):
        raise ServiceError(
            ErrorCode.INVALID_ARGUMENT,
            f"{name} must be a bounded aggregate token",
        )
    return cleaned


def pseudonymize_task(conn: sqlite3.Connection, task_label: str | None) -> str:
    """Return a keyed, non-reversible task pseudonym; never the raw task text."""
    if not task_label:
        return ""
    row = conn.execute("SELECT value FROM metadata WHERE key = 'pseudonym_key'").fetchone()
    key = None if row is None else str(row["value"])
    if not key:
        key = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO metadata (key, value) VALUES ('pseudonym_key', ?) ON CONFLICT(key) DO NOTHING",
            (key,),
        )
        row = conn.execute("SELECT value FROM metadata WHERE key = 'pseudonym_key'").fetchone()
        key = str(row["value"]) if row is not None else key
    return hmac.new(key.encode("utf-8"), str(task_label).encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _increment_counter(
    conn: sqlite3.Connection,
    *,
    day: str,
    namespace: str,
    operation: str,
    status: str,
    latency_bucket: str,
    byte_bucket: str,
    task_pseudonym: str,
    count: int,
) -> None:
    conn.execute(
        """
        INSERT INTO counters
            (day, namespace, operation, status, latency_bucket, byte_bucket,
             task_pseudonym, count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(day, namespace, operation, status, latency_bucket, byte_bucket, task_pseudonym)
        DO UPDATE SET count = counters.count + excluded.count
        """,
        (
            day,
            namespace,
            operation,
            status,
            latency_bucket,
            byte_bucket,
            task_pseudonym,
            int(count),
        ),
    )


def record_counter(
    conn: sqlite3.Connection,
    *,
    namespace: str,
    operation: str,
    status: str,
    day: str | date | datetime | None = None,
    at: datetime | float | None = None,
    latency_ms: float | None = None,
    bytes_len: int | None = None,
    task_pseudonym: str = "",
    task_label: str | None = None,
    model: str = "",
    provider: str = "",
    task_class: str = "",
    count: int = 1,
) -> None:
    """Increment one aggregate counter bucket.

    ``model``, ``provider`` and ``task_class`` are accepted as client-reported
    labels for forward compatibility; the current counters schema stores only
    the pseudonym and aggregate buckets. No raw query or claim is ever stored.
    """
    del model, provider, task_class
    if count < 0:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "counter increment must not be negative")
    resolved_at = _now(at)
    resolved_day = _resolve_day(day, resolved_at)
    namespace_text = str(namespace).strip()
    if not namespace_text or len(namespace_text.encode("utf-8")) > 128:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "namespace must be a bounded non-empty value")
    operation_token = _validate_token(operation, "operation")
    status_token = _validate_token(status, "status")
    pseudonym = task_pseudonym.strip()
    if not pseudonym and task_label:
        pseudonym = pseudonymize_task(conn, task_label)
    if len(pseudonym) > 128:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "task pseudonym is too long")
    _increment_counter(
        conn,
        day=resolved_day,
        namespace=namespace_text,
        operation=operation_token.lower(),
        status=status_token.lower(),
        latency_bucket=bucket_latency(latency_ms),
        byte_bucket=bucket_bytes(bytes_len),
        task_pseudonym=pseudonym,
        count=int(count),
    )


def record_retrieval(
    conn: sqlite3.Connection,
    *,
    session: Any,
    operation: str,
    namespace: str | None = None,
    returned_count: int = 0,
    filtered_reason: str | None = None,
    bytes_len: int | None = None,
    latency_ms: float | None = None,
    semantic_used: bool = False,
    backend: str = "fts5",
    status: str | None = None,
    task_label: str | None = None,
    at: datetime | float | None = None,
) -> None:
    """Record one retrieval-funnel event in an aggregate-only counter row."""
    op = str(operation).strip().lower()
    if op not in _ALLOWED_OPERATIONS:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"unknown retrieval operation: {operation!r}")
    resolved_namespace = namespace
    if resolved_namespace is None:
        grants = getattr(session, "grants", ()) or ()
        names = sorted({str(grant.namespace) for grant in grants})
        if "shared" in names:
            resolved_namespace = "shared"
        elif names:
            resolved_namespace = names[0]
        else:
            resolved_namespace = "shared"
    if task_label is None:
        root_id = str(getattr(session, "root_agent_id", "") or getattr(session, "agent_id", ""))
        row = conn.execute("SELECT task FROM agents WHERE agent_id = ?", (root_id,)).fetchone()
        if row is not None and row["task"]:
            task_label = str(row["task"])
    if status is None:
        if op == "filtered" and filtered_reason:
            status = filtered_reason
        elif semantic_used:
            status = "semantic"
        else:
            status = "ok"
    if filtered_reason is not None:
        candidate = str(filtered_reason).strip().lower()
        status = candidate if _TOKEN_RE.match(candidate) else "other"
    del backend, returned_count
    record_counter(
        conn,
        namespace=resolved_namespace,
        operation=op,
        status=status,
        latency_ms=latency_ms,
        bytes_len=bytes_len,
        task_label=task_label,
        at=at,
    )


_CounterKey = tuple[str, str, str, str, str, str, str]


def _write_counter_buckets(
    db: Database,
    buckets: Mapping[_CounterKey, int],
    *,
    busy_timeout_ms: int = 200,
) -> None:
    """Persist aggregated counter buckets in one short transaction."""
    if not buckets:
        return
    with db.transaction(busy_timeout_ms=busy_timeout_ms) as conn:
        pseudonyms: dict[str, str] = {}
        for key, count in buckets.items():
            (
                day,
                namespace,
                operation,
                status,
                latency_bucket,
                byte_bucket,
                task_label,
            ) = key
            pseudonym = ""
            if task_label:
                pseudonym = pseudonyms.get(task_label, "")
                if not pseudonym:
                    pseudonym = pseudonymize_task(conn, task_label)
                    pseudonyms[task_label] = pseudonym
            _increment_counter(
                conn,
                day=day,
                namespace=namespace,
                operation=operation,
                status=status,
                latency_bucket=latency_bucket,
                byte_bucket=byte_bucket,
                task_pseudonym=pseudonym,
                count=count,
            )


class TelemetryBuffer:
    """Thread-safe in-memory aggregation for aggregate-only counters.

    Request threads add counter buckets under a lock instead of opening a
    SQLite write transaction per request. The service flushes the buffer
    periodically, on statistics reads, and on clean shutdown. A best-effort
    flush uses a short busy timeout and re-queues its buckets on failure so a
    locked writer degrades refresh latency instead of failing requests.
    """

    def __init__(
        self,
        *,
        flush_interval_s: float = 2.0,
        max_pending_events: int = 4096,
        max_pending_buckets: int = 1024,
    ) -> None:
        self.flush_interval_s = max(0.001, float(flush_interval_s))
        self.max_pending_events = max(1, int(max_pending_events))
        self.max_pending_buckets = max(1, int(max_pending_buckets))
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._buckets: dict[_CounterKey, int] = {}
        self._pending_events = 0
        self._pending_since: float | None = None
        self._backoff_until = 0.0
        self._retry_interval_s = self.flush_interval_s
        self._flush_failures = 0
        self._dropped_events = 0

    @property
    def pending_events(self) -> int:
        with self._lock:
            return self._pending_events

    @property
    def pending_buckets(self) -> int:
        with self._lock:
            return len(self._buckets)

    @property
    def dropped_events(self) -> int:
        with self._lock:
            return self._dropped_events

    @property
    def flush_failures(self) -> int:
        with self._lock:
            return self._flush_failures

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._buckets)

    def should_flush(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            if not self._buckets:
                return False
            if current < self._backoff_until:
                return False
            if self._pending_events >= self.max_pending_events:
                return True
            if len(self._buckets) >= self.max_pending_buckets:
                return True
            return self._pending_since is not None and current - self._pending_since >= self.flush_interval_s

    def add_counter(
        self,
        *,
        namespace: str,
        operation: str,
        status: str,
        day: str | date | datetime | None = None,
        at: datetime | float | None = None,
        latency_ms: float | None = None,
        bytes_len: int | None = None,
        task_label: str | None = None,
        count: int = 1,
        now: float | None = None,
    ) -> bool:
        """Aggregate one counter increment in memory."""
        if count < 0:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "counter increment must not be negative")
        resolved_at = _now(at)
        resolved_day = _resolve_day(day, resolved_at)
        namespace_text = str(namespace).strip()
        if not namespace_text or len(namespace_text.encode("utf-8")) > 128:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "namespace must be a bounded non-empty value")
        operation_token = _validate_token(operation, "operation")
        status_token = _validate_token(status, "status")
        label = str(task_label) if task_label else ""
        if len(label) > 1024:
            label = label[:1024]
        key: _CounterKey = (
            resolved_day,
            namespace_text,
            operation_token.lower(),
            status_token.lower(),
            bucket_latency(latency_ms),
            bucket_bytes(bytes_len),
            label,
        )
        current = time.monotonic() if now is None else float(now)
        increment = int(count)
        with self._lock:
            existing = self._buckets.get(key)
            if existing is None and len(self._buckets) >= self.max_pending_buckets * 2:
                self._dropped_events += increment
                return False
            if self._pending_events >= self.max_pending_events * 2:
                self._dropped_events += increment
                return False
            self._buckets[key] = (existing or 0) + increment
            self._pending_events += increment
            if self._pending_since is None:
                self._pending_since = current
        return True

    def add_retrieval(
        self,
        *,
        session: Any,
        operation: str,
        namespace: str | None = None,
        returned_count: int = 0,
        filtered_reason: str | None = None,
        bytes_len: int | None = None,
        latency_ms: float | None = None,
        semantic_used: bool = False,
        backend: str = "fts5",
        status: str | None = None,
        task_label: str | None = None,
        at: datetime | float | None = None,
        now: float | None = None,
    ) -> bool:
        """Aggregate one retrieval-funnel event like :func:`record_retrieval`."""
        op = str(operation).strip().lower()
        if op not in _ALLOWED_OPERATIONS:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"unknown retrieval operation: {operation!r}")
        resolved_namespace = namespace
        if resolved_namespace is None:
            grants = getattr(session, "grants", ()) or ()
            names = sorted({str(grant.namespace) for grant in grants})
            if "shared" in names:
                resolved_namespace = "shared"
            elif names:
                resolved_namespace = names[0]
            else:
                resolved_namespace = "shared"
        if status is None:
            if op == "filtered" and filtered_reason:
                status = filtered_reason
            elif semantic_used:
                status = "semantic"
            else:
                status = "ok"
        if filtered_reason is not None:
            candidate = str(filtered_reason).strip().lower()
            status = candidate if _TOKEN_RE.match(candidate) else "other"
        del returned_count, backend
        return self.add_counter(
            namespace=resolved_namespace,
            operation=op,
            status=status,
            latency_ms=latency_ms,
            bytes_len=bytes_len,
            task_label=task_label,
            at=at,
            now=now,
        )

    def flush(
        self,
        db: Database,
        *,
        busy_timeout_ms: int = 200,
        force: bool = False,
        now: float | None = None,
    ) -> bool:
        """Write pending buckets in one short transaction.

        ``False`` means a flush was skipped because of concurrent or busy state
        and the buckets remain buffered; ``True`` means there was nothing to
        write or the write succeeded.
        """
        current = time.monotonic() if now is None else float(now)
        if not self._flush_lock.acquire(blocking=False):
            return False
        try:
            with self._lock:
                if not self._buckets:
                    return True
                if not force and current < self._backoff_until:
                    return False
                buckets = dict(self._buckets)
                drained_events = self._pending_events
                self._buckets = {}
                self._pending_events = 0
                self._pending_since = None
            try:
                _write_counter_buckets(db, buckets, busy_timeout_ms=busy_timeout_ms)
            except Exception:
                with self._lock:
                    for key, value in buckets.items():
                        self._buckets[key] = self._buckets.get(key, 0) + value
                    self._pending_events += drained_events
                    self._pending_since = current
                    self._backoff_until = current + self._retry_interval_s
                    self._flush_failures += 1
                return False
            with self._lock:
                self._backoff_until = 0.0
            return True
        finally:
            self._flush_lock.release()


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def _rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.DatabaseError:
        return []


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


def _parse_json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if not isinstance(value, str) or not value:
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed]


def _safe_label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "unspecified"
    if len(text) > 64 or not _SAFE_LABEL_RE.match(text):
        return "other"
    return text


def _normalize_task_label(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(str(value).split()).casefold()
    return cleaned or None


def _agent_root(agents: Mapping[str, Mapping[str, Any]], agent_id: str) -> str:
    row = agents.get(agent_id)
    if row is not None and row.get("root_agent_id"):
        return str(row["root_agent_id"])
    return agent_id


def _agent_namespaces(conn: sqlite3.Connection, agent_id: str, at: datetime) -> set[str]:
    rows = _rows(
        conn,
        "SELECT namespace FROM grants WHERE agent_id = ? AND revoked_at IS NULL "
        "AND (expires_at IS NULL OR expires_at > ?)",
        (agent_id, iso(at)),
    )
    return {str(row["namespace"]) for row in rows}


def compute_memory_stats(
    db: Database,
    *,
    days: int = 30,
    namespaces: Sequence[str] | None = None,
    now: datetime | float | None = None,
    min_group: int = 5,
    labels: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return read-only, redacted knowledge statistics for the operator."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 365:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "days must be an integer between 1 and 365")
    if isinstance(min_group, bool) or not isinstance(min_group, int) or min_group < 1:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "min_group must be a positive integer")
    resolved_now = _now(now)
    cutoff = resolved_now - timedelta(days=days)
    cutoff_iso = iso(cutoff)
    cutoff_day = cutoff.date().isoformat()

    requested: list[str] | None = None
    if namespaces is not None:
        cleaned = [str(item).strip() for item in namespaces if str(item).strip()]
        requested = list(dict.fromkeys(cleaned))

    with db.read_transaction() as conn:
        existing_namespaces = [
            str(row["name"]) for row in _rows(conn, "SELECT name FROM namespaces ORDER BY name")
        ]
        if requested is not None:
            selected = sorted(name for name in set(requested) if name in existing_namespaces)
        else:
            selected = existing_namespaces
        selected_set = set(selected)

        agent_rows = _rows(
            conn,
            "SELECT agent_id, root_agent_id, model, provider, task FROM agents",
        )
        agents: dict[str, dict[str, Any]] = {
            str(row["agent_id"]): {
                "root_agent_id": str(row["root_agent_id"]),
                "model": row["model"],
                "provider": row["provider"],
                "task": row["task"],
            }
            for row in agent_rows
        }
        agents_by_root: dict[str, list[str]] = {}
        for agent_id, data in agents.items():
            agents_by_root.setdefault(str(data["root_agent_id"]), []).append(agent_id)
            agents_by_root.setdefault(agent_id, []).append(agent_id)

        def revision_namespaces(revision_ids: Sequence[str]) -> set[str]:
            if not revision_ids:
                return set()
            placeholders = ",".join("?" for _ in revision_ids)
            rows = _rows(
                conn,
                f"SELECT DISTINCT e.namespace FROM entry_revisions r "
                f"JOIN entries e ON e.entry_id = r.entry_id "
                f"WHERE r.revision_id IN ({placeholders})",
                tuple(revision_ids),
            )
            return {str(row["namespace"]) for row in rows}

        def outcome_visible(root: str, agent_id: str, revision_ids: Sequence[str]) -> bool:
            if requested is None:
                return True
            found = revision_namespaces(revision_ids)
            if found:
                return bool(found & selected_set)
            grants = _agent_namespaces(conn, agent_id, resolved_now) | _agent_namespaces(
                conn, root, resolved_now
            )
            return bool(grants & selected_set)

        outcome_rows = _rows(
            conn,
            "SELECT outcome_id, agent_id, task_label, outcome, revision_ids, created_at "
            "FROM task_outcomes WHERE created_at >= ?",
            (cutoff_iso,),
        )
        family_outcomes: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        family_namespace: dict[tuple[str, str], set[str]] = {}
        for row in outcome_rows:
            agent_id = str(row["agent_id"])
            root = _agent_root(agents, agent_id)
            label = _normalize_task_label(None if row["task_label"] is None else str(row["task_label"]))
            family_key = (root, label or f"#agent:{agent_id}")
            revision_ids = _parse_json_list(row["revision_ids"])
            if not outcome_visible(root, agent_id, revision_ids):
                continue
            family_outcomes.setdefault(family_key, []).append(dict(row))
            namespaces_found = revision_namespaces(revision_ids)
            if not namespaces_found:
                namespaces_found = _agent_namespaces(conn, agent_id, resolved_now) | _agent_namespaces(
                    conn, root, resolved_now
                )
            family_namespace.setdefault(family_key, set()).update(namespaces_found)

        completed_keys = {
            family_key
            for family_key, entries in family_outcomes.items()
            if any(str(entry["outcome"]).lower() in {"success", "failure"} for entry in entries)
        }
        unknown_outcome_keys = set(family_outcomes) - completed_keys

        # Substantive capture: outcome-linked revisions, authored revisions,
        # corroborations, or checkpoint audit actions by the task family.
        substantive_keys: set[tuple[str, str]] = set()
        family_revision_ids: dict[tuple[str, str], set[str]] = {}
        family_authored: dict[tuple[str, str], set[str]] = {}
        for family_key, entries in family_outcomes.items():
            ids: set[str] = set()
            for entry in entries:
                ids.update(_parse_json_list(entry["revision_ids"]))
            family_revision_ids[family_key] = ids
            root = family_key[0]
            member_ids = agents_by_root.get(root, [root])
            placeholders = ",".join("?" for _ in member_ids)
            authored_rows = _rows(
                conn,
                f"SELECT r.revision_id, e.namespace FROM entry_revisions r "
                f"JOIN entries e ON e.entry_id = r.entry_id "
                "WHERE r.created_at >= ? AND (r.author_root_id = ? OR "
                f"r.author_agent_id IN ({placeholders}))",
                (cutoff_iso, root, *member_ids),
            )
            authored = {
                str(row["revision_id"])
                for row in authored_rows
                if requested is None or str(row["namespace"]) in selected_set
            }
            family_authored[family_key] = authored
            if ids or authored:
                substantive_keys.add(family_key)
            if _table_exists(conn, "revision_corroborations") and selected:
                namespace_placeholders = ",".join("?" for _ in selected)
                corroborated = _rows(
                    conn,
                    "SELECT c.corroboration_id FROM revision_corroborations c "
                    "JOIN entry_revisions r ON r.revision_id = c.revision_id "
                    "JOIN entries e ON e.entry_id = r.entry_id "
                    "WHERE c.created_at >= ? AND (c.author_root_id = ? OR c.author_agent_id IN "
                    f"({placeholders})) AND e.namespace IN ({namespace_placeholders})",
                    (cutoff_iso, root, *member_ids, *sorted(selected)),
                )
            else:
                corroborated = []
            if corroborated:
                substantive_keys.add(family_key)
            audit_rows = _rows(
                conn,
                f"SELECT action, details FROM audit_events WHERE ts >= ? "
                f"AND actor_agent_id IN ({placeholders})",
                (cutoff_iso, *member_ids),
            )
            for audit_row in audit_rows:
                action = str(audit_row["action"])
                if action not in _SUBSTANTIVE_AUDIT_ACTIONS:
                    continue
                if action == "checkpoint.capture":
                    details = _parse_json_map(audit_row["details"])
                    actions = details.get("actions")
                    if (
                        isinstance(actions, list)
                        and actions
                        and all(str(item).lower() == "duplicate" for item in actions)
                    ):
                        continue
                substantive_keys.add(family_key)
                break

        completed_families = len(completed_keys)
        substantive_families = len(completed_keys & substantive_keys)
        coverage: float | int | str = (
            "unknown" if completed_families == 0 else substantive_families / completed_families
        )

        registered_unfinished: set[tuple[str, str]] = set()
        for agent_id, data in agents.items():
            task_label = _normalize_task_label(None if data.get("task") is None else str(data["task"]))
            if task_label is None:
                continue
            root = _agent_root(agents, agent_id)
            key = (root, task_label)
            if key not in completed_keys and (
                requested is None or (_agent_namespaces(conn, agent_id, resolved_now) & selected_set)
            ):
                registered_unfinished.add(key)
        unfinished_keys = registered_unfinished | unknown_outcome_keys
        capture_coverage = {
            "completed_families": completed_families,
            "families_with_substantive_capture": substantive_families,
            "coverage": coverage,
            "unfinished": {"families": len(unfinished_keys)},
            "unfinished_families": len(unfinished_keys),
            "denominator": "completed task families (success or failure outcome)",
        }

        # Write distribution.
        per_family_counts: list[float] = []
        for completed_key in completed_keys:
            unique_ids = set(family_revision_ids.get(completed_key, set()))
            authored = set(family_authored.get(completed_key, set()))
            if not unique_ids and authored:
                unique_ids = authored
            per_family_counts.append(float(len(unique_ids)))
        median_obs = statistics.median(per_family_counts) if per_family_counts else None
        p95_obs = _percentile(per_family_counts, 0.95)
        kind_histogram: dict[str, int] = {}
        if selected:
            placeholders = ",".join("?" for _ in selected)
            for row in _rows(
                conn,
                f"SELECT r.kind, r.content_hash FROM entry_revisions r "
                f"JOIN entries e ON e.entry_id = r.entry_id "
                f"WHERE r.created_at >= ? AND e.namespace IN ({placeholders})",
                (cutoff_iso, *selected),
            ):
                kind = str(row["kind"])
                kind_histogram[kind] = kind_histogram.get(kind, 0) + 1
            duplicate_counter = sum(
                max(0, int(row["n"]) - 1)
                for row in _rows(
                    conn,
                    "SELECT COUNT(*) AS n FROM entry_revisions r "
                    "JOIN entries e ON e.entry_id = r.entry_id "
                    f"WHERE r.created_at >= ? AND e.namespace IN ({placeholders}) "
                    "GROUP BY r.content_hash HAVING COUNT(*) > 1",
                    (cutoff_iso, *selected),
                )
            )
            corrections = sum(
                int(row["n"])
                for row in _rows(
                    conn,
                    "SELECT COUNT(*) AS n FROM provenance_edges p "
                    "JOIN entry_revisions r ON r.revision_id = p.from_revision_id "
                    "JOIN entries e ON e.entry_id = r.entry_id "
                    f"WHERE p.created_at >= ? AND p.relation IN ('corrects','supersedes','contradicts') "
                    f"AND e.namespace IN ({placeholders})",
                    (cutoff_iso, *selected),
                )
            )
        else:
            duplicate_counter = 0
            corrections = 0
        counter_rows = _rows(
            conn,
            "SELECT day, namespace, operation, status, latency_bucket, byte_bucket, "
            "task_pseudonym, count FROM counters WHERE day >= ?",
            (cutoff_day,),
        )
        scoped_counters = [row for row in counter_rows if str(row["namespace"]) in selected_set]
        budget_failures = sum(
            int(row["count"])
            for row in scoped_counters
            if "budget" in str(row["status"]).lower() or "budget" in str(row["operation"]).lower()
        )
        permission_failures = sum(
            int(row["count"])
            for row in scoped_counters
            if str(row["status"]).lower()
            in {"forbidden", "permission_denied", "auth_required", "session_expired"}
            or "permission" in str(row["status"]).lower()
            or str(row["status"]).lower().startswith("auth")
        )
        write_distribution = {
            "median_unique_observations_per_task": median_obs,
            "p95_unique_observations_per_task": p95_obs,
            "kind_histogram": dict(sorted(kind_histogram.items())),
            "exact_duplicates": int(duplicate_counter),
            "corrections": int(corrections),
            "budget_failures": int(budget_failures),
            "permission_failures": int(permission_failures),
            "denominator": "completed task families",
        }

        # Review health.
        pending_age: dict[str, int] = {"lt_1d": 0, "1d_7d": 0, "7d_30d": 0, "ge_30d": 0}
        importance_histogram: dict[str, int] = {str(i): 0 for i in range(1, 6)}
        exhausted = 0
        oldest_age: float | None = None
        if selected:
            placeholders = ",".join("?" for _ in selected)
            pending_rows = _rows(
                conn,
                "SELECT j.job_id, j.state, j.created_at, COALESCE(p.importance, 3) AS importance "
                "FROM review_jobs j JOIN entries e ON e.entry_id = j.entry_id "
                "LEFT JOIN revision_policy p ON p.revision_id = j.revision_id "
                f"WHERE e.namespace IN ({placeholders}) AND j.state IN ('queued','leased','exhausted')",
                tuple(selected),
            )
            for row in pending_rows:
                state = str(row["state"])
                if state == "exhausted":
                    exhausted += 1
                else:
                    try:
                        created = parse_iso(str(row["created_at"]))
                    except ValueError:
                        continue
                    age = max(0.0, (resolved_now - created).total_seconds())
                    oldest_age = age if oldest_age is None else max(oldest_age, age)
                    days_age = age / 86400.0
                    if days_age < 1:
                        pending_age["lt_1d"] += 1
                    elif days_age < 7:
                        pending_age["1d_7d"] += 1
                    elif days_age < 30:
                        pending_age["7d_30d"] += 1
                    else:
                        pending_age["ge_30d"] += 1
                importance = int(row["importance"])
                importance_key = str(min(5, max(1, importance)))
                importance_histogram[importance_key] = importance_histogram.get(importance_key, 0) + 1
            delays: list[float] = []
            published_rows = _rows(
                conn,
                "SELECT r.created_at, r.last_verified_at, r.author_agent_id, r.author_root_id, "
                "r.revision_id FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id "
                f"WHERE e.namespace IN ({placeholders}) AND r.lifecycle = 'published' "
                "AND r.last_verified_at IS NOT NULL AND r.created_at >= ?",
                (*selected, cutoff_iso),
            )
            independent = 0
            total_reviews = 0
            for row in published_rows:
                try:
                    created = parse_iso(str(row["created_at"]))
                    verified = parse_iso(str(row["last_verified_at"]))
                except ValueError:
                    continue
                delay = max(0.0, (verified - created).total_seconds())
                delays.append(delay)
                reviews = _rows(
                    conn,
                    "SELECT reviewer_agent_id, reviewer_root_id FROM reviews WHERE revision_id = ?",
                    (str(row["revision_id"]),),
                )
                total_reviews += len(reviews)
                for review in reviews:
                    if str(review["reviewer_root_id"]) != str(row["author_root_id"]) and str(
                        review["reviewer_agent_id"]
                    ) != str(row["author_agent_id"]):
                        independent += 1
            independence_ratio: float | str = independent / total_reviews if total_reviews else "unknown"
        else:
            delays = []
            independent = 0
            total_reviews = 0
            independence_ratio = "unknown"
        review_health = {
            "pending_by_age": pending_age,
            "pending_by_importance": importance_histogram,
            "oldest_eligible_age_s": oldest_age,
            "exhausted_queue": exhausted,
            "publication_delay_s": {
                "median": statistics.median(delays) if delays else None,
                "p95": _percentile(delays, 0.95),
                "samples": len(delays),
            },
            "contributor_independence": {
                "independent_reviews": independent,
                "total_reviews": total_reviews,
                "ratio": independence_ratio,
            },
        }

        # Retrieval funnel.
        funnel_counts: dict[str, int] = {
            "reads": 0,
            "matches": 0,
            "returned": 0,
            "expanded": 0,
            "used": 0,
            "helpful": 0,
            "misleading": 0,
            "never_returned": 0,
        }
        filtered_reasons: dict[str, int] = {}
        operation_map = {
            "read": "reads",
            "match": "matches",
            "returned": "returned",
            "expanded": "expanded",
            "used": "used",
            "helpful": "helpful",
            "misleading": "misleading",
            "never_returned": "never_returned",
        }
        for row in scoped_counters:
            operation = str(row["operation"]).lower()
            count = int(row["count"])
            if operation == "filtered":
                reason = str(row["status"]).lower()
                filtered_reasons[reason] = filtered_reasons.get(reason, 0) + count
            elif operation in operation_map:
                funnel_key = operation_map[operation]
                funnel_counts[funnel_key] += count
        feedback_categories: dict[str, int] = {}
        if selected:
            placeholders = ",".join("?" for _ in selected)
            for row in _rows(
                conn,
                "SELECT category, COUNT(DISTINCT feedback_id) AS n FROM feedback "
                f"WHERE created_at >= ? AND namespace IN ({placeholders}) GROUP BY category",
                (cutoff_iso, *selected),
            ):
                feedback_categories[str(row["category"]).lower()] = int(row["n"])
        helpful_canonical = feedback_categories.get("helpful", 0)
        misleading_canonical = feedback_categories.get("misleading", 0)
        funnel_counts["helpful"] = max(funnel_counts["helpful"], helpful_canonical)
        funnel_counts["misleading"] = max(funnel_counts["misleading"], misleading_canonical)
        feedback_total = sum(feedback_categories.values())
        funnel_counts["used"] = max(
            funnel_counts["used"],
            feedback_categories.get("helpful", 0) + feedback_categories.get("essential", 0),
        )
        retrieval_funnel = {
            "reads": funnel_counts["reads"],
            "matches": funnel_counts["matches"],
            "filtered": {
                "total": sum(filtered_reasons.values()),
                "reasons": dict(sorted(filtered_reasons.items())),
            },
            "returned": funnel_counts["returned"],
            "expanded": funnel_counts["expanded"],
            "used": funnel_counts["used"],
            "helpful": funnel_counts["helpful"],
            "misleading": funnel_counts["misleading"],
            "never_returned": funnel_counts["never_returned"],
            "feedback_total": feedback_total,
            "exposure": {
                "reads": funnel_counts["reads"],
                "matches": funnel_counts["matches"],
                "returned": funnel_counts["returned"],
            },
            "use": {
                "expanded": funnel_counts["expanded"],
                "used": funnel_counts["used"],
                "helpful": funnel_counts["helpful"],
                "misleading": funnel_counts["misleading"],
            },
            "exposure_vs_use": "exposure counts reads/matches/returned; use counts expanded/used/feedback",
        }

        # Cost and latency.
        byte_buckets: dict[str, int] = {}
        latency_buckets: dict[str, int] = {}
        total_calls = 0
        errors = 0
        for row in scoped_counters:
            count = int(row["count"])
            total_calls += count
            byte_bucket = str(row["byte_bucket"])
            latency_bucket = str(row["latency_bucket"])
            byte_buckets[byte_bucket] = byte_buckets.get(byte_bucket, 0) + count
            latency_buckets[latency_bucket] = latency_buckets.get(latency_bucket, 0) + count
            status = str(row["status"]).lower()
            if any(marker in status for marker in _ERROR_STATUSES):
                errors += count
        estimated_bytes = sum(
            count * _BYTE_MIDPOINTS.get(bucket, 0) for bucket, count in byte_buckets.items()
        )
        estimated_tokens = math.ceil(estimated_bytes / 4) if estimated_bytes else 0
        latency_samples: list[float] = []
        for bucket, count in latency_buckets.items():
            midpoint = _LATENCY_MIDPOINTS.get(bucket)
            if midpoint is not None:
                latency_samples.extend([midpoint] * count)
        p50 = _percentile(latency_samples, 0.50)
        p95 = _percentile(latency_samples, 0.95)
        p99 = _percentile(latency_samples, 0.99)
        calls_per_task: float | str = (
            total_calls / completed_families if completed_families > 0 else "unknown"
        )
        index_lag_s: float | None = None
        if _table_exists(conn, "outbox"):
            oldest_outbox = _rows(
                conn,
                "SELECT created_at FROM outbox WHERE status IN ('pending','leased') "
                "ORDER BY created_at ASC LIMIT 1",
            )
            if oldest_outbox:
                try:
                    created = parse_iso(str(oldest_outbox[0]["created_at"]))
                    index_lag_s = max(0.0, (resolved_now - created).total_seconds())
                except ValueError:
                    index_lag_s = None
        stale_generations = 0
        if _table_exists(conn, "index_generations"):
            stale_row = conn.execute(
                "SELECT COUNT(*) AS n FROM index_generations WHERE state IN ('stale','failed','building')"
            ).fetchone()
            stale_generations = int(stale_row["n"]) if stale_row is not None else 0
        cost = {
            "serialized_bytes": int(estimated_bytes),
            "serialized_bytes_estimated": True,
            "byte_buckets": dict(sorted(byte_buckets.items())),
            "estimated_tokens": estimated_tokens,
            "measured_tokens": "unknown",
            "token_estimate_method": "ceil(utf8_bytes/4)",
            "token_estimate_note": (
                "estimated from serialized byte buckets; no local tokenizer measurement recorded"
            ),
            "calls_per_task": calls_per_task,
            "total_calls": total_calls,
            "p50_latency_ms": p50,
            "p95_latency_ms": p95,
            "p99_latency_ms": p99,
            "latency_ms": {
                "p50": p50,
                "p95": p95,
                "p99": p99,
                "method": "bucket_midpoint_estimate",
                "buckets": dict(sorted(latency_buckets.items())),
            },
            "index_lag_s": index_lag_s,
            "stale_index_generations": stale_generations,
            "error_rate": (errors / total_calls) if total_calls else 0.0,
            "errors": errors,
        }

        # Client-reported label breakdowns with small-group suppression.
        suppressed_groups = 0
        label_groups: dict[str, dict[str, int]] = {"model": {}, "provider": {}}
        for completed_key in completed_keys:
            root = completed_key[0]
            member_ids = agents_by_root.get(root, [root])
            primary = agents.get(root) or agents.get(member_ids[0]) if member_ids else None
            if primary is None:
                continue
            for field in ("model", "provider"):
                value = _safe_label(primary.get(field))
                label_bucket = label_groups[field]
                label_bucket[value] = label_bucket.get(value, 0) + 1
        visible_labels: dict[str, dict[str, int]] = {"model": {}, "provider": {}}
        for field, groups in label_groups.items():
            for value, count in groups.items():
                if count < min_group:
                    suppressed_groups += 1
                    continue
                visible_labels[field][value] = count
        pseudonym_groups: dict[str, int] = {}
        for row in scoped_counters:
            pseudonym = str(row["task_pseudonym"])
            if not pseudonym:
                continue
            pseudonym_groups[pseudonym] = pseudonym_groups.get(pseudonym, 0) + int(row["count"])
        visible_pseudonyms: dict[str, int] = {}
        for pseudonym, count in pseudonym_groups.items():
            if count < min_group:
                suppressed_groups += 1
                continue
            visible_pseudonyms[pseudonym] = count
        namespace_breakdowns: dict[str, dict[str, int]] = {}
        if selected:
            placeholders = ",".join("?" for _ in selected)
            for row in _rows(
                conn,
                f"SELECT e.namespace, COUNT(DISTINCT e.entry_id) AS entries, "
                f"COUNT(DISTINCT r.revision_id) AS revisions FROM entries e "
                f"LEFT JOIN entry_revisions r ON r.entry_id = e.entry_id "
                f"WHERE e.namespace IN ({placeholders}) GROUP BY e.namespace ORDER BY e.namespace",
                tuple(selected),
            ):
                namespace_breakdowns[str(row["namespace"])] = {
                    "entries": int(row["entries"]),
                    "revisions": int(row["revisions"]),
                }
        breakdowns = {
            "by_namespace": namespace_breakdowns,
            "client_labels": {
                "trust": "unverified_client_reported",
                "model": dict(sorted(visible_labels["model"].items())),
                "provider": dict(sorted(visible_labels["provider"].items())),
            },
            "by_task_pseudonym": dict(sorted(visible_pseudonyms.items())),
            "min_group": min_group,
            "suppressed_groups": suppressed_groups,
        }

        def label_metric(name: str) -> dict[str, Any]:
            if labels and isinstance(labels.get(name), Mapping):
                supplied = labels[name]
                return {
                    "status": "provided",
                    "value": supplied.get("value"),
                    "source": "operator_labeled_artifacts",
                    "definition": supplied.get("definition", name),
                }
            return {
                "status": "unknown",
                "value": None,
                "reason": "no authorized labelled artifacts supplied",
            }

        metrics = {
            "capture_coverage": capture_coverage,
            "write_distribution": write_distribution,
            "review_health": review_health,
            "retrieval_funnel": retrieval_funnel,
            "cost": cost,
            "repeated_investigation": label_metric("repeated_investigation"),
            "capture_recall": label_metric("capture_recall"),
        }

    return {
        "window_days": days,
        "generated_at": iso(resolved_now),
        "namespaces": selected,
        "metrics": metrics,
        "breakdowns": breakdowns,
        "suppressed_groups": suppressed_groups,
        "client_labels_unverified": True,
        "labels_note": "model, provider and task-class labels are client-reported and unverified",
        "warnings": [
            "Client-reported labels are unverified.",
            "Small cross-user groups are suppressed.",
            "Repeated-investigation and capture-recall metrics are unknown without authorized labels.",
        ],
    }


def _parse_json_map(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def render_human(stats: Mapping[str, Any]) -> str:
    """Render a deterministic human-readable statistics report."""
    metrics = stats.get("metrics", {})
    if not isinstance(metrics, Mapping):
        metrics = {}
    coverage = metrics.get("capture_coverage", {})
    if not isinstance(coverage, Mapping):
        coverage = {}
    write = metrics.get("write_distribution", {})
    if not isinstance(write, Mapping):
        write = {}
    review = metrics.get("review_health", {})
    if not isinstance(review, Mapping):
        review = {}
    funnel = metrics.get("retrieval_funnel", {})
    if not isinstance(funnel, Mapping):
        funnel = {}
    cost = metrics.get("cost", {})
    if not isinstance(cost, Mapping):
        cost = {}
    lines = [
        "knowlageMCP knowledge statistics",
        f"window: {stats.get('window_days', '-')} day(s)",
        f"generated at: {stats.get('generated_at', '-')}",
        f"namespaces: {', '.join(str(item) for item in stats.get('namespaces', ())) or '(none)'}",
        f"suppressed groups: {stats.get('suppressed_groups', 0)}",
        "",
        "capture coverage",
        f"  completed families: {coverage.get('completed_families', '-')}",
        f"  with substantive capture: {coverage.get('families_with_substantive_capture', '-')}",
        f"  coverage: {coverage.get('coverage', 'unknown')}",
        f"  unfinished families: {coverage.get('unfinished_families', '-')}",
        "",
        "write distribution",
        "  median unique observations per task: "
        f"{write.get('median_unique_observations_per_task', 'unknown')}",
        f"  p95 unique observations per task: {write.get('p95_unique_observations_per_task', 'unknown')}",
        f"  exact duplicates: {write.get('exact_duplicates', 0)}",
        f"  corrections: {write.get('corrections', 0)}",
        f"  budget failures: {write.get('budget_failures', 0)}",
        f"  permission failures: {write.get('permission_failures', 0)}",
        f"  kinds: {json.dumps(write.get('kind_histogram', {}), sort_keys=True)}",
        "",
        "review health",
        f"  pending by age: {json.dumps(review.get('pending_by_age', {}), sort_keys=True)}",
        f"  pending by importance: {json.dumps(review.get('pending_by_importance', {}), sort_keys=True)}",
        f"  oldest eligible age (s): {review.get('oldest_eligible_age_s', 'none')}",
        f"  exhausted queue: {review.get('exhausted_queue', 0)}",
        f"  publication delay (s): {json.dumps(review.get('publication_delay_s', {}), sort_keys=True)}",
        "  contributor independence: "
        f"{json.dumps(review.get('contributor_independence', {}), sort_keys=True)}",
        "",
        "retrieval funnel",
        f"  reads: {funnel.get('reads', 0)}",
        f"  matches: {funnel.get('matches', 0)}",
        f"  filtered: {json.dumps(funnel.get('filtered', {}), sort_keys=True)}",
        f"  returned: {funnel.get('returned', 0)}",
        f"  expanded: {funnel.get('expanded', 0)}",
        f"  used: {funnel.get('used', 0)}",
        f"  helpful: {funnel.get('helpful', 0)}",
        f"  misleading: {funnel.get('misleading', 0)}",
        f"  never returned: {funnel.get('never_returned', 0)}",
        "",
        "cost",
        f"  serialized bytes: {cost.get('serialized_bytes', 'unknown')} (estimated)",
        f"  estimated tokens: {cost.get('estimated_tokens', 'unknown')}",
        f"  measured tokens: {cost.get('measured_tokens', 'unknown')}",
        f"  calls per task: {cost.get('calls_per_task', 'unknown')}",
        f"  latency p50/p95/p99 (ms): "
        f"{cost.get('p50_latency_ms', 'unknown')}/{cost.get('p95_latency_ms', 'unknown')}/"
        f"{cost.get('p99_latency_ms', 'unknown')}",
        f"  index lag (s): {cost.get('index_lag_s', 'none')}",
        f"  error rate: {cost.get('error_rate', 'unknown')}",
        "",
        "quality indicators",
        f"  repeated investigation: {json.dumps(metrics.get('repeated_investigation', {}), sort_keys=True)}",
        f"  capture recall: {json.dumps(metrics.get('capture_recall', {}), sort_keys=True)}",
    ]
    warnings = stats.get("warnings") or ()
    if warnings:
        lines.append("")
        lines.append("warnings")
        lines.extend(f"  - {warning}" for warning in warnings)
    return "\n".join(lines)


class MemoryStatsEngine:
    """Thin object wrapper used by the service and admin commands."""

    def __init__(self, db: Database, *, min_group: int = 5) -> None:
        self.db = db
        self.min_group = min_group

    def record_counter(self, conn: sqlite3.Connection, **kwargs: Any) -> None:
        record_counter(conn, **kwargs)

    def record_retrieval(self, conn: sqlite3.Connection, **kwargs: Any) -> None:
        record_retrieval(conn, **kwargs)

    def compute(
        self,
        *,
        days: int = 30,
        namespaces: Sequence[str] | None = None,
        now: datetime | float | None = None,
        min_group: int | None = None,
        labels: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return compute_memory_stats(
            self.db,
            days=days,
            namespaces=namespaces,
            now=now,
            min_group=self.min_group if min_group is None else min_group,
            labels=labels,
        )

    @staticmethod
    def render_human(stats: Mapping[str, Any]) -> str:
        return render_human(stats)


__all__ = [
    "BYTE_BUCKETS",
    "LATENCY_BUCKETS",
    "MemoryStatsEngine",
    "TelemetryBuffer",
    "bucket_bytes",
    "bucket_latency",
    "compute_memory_stats",
    "pseudonymize_task",
    "record_counter",
    "record_retrieval",
    "render_human",
]
