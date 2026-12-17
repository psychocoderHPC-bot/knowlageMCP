# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase F ops diagnostics, admin helpers and background worker behavior."""

from __future__ import annotations

import json
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv
from knowlage_mcp import ops
from knowlage_mcp.db import iso, utcnow
from knowlage_mcp.knowledge import enqueue_outbox, link_revision_topics
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    Kind,
    SaveTaskNoteRequest,
    ServiceError,
)
from knowlage_mcp.workers import BackgroundWorkers, manual_tick


def _item(claim: str, title: str = "finding") -> CheckpointItem:
    return CheckpointItem(entry=EntryPayload(kind=Kind.OBSERVATION, title=title, claim=claim))


def test_ops_diagnostics_redacted_summary(env: ServiceEnv) -> None:
    env.service.memory_add(kind="observation", namespace="shared", text="SECRETCLAIM diagnostics", title="d")
    env.evidence.put(b"diagnostic evidence body", "text/plain")
    backup = env.service.backup_create()
    snapshot = Path(backup["path"])
    diagnostics = ops.diagnostics(env.service, verify_backup=True)
    assert diagnostics["redacted"] is True
    assert diagnostics["schema_up_to_date"] is True
    assert diagnostics["schema_version"] == env.db.schema_version()
    assert diagnostics["schema_version_target"] == env.db.schema_version()
    assert diagnostics["outbox"]["total"] >= 1
    assert "outbox_pending" in diagnostics["jobs"]
    assert "review_exhausted" in diagnostics["jobs"]
    assert diagnostics["exhausted_review_jobs"] == 0
    assert diagnostics["deletion_ledger_entries"] == 0
    assert isinstance(diagnostics["open_cursors"], int)
    assert diagnostics["db_epoch"] == env.db.database_epoch()
    assert diagnostics["hardened_identity"]["hardened"] is False
    assert diagnostics["integrations"]["enabled"] is False
    assert diagnostics["integrations"]["remote_embeddings_enabled"] is False
    assert diagnostics["integrations"]["remote_extraction_enabled"] is False
    assert diagnostics["backup"]["latest_snapshot"] == snapshot.name
    assert diagnostics["backup"]["manifest_version"] == 2
    assert diagnostics["backup"]["verified"] is True
    assert diagnostics["admin_socket"]["present"] is False
    blob = json.dumps(diagnostics, ensure_ascii=False, default=str)
    assert "SECRETCLAIM" not in blob
    assert "diagnostic evidence body" not in blob
    assert str(Path(env.config.storage.database)) not in blob
    assert str(snapshot) not in blob


def test_admin_helpers_stats_requeue_and_topic_rebuild(env: ServiceEnv) -> None:
    stats = ops.admin_knowledge_stats(env.service, {"days": 30, "namespaces": ["shared"]})
    assert stats["window_days"] == 30
    assert stats["namespaces"] == ["shared"]
    with pytest.raises(ServiceError) as bad_days:
        ops.admin_knowledge_stats(env.service, {"days": 0})
    assert bad_days.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(ServiceError) as missing_ns:
        ops.admin_knowledge_stats(env.service, {"days": 30, "namespaces": ["nope"]})
    assert missing_ns.value.code is ErrorCode.NOT_FOUND

    registration = env.register(label="writer")
    session = env.session(registration)
    captured = env.service.knowledge.capture_checkpoint(
        session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="requeue-key",
            items=(_item("requeue claim"),),
        ),
    )
    entry_id = captured.items[0].entry_id
    revision_id = captured.items[0].revision_id
    job = (
        env.db.connect()
        .execute("SELECT job_id FROM review_jobs WHERE revision_id = ?", (revision_id,))
        .fetchone()
    )
    assert job is not None
    job_id = str(job["job_id"])
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE review_jobs SET state = 'exhausted', attempts = 3, lease_owner = 'old', "
            "lease_id = 'old-lease' WHERE job_id = ?",
            (job_id,),
        )
    result = ops.admin_review_requeue(
        env.service,
        {"job_id": job_id, "reason": "new independent evidence ghp_abcdefghijklmnopqrstuvwxyz0123456789"},
    )
    assert result["requeued"] is True
    row = (
        env.db.connect()
        .execute(
            "SELECT state, attempts, lease_owner, lease_id, lease_expires_at FROM review_jobs "
            "WHERE job_id = ?",
            (job_id,),
        )
        .fetchone()
    )
    assert row["state"] == "queued"
    assert row["attempts"] == 0
    assert row["lease_owner"] is None
    assert row["lease_id"] is None
    audit = (
        env.db.connect()
        .execute("SELECT action, details FROM audit_events WHERE action LIKE '%requeue%'")
        .fetchone()
    )
    assert audit is not None
    assert audit["action"] == "review.requeue"
    assert "ghp_" not in str(audit["details"])
    with pytest.raises(ServiceError) as missing_job:
        ops.admin_review_requeue(env.service, {"job_id": "missing"})
    assert missing_job.value.code is ErrorCode.NOT_FOUND

    published = env.service.memory_add(
        kind="observation", namespace="shared", text="Topic summary statement body. Extra.", title="topic"
    )
    with env.db.transaction() as conn:
        linked = link_revision_topics(
            conn,
            revision_id=published.entry.revision_id,
            namespace="shared",
            topics=["project/ops"],
            at=utcnow(),
        )
        topic_id = linked[0]
    rebuilt = ops.admin_topic_rebuild(env.service, {"topic_id": topic_id, "namespace": "shared"})
    assert rebuilt["rebuilt"] is True
    assert rebuilt["generation"] == 0
    assert rebuilt["lines"] == 1
    lines = (
        env.db.connect()
        .execute("SELECT statement, status FROM summary_lines WHERE topic_id = ?", (topic_id,))
        .fetchall()
    )
    assert len(lines) == 1
    assert lines[0]["status"] == "current"
    assert lines[0]["statement"].startswith("Topic summary statement body.")
    sources = (
        env.db.connect()
        .execute(
            "SELECT revision_id FROM summary_sources st JOIN summary_lines sl ON sl.line_id = st.line_id "
            "WHERE sl.topic_id = ?",
            (topic_id,),
        )
        .fetchall()
    )
    assert {str(row["revision_id"]) for row in sources} == {published.entry.revision_id}
    stale = ops.admin_topic_rebuild(
        env.service,
        {"topic_id": topic_id, "namespace": "shared", "expected_generation": -1},
    )
    assert stale["rebuilt"] is False
    assert stale["reason"] == "stale_generation"
    with pytest.raises(ServiceError) as missing_topic:
        ops.admin_topic_rebuild(env.service, {"topic_id": "topic_missing"})
    assert missing_topic.value.code is ErrorCode.NOT_FOUND
    _ = entry_id


def test_workers_outbox_idempotent_retry_dead_and_reclaim(env: ServiceEnv) -> None:
    registration = env.register(label="writer")
    session = env.session(registration)
    captured = env.service.knowledge.capture_checkpoint(
        session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="worker-key",
            items=(_item("worker claim"),),
        ),
    )
    revision_id = captured.items[0].revision_id
    workers = BackgroundWorkers(env.config, env.service, max_attempts=2, lease_seconds=1, clock=env.clock)
    handled: list[str] = []
    workers.register_handler("custom.job", lambda job: handled.append(str(job["outbox_id"])))
    with env.db.transaction() as conn:
        first = enqueue_outbox(
            conn,
            operation="custom.job",
            revision_id=revision_id,
            at=utcnow(),
            payload={},
        )
        duplicate = enqueue_outbox(
            conn,
            operation="custom.job",
            revision_id=revision_id,
            at=utcnow(),
            payload={"changed": True},
        )
        assert first == duplicate
        failing = enqueue_outbox(
            conn,
            operation="custom.fail",
            revision_id=None,
            generation_id="failure-target",
            at=utcnow(),
            payload={"feature": "fail"},
        )
        reclaimed = enqueue_outbox(
            conn,
            operation="custom.reclaim",
            revision_id=None,
            generation_id="reclaim-target",
            at=utcnow(),
            payload={"feature": "reclaim"},
        )
    reclaimed_count: list[str] = []

    def fail_handler(_job: dict[str, Any]) -> None:
        raise RuntimeError("binary content token=secret")

    workers.register_handler("custom.fail", fail_handler)
    workers.register_handler("custom.reclaim", lambda job: reclaimed_count.append(str(job["outbox_id"])))
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE outbox SET status = 'leased', lease_owner = 'dead-worker', "
            "lease_expires_at = ? WHERE outbox_id = ?",
            ("2020-01-01T00:00:00.000000Z", reclaimed),
        )
    first_tick = workers.tick(now=utcnow())
    assert first_tick["outbox_reclaimed"] >= 1
    assert first_tick["outbox_done"] >= 2
    assert first_tick["outbox_failed"] == 1
    assert handled == [first]
    assert reclaimed_count == [reclaimed]
    assert first_tick["errors"] == 1
    row = (
        env.db.connect()
        .execute("SELECT status, retry_count, next_attempt FROM outbox WHERE outbox_id = ?", (failing,))
        .fetchone()
    )
    assert row["status"] == "pending"
    assert row["retry_count"] == 1
    assert row["next_attempt"] > iso(utcnow())
    second_tick = workers.tick(now=utcnow() + timedelta(hours=2))
    assert second_tick["outbox_dead"] == 1
    row = (
        env.db.connect()
        .execute("SELECT status, retry_count FROM outbox WHERE outbox_id = ?", (failing,))
        .fetchone()
    )
    assert row["status"] == "dead"
    assert row["retry_count"] == 2
    third_tick = workers.tick(now=utcnow() + timedelta(hours=4))
    assert third_tick["outbox_done"] == 0
    assert handled == [first]
    assert "secret" not in json.dumps(first_tick)


def test_workers_retention_notes_events_cursors_and_evidence(env: ServiceEnv) -> None:
    registration = env.service.register(label="notes", task="worker-task", source="t")
    session = env.session(registration)
    knowledge = env.service.knowledge
    knowledge.save_task_note(
        session, SaveTaskNoteRequest(namespace="shared", text="private note", expires_in_seconds=1)
    )
    knowledge.capture_checkpoint(
        session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="retention-key",
            items=(_item("retention event claim"),),
        ),
    )
    knowledge.issue_watermark(session)
    evidence_root = Path(env.evidence.root)
    orphan_dir = evidence_root / "aa" / "bb"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan = orphan_dir / ("cc" * 32)
    orphan.write_text("orphan body", encoding="utf-8")
    old_time = time.time() - 7200
    os.utime(orphan, (old_time, old_time))
    later = utcnow() + timedelta(days=35)
    tick = manual_tick(env.config, env.service, now=later)
    assert tick["task_notes_purged"] >= 1
    assert tick["change_events_purged"] >= 1
    assert tick["cursors_purged"] >= 1
    assert tick["orphan_evidence_deleted"] >= 1
    assert not orphan.exists()
    assert env.db.connect().execute("SELECT COUNT(*) FROM task_notes").fetchone()[0] == 0
    assert env.db.connect().execute("SELECT COUNT(*) FROM change_cursors").fetchone()[0] == 0


def test_workers_start_stop_idempotent_and_diagnostics(env: ServiceEnv) -> None:
    workers = BackgroundWorkers(env.config, env.service, poll_interval=0.05, clock=env.clock)
    assert workers.running is False
    workers.start()
    first_thread = workers._thread
    workers.start()
    assert workers.running is True
    assert workers._thread is first_thread
    workers.stop()
    workers.stop()
    assert workers.running is False
    info = workers.diagnostics()
    assert info["worker_id"].startswith("wrk_")
    assert info["schema_version"] == env.db.schema_version()
    assert info["schema_target"] == env.db.schema_version()
    assert workers.tick()["checked_at"]


def test_workers_queue_bound_marks_excess_dead(env: ServiceEnv) -> None:
    tick_now = utcnow()
    with env.db.transaction() as conn:
        for index in range(4):
            enqueue_outbox(
                conn,
                operation="custom.bound",
                revision_id=None,
                generation_id=f"bound-{index}",
                at=tick_now,
                payload={},
            )
    workers = BackgroundWorkers(
        env.config,
        env.service,
        max_queue_size=2,
        batch_size=10,
        clock=env.clock,
    )
    workers.register_handler("custom.bound", lambda _job: None)
    tick = workers.tick(now=tick_now)
    assert tick["outbox_dead"] == 2
    assert tick["outbox_done"] == 2
    done = (
        env.db.connect()
        .execute("SELECT COUNT(*) FROM outbox WHERE operation = 'custom.bound' AND status = 'done'")
        .fetchone()[0]
    )
    dead = (
        env.db.connect()
        .execute("SELECT COUNT(*) FROM outbox WHERE operation = 'custom.bound' AND status = 'dead'")
        .fetchone()[0]
    )
    assert done == 2
    assert dead == 2
