# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Background maintenance workers for outbox jobs, retention and evidence cleanup.

Workers lease one bounded batch of jobs, run handlers outside any writer
transaction, and complete or fail each job in a short transaction. Retries are
bounded with exponential backoff; duplicate execution is safe because job
payloads are idempotent and completion is conditional on the lease owner. No
network or model call ever runs while a database writer transaction is held.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from .db import Database, iso, utcnow
from .migrations import MAX_VERSION
from .ops import rebuild_topic_summary
from .policy import now_from

logger = logging.getLogger(__name__)

JobHandler = Callable[[dict[str, Any]], Any]
_OUTBOX_DONE_RETENTION = timedelta(days=30)
_BACKOFF_BASE_S = 60.0
_BACKOFF_MAX_S = 3600.0


def _as_datetime(value: datetime | float | None) -> datetime:
    if value is None:
        return utcnow()
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromtimestamp(float(value), tz=UTC)


def _parse_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


class BackgroundWorkers:
    """Idempotent maintenance loop and manual tick entrypoint for tests."""

    def __init__(
        self,
        config: Any,
        service: Any,
        *,
        poll_interval: float = 1.0,
        batch_size: int = 50,
        lease_seconds: int = 60,
        max_attempts: int = 5,
        evidence_grace_seconds: int = 3600,
        max_queue_size: int = 10000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self.service = service
        self.db: Database = service.db
        self.poll_interval = max(0.05, float(poll_interval))
        self.batch_size = max(1, int(batch_size))
        self.lease_seconds = max(1, int(lease_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.evidence_grace_seconds = max(0, int(evidence_grace_seconds))
        self.max_queue_size = max(1, int(max_queue_size))
        self.worker_id = f"wrk_{secrets.token_hex(6)}"
        service_clock = getattr(service, "_clock", None)
        self._clock: Callable[[], float] = clock or (service_clock if callable(service_clock) else time.time)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._tick_lock = threading.Lock()
        self._handlers: dict[str, JobHandler] = {
            "index.revision": self._handle_index_revision,
            "vector.index": self._handle_index_revision,
            "vector.update": self._handle_index_revision,
            "vector.delete": self._handle_vector_delete,
            "vector.remove": self._handle_vector_delete,
            "summary.rebuild": self._handle_summary_rebuild,
            "topic.rebuild": self._handle_summary_rebuild,
        }
        self.last_tick: dict[str, Any] = {}

    def _now(self, value: datetime | float | None = None) -> datetime:
        if value is not None:
            return _as_datetime(value)
        try:
            return now_from(self._clock)
        except Exception:
            return utcnow()

    # -- lifecycle -------------------------------------------------------
    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def start(self) -> BackgroundWorkers:
        with self._lifecycle_lock:
            if self.running:
                return self
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="knowlageMCP-workers", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        with self._lifecycle_lock:
            thread = self._thread
            self._stop.set()
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                # Never include job payloads or claim text in worker logs.
                logger.warning("background worker tick failed")
            if self._stop.wait(self.poll_interval):
                break

    def register_handler(self, operation: str, handler: JobHandler) -> None:
        self._handlers[str(operation)] = handler

    # -- handlers --------------------------------------------------------
    def _revision_entry(self, revision_id: str) -> str | None:
        if not revision_id:
            return None
        try:
            row = (
                self.db.connect()
                .execute("SELECT entry_id FROM entry_revisions WHERE revision_id = ?", (revision_id,))
                .fetchone()
            )
        except sqlite3.DatabaseError:
            return None
        return None if row is None else str(row["entry_id"])

    def _handle_index_revision(self, job: dict[str, Any]) -> None:
        revision_id = str(job.get("revision_id") or "")
        payload = _parse_payload(job.get("payload"))
        entry_id = str(payload.get("entry_id") or self._revision_entry(revision_id) or "")
        retrieval = getattr(self.service, "retrieval", None)
        if retrieval is None or not revision_id or not entry_id:
            return
        indexer = getattr(retrieval, "index_entry_revision", None)
        if callable(indexer):
            indexer(entry_id, revision_id)

    def _handle_vector_delete(self, job: dict[str, Any]) -> None:
        payload = _parse_payload(job.get("payload"))
        revision_id = str(job.get("revision_id") or "")
        entry_id = str(payload.get("entry_id") or self._revision_entry(revision_id) or "")
        retrieval = getattr(self.service, "retrieval", None)
        if retrieval is not None and entry_id:
            remover = getattr(retrieval, "remove_from_vector", None)
            if callable(remover):
                remover(entry_id)

    def _handle_summary_rebuild(self, job: dict[str, Any]) -> None:
        payload = _parse_payload(job.get("payload"))
        fallback_generation_id = str(job.get("generation_id") or "")
        topic_id = str(payload.get("topic_id") or fallback_generation_id.split(":", 1)[0])
        namespace = str(payload.get("namespace") or "")
        if not topic_id or not namespace:
            raise ValueError("summary rebuild job is missing topic identity")
        expected = payload.get("expected_generation")
        expected_generation = int(expected) if expected is not None else None
        topics = getattr(self.service, "topics", None)
        rebuild = getattr(topics, "rebuild_topic", None)
        if callable(rebuild):
            if expected_generation is None:
                rebuild(topic_id, namespace, worker_owner=self.worker_id)
            else:
                rebuild(
                    topic_id,
                    namespace,
                    worker_owner=self.worker_id,
                    expected_generation=expected_generation,
                )
            return
        now = self._now()
        with self.db.transaction() as conn:
            rebuild_topic_summary(
                conn,
                topic_id=topic_id,
                namespace=namespace,
                now=now,
                expected_generation=expected_generation,
            )

    # -- tick ------------------------------------------------------------
    def _enqueue_stale_topic_rebuilds(self, conn: sqlite3.Connection, now: datetime) -> int:
        if (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'summary_lines'"
            ).fetchone()
            is None
        ):
            return 0
        rows = conn.execute(
            "SELECT DISTINCT topic_id, namespace FROM summary_lines WHERE status = 'stale' "
            "ORDER BY topic_id LIMIT ?",
            (self.batch_size,),
        ).fetchall()
        enqueued = 0
        for row in rows:
            topic_id = str(row["topic_id"])
            namespace = str(row["namespace"])
            generation_row = conn.execute(
                "SELECT generation FROM topics WHERE topic_id = ?", (topic_id,)
            ).fetchone()
            expected_generation = (
                int(generation_row["generation"])
                if generation_row is not None and generation_row["generation"] is not None
                else 0
            )
            generation_id = f"{topic_id}:{expected_generation}"
            payload = json.dumps(
                {
                    "topic_id": topic_id,
                    "namespace": namespace,
                    "expected_generation": expected_generation,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            existing = conn.execute(
                "SELECT outbox_id, status FROM outbox WHERE operation = 'summary.rebuild' "
                "AND generation_id = ?",
                (generation_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["status"]) in {"done", "dead", "failed"}:
                    changed = conn.execute(
                        "UPDATE outbox SET payload = ?, status = 'pending', retry_count = 0, "
                        "next_attempt = ?, lease_owner = NULL, lease_expires_at = NULL, "
                        "updated_at = ? WHERE outbox_id = ?",
                        (payload, iso(now), iso(now), str(existing["outbox_id"])),
                    ).rowcount
                    enqueued += int(changed or 0)
                continue
            outbox_id = f"obx_{secrets.token_hex(12)}"
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO outbox
                    (outbox_id, operation, revision_id, generation_id, payload, status,
                     retry_count, next_attempt, lease_owner, lease_expires_at, created_at, updated_at)
                VALUES (?, 'summary.rebuild', NULL, ?, ?, 'pending', 0, ?, NULL, NULL, ?, ?)
                """,
                (outbox_id, generation_id, payload, iso(now), iso(now), iso(now)),
            )
            enqueued += int(cursor.rowcount or 0)
        return enqueued

    def tick(self, now: datetime | float | None = None) -> dict[str, Any]:
        """Run one bounded maintenance cycle; safe to call repeatedly."""
        if not self._tick_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "tick already running"}
        try:
            return self._tick(now)
        finally:
            self._tick_lock.release()

    def _tick(self, now: datetime | float | None) -> dict[str, Any]:
        at = self._now(now)
        counts: dict[str, Any] = {
            "outbox_reclaimed": 0,
            "outbox_leased": 0,
            "outbox_done": 0,
            "outbox_failed": 0,
            "outbox_dead": 0,
            "outbox_enqueued": 0,
            "outbox_pruned": 0,
            "task_notes_purged": 0,
            "change_events_purged": 0,
            "cursors_purged": 0,
            "orphan_evidence_deleted": 0,
            "topics_rebuilt": 0,
            "errors": 0,
        }
        tables = {
            str(row[0])
            for row in self.db.connect()
            .execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            .fetchall()
        }
        jobs: list[dict[str, Any]] = []
        if "outbox" in tables:
            with self.db.transaction() as conn:
                counts["outbox_reclaimed"] = int(
                    conn.execute(
                        "UPDATE outbox SET status = 'pending', lease_owner = NULL, "
                        "lease_expires_at = NULL, updated_at = ? "
                        "WHERE status = 'leased' AND "
                        "(lease_expires_at IS NULL OR lease_expires_at <= ?)",
                        (iso(at), iso(at)),
                    ).rowcount
                    or 0
                )
                counts["outbox_enqueued"] = self._enqueue_stale_topic_rebuilds(conn, at)
                # Bound the queue: excess oldest pending work is marked dead so
                # the outbox cannot grow without limit.
                pending_total_row = conn.execute(
                    "SELECT COUNT(*) AS n FROM outbox WHERE status = 'pending'"
                ).fetchone()
                pending_total = int(pending_total_row["n"]) if pending_total_row is not None else 0
                if pending_total > self.max_queue_size:
                    excess = pending_total - self.max_queue_size
                    excess_rows = conn.execute(
                        "SELECT outbox_id FROM outbox WHERE status = 'pending' "
                        "ORDER BY next_attempt ASC, created_at ASC LIMIT ?",
                        (excess,),
                    ).fetchall()
                    for row in excess_rows:
                        conn.execute(
                            "UPDATE outbox SET status = 'dead', lease_owner = NULL, "
                            "lease_expires_at = NULL, updated_at = ? WHERE outbox_id = ?",
                            (iso(at), str(row["outbox_id"])),
                        )
                        counts["outbox_dead"] += 1
                lease_expiry = iso(at + timedelta(seconds=self.lease_seconds))
                rows = conn.execute(
                    "SELECT outbox_id, operation, revision_id, generation_id, payload, "
                    "retry_count FROM outbox WHERE status = 'pending' AND next_attempt <= ? "
                    "ORDER BY next_attempt ASC, created_at ASC LIMIT ?",
                    (iso(at), self.batch_size),
                ).fetchall()
                for row in rows:
                    changed = conn.execute(
                        "UPDATE outbox SET status = 'leased', lease_owner = ?, "
                        "lease_expires_at = ?, updated_at = ? "
                        "WHERE outbox_id = ? AND status = 'pending'",
                        (self.worker_id, lease_expiry, iso(at), str(row["outbox_id"])),
                    ).rowcount
                    if not changed:
                        continue
                    counts["outbox_leased"] += 1
                    jobs.append(dict(row))
        for job in jobs:
            outbox_id = str(job["outbox_id"])
            operation = str(job["operation"])
            handler = self._handlers.get(operation)
            if handler is None:
                error: Exception | None = LookupError("no worker handler for operation")
            else:
                try:
                    handler(job)
                    error = None
                except Exception as exc:  # bounded retry below; never log payload
                    error = exc
            if error is None:
                with self.db.transaction() as conn:
                    changed = int(
                        conn.execute(
                            "UPDATE outbox SET status = 'done', lease_owner = NULL, "
                            "lease_expires_at = NULL, updated_at = ? "
                            "WHERE outbox_id = ? AND status = 'leased' AND lease_owner = ?",
                            (iso(at), outbox_id, self.worker_id),
                        ).rowcount
                        or 0
                    )
                    if changed:
                        counts["outbox_done"] += 1
            else:
                counts["errors"] += 1
                with self.db.transaction() as conn:
                    row = conn.execute(
                        "SELECT retry_count FROM outbox WHERE outbox_id = ?", (outbox_id,)
                    ).fetchone()
                    if row is None:
                        continue
                    retry_count = int(row["retry_count"]) + 1
                    dead = retry_count >= self.max_attempts
                    delay = min(
                        _BACKOFF_MAX_S,
                        _BACKOFF_BASE_S * (2 ** min(retry_count - 1, 6)),
                    )
                    next_attempt = iso(at + timedelta(seconds=0 if dead else delay))
                    changed = int(
                        conn.execute(
                            "UPDATE outbox SET status = ?, retry_count = ?, next_attempt = ?, "
                            "lease_owner = NULL, lease_expires_at = NULL, updated_at = ? "
                            "WHERE outbox_id = ? AND status = 'leased' AND lease_owner = ?",
                            (
                                "dead" if dead else "pending",
                                retry_count,
                                next_attempt,
                                iso(at),
                                outbox_id,
                                self.worker_id,
                            ),
                        ).rowcount
                        or 0
                    )
                    if changed:
                        if dead:
                            counts["outbox_dead"] += 1
                        else:
                            counts["outbox_failed"] += 1
        evidence: Any = None
        cleanup_plan: Any = None
        cleanup_fallback: Any = None
        with self.db.transaction() as conn:
            if "task_notes" in tables:
                counts["task_notes_purged"] = int(
                    conn.execute("DELETE FROM task_notes WHERE expires_at <= ?", (iso(at),)).rowcount or 0
                )
            if "change_events" in tables:
                from .knowledge import purge_expired_change_events

                limits = getattr(self.config, "limits", None)
                retention_s = int(getattr(limits, "change_event_retention_s", 30 * 86400))
                counts["change_events_purged"] = int(
                    purge_expired_change_events(conn, at, retention=timedelta(seconds=max(1, retention_s)))
                    or 0
                )
            if "change_cursors" in tables:
                counts["cursors_purged"] += int(
                    conn.execute("DELETE FROM change_cursors WHERE expires_at <= ?", (iso(at),)).rowcount or 0
                )
            for legacy_table, column in (
                ("watermark_handles", "expires_at"),
                ("page_snapshots", "expires_at"),
            ):
                if legacy_table in tables:
                    counts["cursors_purged"] += int(
                        conn.execute(
                            f'DELETE FROM "{legacy_table}" WHERE "{column}" <= ?', (iso(at),)
                        ).rowcount
                        or 0
                    )
            if "outbox" in tables:
                counts["outbox_pruned"] = int(
                    conn.execute(
                        "DELETE FROM outbox WHERE status IN ('done','dead') AND updated_at <= ?",
                        (iso(at - _OUTBOX_DONE_RETENTION),),
                    ).rowcount
                    or 0
                )
            evidence = getattr(self.service, "evidence", None)
            stage = getattr(evidence, "stage_orphaned_uploads", None)
            if callable(stage):
                try:
                    cleanup_plan = stage(conn, at, grace_seconds=self.evidence_grace_seconds)
                except sqlite3.DatabaseError:
                    counts["errors"] += 1
            else:
                cleanup = getattr(evidence, "cleanup_orphaned_uploads", None)
                if callable(cleanup):
                    cleanup_fallback = cleanup
        # Filesystem scans and unlinks run only after the writer transaction
        # commits, so a rollback never loses evidence still referenced by rows.
        if cleanup_plan is not None:
            finalize = getattr(evidence, "finalize_orphaned_uploads", None)
            if callable(finalize):
                try:
                    counts["orphan_evidence_deleted"] = int(
                        finalize(cleanup_plan, at, grace_seconds=self.evidence_grace_seconds) or 0
                    )
                except (OSError, sqlite3.DatabaseError):
                    counts["errors"] += 1
                    logger.warning(
                        "orphan evidence cleanup deferred: filesystem or database busy; "
                        "staged files remain for the next tick"
                    )
        elif cleanup_fallback is not None:
            try:
                counts["orphan_evidence_deleted"] = int(
                    cleanup_fallback(self.db.connect(), at, grace_seconds=self.evidence_grace_seconds) or 0
                )
            except (OSError, sqlite3.DatabaseError):
                counts["errors"] += 1
                logger.warning(
                    "orphan evidence cleanup failed: filesystem or database busy; "
                    "staged files remain for the next tick"
                )
        knowledge = getattr(self.service, "knowledge", None)
        flush = getattr(knowledge, "flush_pending_evidence_unlinks", None)
        if callable(flush):
            try:
                counts["orphan_evidence_deleted"] += int(flush() or 0)
            except (OSError, sqlite3.DatabaseError):
                counts["errors"] += 1
        counts["worker_id"] = self.worker_id
        counts["checked_at"] = iso(at)
        self.last_tick = dict(counts)
        return counts

    def diagnostics(self) -> dict[str, Any]:
        """Return lightweight worker queue diagnostics without content."""
        conn = self.db.connect()
        result: dict[str, Any] = {
            "worker_id": self.worker_id,
            "running": self.running,
            "schema_version": self.db.schema_version(),
            "schema_target": MAX_VERSION,
            "last_tick": dict(self.last_tick),
        }
        try:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM outbox GROUP BY status").fetchall()
            result["outbox"] = {str(row["status"]): int(row["n"]) for row in rows}
        except sqlite3.DatabaseError:
            result["outbox"] = {}
        return result


def manual_tick(config: Any, service: Any, *, now: datetime | float | None = None) -> dict[str, Any]:
    """Run one maintenance tick for tests or one-shot operator checks."""
    workers = BackgroundWorkers(config, service)
    return workers.tick(now)


__all__ = ["BackgroundWorkers", "JobHandler", "manual_tick"]
