# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""F9a regression tests: post-commit unlink recheck, feedback NULL hash, scoped feed."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv
from knowlage_mcp.db import iso, set_metadata
from knowlage_mcp.evidence import PENDING_EVIDENCE_UNLINKS_KEY
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    EvidenceRef,
    FeedbackCategory,
    Kind,
    RecordFeedbackRequest,
    RecordRequest,
    Scope,
    ScopeDimension,
    ServiceError,
    SessionInfo,
)


def _register(env: ServiceEnv, label: str, *, task: str | None = None):
    return env.service.register(label=label, source=label, task=task)


def _capture_evidence_entry(
    env: ServiceEnv,
    writer: SessionInfo,
    *,
    claim: str,
    evidence: tuple[EvidenceRef, ...],
    key: str,
) -> Any:
    return env.service.knowledge.capture_checkpoint(
        writer,
        CaptureCheckpointRequest(
            namespace="shared",
            event="experiment_completed",
            idempotency_key=key,
            items=(
                CheckpointItem(
                    entry=EntryPayload(
                        kind=Kind.OBSERVATION,
                        title=f"title {claim[:32]}",
                        claim=claim,
                        evidence=evidence,
                    )
                ),
            ),
        ),
    )


def _staged_evidence(env: ServiceEnv, writer: SessionInfo, data: bytes):
    record = env.service.store_evidence(writer, data, "text/plain")
    ref = EvidenceRef(
        evidence_id=record.evidence_id,
        sha256=record.sha256,
        size_bytes=record.size_bytes,
        media_type=record.media_type,
    )
    return record, ref


def _insert_orphan_row(env: ServiceEnv, record: Any, created_at) -> None:
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO evidence_objects "
            "(evidence_id, sha256, size_bytes, media_type, storage_path, redacted, created_at, revision_id) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, NULL)",
            (
                record.evidence_id,
                record.sha256,
                record.size_bytes,
                record.media_type,
                record.storage_path,
                iso(created_at),
            ),
        )


def _pending_paths(env: ServiceEnv) -> set[str]:
    row = (
        env.db.connect()
        .execute("SELECT value FROM metadata WHERE key = ?", (PENDING_EVIDENCE_UNLINKS_KEY,))
        .fetchone()
    )
    if row is None:
        return set()
    return set(json.loads(str(row["value"])))


def _operator(env: ServiceEnv, namespace: str = "shared") -> SessionInfo:
    registration = env.register(label="operator")
    session = env.service.authenticate(registration.session_token)
    request = env.service.request_mentor(session, namespace, ["operator"])
    env.service.approve(request.request_id, role="operator", namespace=namespace)
    return env.service.authenticate(registration.session_token)


# ---------------------------------------------------------------------------
# 1. Post-commit unlink race re-check
# ---------------------------------------------------------------------------


def test_pending_unlink_rechecks_live_reference_and_frees_unreferenced(env: ServiceEnv) -> None:
    writer = env.session(_register(env, "writer"))
    stored_a, ref_a = _staged_evidence(env, writer, b"race retained evidence bytes\n")
    stored_b, ref_b = _staged_evidence(env, writer, b"race freed evidence bytes\n")
    saved = _capture_evidence_entry(
        env,
        writer,
        claim="race evidence claim",
        evidence=(ref_a, ref_b),
        key="race-evidence",
    )
    entry_id = saved.items[0].entry_id

    # A nested transaction defers the post-commit flush so the concurrent
    # re-registration can land between the forget commit and cleanup.
    with env.db.transaction():
        env.service.memory_forget(entry_id)
    assert env.evidence.exists(stored_a.evidence_id) is True
    assert env.evidence.exists(stored_b.evidence_id) is True
    assert _pending_paths(env) == {stored_a.storage_path, stored_b.storage_path}

    # Concurrent store_evidence/attach sees the content-addressed file and
    # inserts a fresh live row pointing at the same storage path.
    env.service.store_evidence(writer, b"race retained evidence bytes\n", "text/plain")
    row = (
        env.db.connect()
        .execute(
            "SELECT storage_path FROM evidence_objects WHERE evidence_id = ?",
            (stored_a.evidence_id,),
        )
        .fetchone()
    )
    assert row is not None and row["storage_path"] == stored_a.storage_path

    removed = env.service.knowledge.flush_pending_evidence_unlinks()
    assert removed == 1
    assert env.evidence.exists(stored_a.evidence_id) is True
    assert env.evidence.exists(stored_b.evidence_id) is False
    assert _pending_paths(env) == {stored_a.storage_path}

    # Once the live row is gone the retained path is still queued and freed.
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM evidence_objects WHERE evidence_id = ?", (stored_a.evidence_id,))
    assert env.service.knowledge.flush_pending_evidence_unlinks() == 1
    assert env.evidence.exists(stored_a.evidence_id) is False
    assert _pending_paths(env) == set()


def test_finalize_orphaned_uploads_rechecks_live_reference(env: ServiceEnv) -> None:
    now = env.service._now()
    old = now - timedelta(hours=2)
    orphan_a = env.evidence.put(b"orphan re-reference retained\n", "text/plain")
    orphan_b = env.evidence.put(b"orphan unreferenced freed\n", "text/plain")
    _insert_orphan_row(env, orphan_a, old)
    _insert_orphan_row(env, orphan_b, old)
    with env.db.transaction() as conn:
        plan = env.evidence.stage_orphaned_uploads(conn, now, grace_seconds=3600)
    assert plan.db_deleted == 2
    assert set(plan.staged_paths) == {orphan_a.storage_path, orphan_b.storage_path}

    writer = env.session(_register(env, "writer"))
    # Concurrent store re-registers one content-addressed path after staging.
    env.service.store_evidence(writer, b"orphan re-reference retained\n", "text/plain")
    changed = env.evidence.finalize_orphaned_uploads(plan, now, grace_seconds=3600)
    assert changed >= 2
    assert env.evidence.exists(orphan_a.evidence_id) is True
    assert env.evidence.exists(orphan_b.evidence_id) is False
    row = (
        env.db.connect()
        .execute(
            "SELECT storage_path FROM evidence_objects WHERE evidence_id = ?",
            (orphan_a.evidence_id,),
        )
        .fetchone()
    )
    assert row is not None and row["storage_path"] == orphan_a.storage_path
    assert _pending_paths(env) == {orphan_a.storage_path}


def test_pending_unlink_failure_is_isolated_and_requeued(
    env: ServiceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = env.evidence.put(b"isolated unlink success\n", "text/plain")
    second = env.evidence.put(b"isolated unlink failure\n", "text/plain")
    with env.db.transaction() as conn:
        set_metadata(
            conn,
            PENDING_EVIDENCE_UNLINKS_KEY,
            json.dumps(sorted([first.storage_path, second.storage_path])),
        )
    failing_path = env.evidence.root / second.storage_path
    original_unlink = Path.unlink

    def flaky_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == failing_path:
            raise PermissionError("simulated unlink failure")
        original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    removed = env.service.knowledge.flush_pending_evidence_unlinks()
    assert removed == 1
    assert env.evidence.exists(first.evidence_id) is False
    assert env.evidence.exists(second.evidence_id) is True
    assert _pending_paths(env) == {second.storage_path}


# ---------------------------------------------------------------------------
# 2. Feedback legacy NULL request_hash
# ---------------------------------------------------------------------------


def test_feedback_rejects_legacy_null_request_hash(env: ServiceEnv) -> None:
    writer = env.session(_register(env, "writer"))
    saved = env.service.knowledge.capture_checkpoint(
        writer,
        CaptureCheckpointRequest(
            namespace="shared",
            event="experiment_completed",
            idempotency_key="fb-target",
            items=(
                CheckpointItem(
                    entry=EntryPayload(
                        kind=Kind.OBSERVATION,
                        title="feedback target",
                        claim="feedback legacy null target claim",
                    )
                ),
            ),
        ),
    )
    revision_id = saved.items[0].revision_id
    voter = env.session(_register(env, "voter", task="legacy-feedback-task"))
    request = RecordFeedbackRequest(
        revision_id=revision_id,
        feedback=FeedbackCategory.HELPFUL,
        idempotency_key="legacy-null-fb",
    )
    assert env.service.feedback is not None
    first = env.service.record_feedback(voter, request)
    assert first["feedback_id"]
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE idempotency_records SET request_hash = NULL WHERE key = ?",
            ("legacy-null-fb",),
        )
    with pytest.raises(ServiceError) as excinfo:
        env.service.record_feedback(voter, request)
    assert excinfo.value.code is ErrorCode.CONFLICT


# ---------------------------------------------------------------------------
# 3. changes_since bound filter/scope semantics
# ---------------------------------------------------------------------------


def _record_claim(
    env: ServiceEnv,
    session: SessionInfo,
    claim: str,
    *,
    scope: Scope,
    applies_all: tuple[ScopeDimension, ...] = (),
) -> str:
    result = env.service.record(
        session,
        RecordRequest(
            namespace="shared",
            entry=EntryPayload(
                kind=Kind.OBSERVATION,
                title=f"title {claim[:24]}",
                claim=claim,
                scope=scope,
                applies_all=applies_all,
            ),
        ),
    )
    return result.entry.revision_id


def test_changes_since_applies_scoped_watermark_filtering(env: ServiceEnv) -> None:
    reader = env.session(_register(env, "reader"))
    writer = env.session(_register(env, "writer"))
    context = env.service.get_context(
        reader,
        "scope filter probe",
        Scope(repository="example/f9", backend="cuda"),
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    watermark = context.watermark
    assert watermark

    in_scope = _record_claim(
        env,
        writer,
        "F9SCOPE in scope claim",
        scope=Scope(repository="example/f9", backend="cuda"),
    )
    broad_scope = _record_claim(
        env,
        writer,
        "F9SCOPE broad backend claim",
        scope=Scope(repository="example/f9"),
        applies_all=(ScopeDimension.BACKEND,),
    )
    wrong_backend = _record_claim(
        env,
        writer,
        "F9SCOPE wrong backend secret",
        scope=Scope(repository="example/f9", backend="rocm"),
    )
    unknown_backend = _record_claim(
        env,
        writer,
        "F9SCOPE unknown backend secret",
        scope=Scope(repository="example/f9"),
    )
    wrong_repo = _record_claim(
        env,
        writer,
        "F9SCOPE wrong repo secret",
        scope=Scope(repository="example/other", backend="cuda"),
    )
    page = env.service.knowledge.changes_since(reader, watermark)
    ids = {event.revision_id for event in page.events}
    assert in_scope in ids
    assert broad_scope in ids
    assert wrong_backend not in ids
    assert unknown_backend not in ids
    assert wrong_repo not in ids
    serialized = json.dumps(page.model_dump(mode="json"), ensure_ascii=False)
    assert "F9SCOPE wrong backend secret" not in serialized
    assert "F9SCOPE unknown backend secret" not in serialized
    assert "F9SCOPE wrong repo secret" not in serialized


def test_changes_since_verified_watermark_excludes_candidates(env: ServiceEnv) -> None:
    reader = env.session(_register(env, "reader"))
    writer = env.session(_register(env, "writer"))
    operator = _operator(env)
    context = env.service.get_context(
        reader,
        "verified filter probe",
        Scope(repository="example/f9v", backend="cuda"),
        mode="verified",
        format="compact",
        max_bytes=2000,
    )
    watermark = context.watermark

    candidate = _record_claim(
        env,
        writer,
        "F9VERIFIED candidate claim hidden",
        scope=Scope(repository="example/f9v", backend="cuda"),
    )
    published = _record_claim(
        env,
        operator,
        "F9VERIFIED published claim visible",
        scope=Scope(repository="example/f9v", backend="cuda"),
    )
    published_other = _record_claim(
        env,
        operator,
        "F9VERIFIED other repo secret",
        scope=Scope(repository="example/f9v-other", backend="cuda"),
    )
    page = env.service.knowledge.changes_since(reader, watermark)
    ids = {event.revision_id for event in page.events}
    assert published in ids
    assert candidate not in ids
    assert published_other not in ids
    serialized = json.dumps(page.model_dump(mode="json"), ensure_ascii=False)
    assert "F9VERIFIED candidate claim hidden" not in serialized
    assert "F9VERIFIED other repo secret" not in serialized


def test_changes_since_rejects_malformed_bound_filter(env: ServiceEnv) -> None:
    reader = env.session(_register(env, "reader"))
    knowledge = env.service.knowledge
    watermark = knowledge.issue_watermark(reader, namespaces=["shared"])
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE change_cursors SET filter_json = ? WHERE cursor_hash = ?",
            (
                json.dumps(
                    {
                        "namespaces": ["shared"],
                        "filter": {"kind": "context", "mode": "unknown", "scope": {}},
                    }
                ),
                hashlib.sha256(watermark.encode("utf-8")).hexdigest(),
            ),
        )
    with pytest.raises(ServiceError) as excinfo:
        knowledge.changes_since(reader, watermark)
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
