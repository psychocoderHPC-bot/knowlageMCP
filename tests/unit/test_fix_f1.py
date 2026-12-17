# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for F1 security and persistence fixes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

import knowlage_mcp.topics as topics_module
from conftest import ServiceEnv, make_mentor
from knowlage_mcp.db import iso
from knowlage_mcp.knowledge import build_entry_detail
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    EvidenceRef,
    Kind,
    ProposeRevisionRequest,
    ProvenanceRef,
    RecordOutcomeRequest,
    RecordRequest,
    ReviewFilters,
    ReviewResult,
    Scope,
    ScopeDimension,
    ServiceError,
    SessionInfo,
    SubmitReviewRequest,
    WriteResult,
)
from knowlage_mcp.topics import (
    ConsolidationOperation,
    GetTopicRequest,
    ReviewConsolidateRequest,
    TopicManager,
    invalidate_for_revisions,
)
from knowlage_mcp.topics import build_summary_lines as build_topic_summary_lines
from knowlage_mcp.workers import BackgroundWorkers, manual_tick


def _register(env: ServiceEnv, label: str = "writer") -> SessionInfo:
    registration = env.service.register(label=label, source=label)
    env.registrations.append(registration)
    return env.session(registration)


def _record(
    env: ServiceEnv,
    session: SessionInfo,
    claim: str,
    *,
    title: str = "fix-f1",
    provenance: tuple[ProvenanceRef, ...] = (),
    scope: Scope | None = None,
    applies_all: tuple[ScopeDimension, ...] = (),
    valid_from: datetime | None = None,
    valid_until: datetime | None = None,
    idempotency_key: str | None = None,
) -> WriteResult:
    return env.service.record(
        session,
        RecordRequest(
            namespace="shared",
            entry=EntryPayload(
                kind=Kind.OBSERVATION,
                title=title,
                claim=claim,
                provenance=provenance,
                scope=scope or Scope(),
                applies_all=applies_all,
                valid_from=valid_from,
                valid_until=valid_until,
            ),
            idempotency_key=idempotency_key,
        ),
    )


def _publish(env: ServiceEnv, entry_id: str, revision_id: str) -> None:
    mentor, _ = make_mentor(env)
    job = env.service.review_next(mentor, ReviewFilters(namespace="shared"))
    assert job is not None
    assert job.revision_id == revision_id
    result = env.service.submit_review(
        mentor,
        SubmitReviewRequest(
            entry_id=entry_id,
            revision_id=revision_id,
            result=ReviewResult.SUPPORTS,
            method="manual verification",
            evidence="independently inspected source",
            conditions="repository example/fix-f1",
            job_id=job.job_id,
            lease_id=job.lease_id,
        ),
    )
    assert result.published is True


def _topics(env: ServiceEnv) -> TopicManager:
    return TopicManager(env.config, env.db, env.service.knowledge, env.clock)


def _link_topic(env: ServiceEnv, topics: TopicManager, revision_id: str, slug: str) -> str:
    with env.db.transaction() as conn:
        topics.link_revision(conn, "shared", revision_id, [slug], env.service._now())
    row = (
        env.db.connect()
        .execute("SELECT topic_id FROM topics WHERE namespace = 'shared' AND slug = ?", (slug,))
        .fetchone()
    )
    assert row is not None
    return str(row["topic_id"])


def _capture_request(
    claim: str,
    *,
    key: str,
    provenance: tuple[ProvenanceRef, ...] = (),
) -> CaptureCheckpointRequest:
    return CaptureCheckpointRequest(
        namespace="shared",
        event="experiment_completed",
        idempotency_key=key,
        items=(
            CheckpointItem(
                entry=EntryPayload(
                    kind=Kind.OBSERVATION,
                    title="fix-f1 checkpoint",
                    claim=claim,
                    provenance=provenance,
                )
            ),
        ),
    )


# ---------------------------------------------------------------------------
# 1. ACL leak: contradictions and provenance targets
# ---------------------------------------------------------------------------


def test_provenance_write_requires_readable_target_namespace(env: ServiceEnv) -> None:
    env.service.namespace_create("secret", kind="shared")
    secret = env.service.memory_add(
        kind="observation",
        namespace="secret",
        text="secret namespace provenance base",
        title="secret base",
    )
    secret_revision = secret.entry.revision_id
    writer = _register(env, "writer")

    relation = ProvenanceRef(to_revision_id=secret_revision, relation="derived_from")
    with pytest.raises(ServiceError) as excinfo:
        _record(env, writer, "cross namespace provenance write", provenance=(relation,))
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    assert "provenance target revision does not exist" in excinfo.value.message

    with pytest.raises(ServiceError) as excinfo:
        env.service.knowledge.capture_checkpoint(
            writer, _capture_request("cross namespace capture", key="xns-cap", provenance=(relation,))
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    conn = env.db.connect()
    assert conn.execute("SELECT COUNT(*) FROM entries WHERE namespace = 'secret'").fetchone()[0] == 1


def test_contradiction_ids_are_filtered_by_readable_namespaces(env: ServiceEnv) -> None:
    env.service.namespace_create("secret", kind="shared")
    secret = env.service.memory_add(
        kind="observation",
        namespace="secret",
        text="secret contradiction target",
        title="secret target",
    )
    writer = _register(env, "writer")
    shared = _record(env, writer, "shared contradiction source")
    shared_entry = shared.entry
    conn = env.db.connect()
    with env.db.transaction() as tx:
        tx.execute(
            "INSERT INTO provenance_edges "
            "(edge_id, from_revision_id, to_revision_id, relation, created_at) "
            "VALUES ('prv_cross_test', ?, ?, 'contradicts', ?)",
            (shared_entry.revision_id, secret.entry.revision_id, iso(env.service._now())),
        )

    hidden = build_entry_detail(conn, shared_entry.entry_id, readable_namespaces={"shared"})
    assert secret.entry.revision_id not in hidden.contradictions
    assert all(secret.entry.revision_id not in warning for warning in hidden.warnings)

    visible = build_entry_detail(conn, shared_entry.entry_id, readable_namespaces={"shared", "secret"})
    assert secret.entry.revision_id in visible.contradictions
    assert any(secret.entry.revision_id in warning for warning in visible.warnings)

    # The retrieval entry detail must not leak an unreadable contradiction id.
    service_detail = env.service.get_entry(writer, shared_entry.entry_id)
    assert secret.entry.revision_id not in service_detail.contradictions
    assert all(secret.entry.revision_id not in warning for warning in service_detail.warnings)


# ---------------------------------------------------------------------------
# 2. Filesystem side effects outside writer transactions
# ---------------------------------------------------------------------------


def test_memory_forget_unlinks_evidence_only_after_commit(env: ServiceEnv) -> None:
    writer = _register(env, "writer")
    stored = env.evidence.put(b"forget rollback evidence body\n", "text/plain")
    ref = EvidenceRef(
        evidence_id=stored.evidence_id,
        sha256=stored.sha256,
        size_bytes=stored.size_bytes,
        media_type="text/plain",
    )
    request = CaptureCheckpointRequest(
        namespace="shared",
        event="experiment_completed",
        idempotency_key="forget-evidence",
        items=(
            CheckpointItem(
                entry=EntryPayload(
                    kind=Kind.OBSERVATION,
                    title="evidence forget",
                    claim="forget rollback evidence claim",
                    evidence=(ref,),
                )
            ),
        ),
    )
    saved = env.service.knowledge.capture_checkpoint(writer, request)
    entry_id = saved.items[0].entry_id
    assert env.evidence.exists(stored.evidence_id) is True

    with pytest.raises(RuntimeError), env.db.transaction():
        env.service.memory_forget(entry_id)
        # The canonical transaction has not committed yet; bytes stay.
        assert env.evidence.exists(stored.evidence_id) is True
        raise RuntimeError("abort forget")

    conn = env.db.connect()
    assert env.evidence.exists(stored.evidence_id) is True
    assert conn.execute("SELECT COUNT(*) FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()[0] == 1
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM evidence_objects WHERE evidence_id = ?", (stored.evidence_id,)
        ).fetchone()[0]
        == 1
    )

    result = env.service.memory_forget(entry_id)
    assert result["forgotten"] is True
    assert env.evidence.exists(stored.evidence_id) is False
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM evidence_objects WHERE evidence_id = ?", (stored.evidence_id,)
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM deletion_ledger WHERE object_type = 'evidence' AND object_id = ?",
            (stored.evidence_id,),
        ).fetchone()[0]
        == 1
    )


def test_orphan_cleanup_stages_db_rows_and_unlinks_after_commit(env: ServiceEnv) -> None:
    now = env.service._now()
    old = now - timedelta(hours=2)
    orphan = env.evidence.put(b"orphan staged cleanup body\n", "text/plain")
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO evidence_objects "
            "(evidence_id, sha256, size_bytes, media_type, storage_path, redacted, created_at, revision_id) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, NULL)",
            (
                orphan.evidence_id,
                orphan.sha256,
                orphan.size_bytes,
                orphan.media_type,
                orphan.storage_path,
                iso(old),
            ),
        )

    with pytest.raises(RuntimeError), env.db.transaction() as conn:
        plan = env.evidence.stage_orphaned_uploads(conn, now, grace_seconds=3600)
        assert plan.db_deleted == 1
        assert env.evidence.exists(orphan.evidence_id) is True
        raise RuntimeError("abort cleanup")
    conn = env.db.connect()
    assert env.evidence.exists(orphan.evidence_id) is True
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM evidence_objects WHERE evidence_id = ?", (orphan.evidence_id,)
        ).fetchone()[0]
        == 1
    )

    tick = manual_tick(env.config, env.service, now=now)
    assert tick["orphan_evidence_deleted"] >= 1
    assert env.evidence.exists(orphan.evidence_id) is False
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM evidence_objects WHERE evidence_id = ?", (orphan.evidence_id,)
        ).fetchone()[0]
        == 0
    )


# ---------------------------------------------------------------------------
# 3. Idempotency payload binding
# ---------------------------------------------------------------------------


def test_write_idempotency_binds_request_hash_and_rejects_changes(env: ServiceEnv) -> None:
    writer = _register(env, "writer")
    first = _record(env, writer, "idempotent record payload", idempotency_key="rec-idem")
    replay = _record(env, writer, "idempotent record payload", idempotency_key="rec-idem")
    assert replay.idempotent is True
    assert replay.entry.entry_id == first.entry.entry_id

    with pytest.raises(ServiceError) as excinfo:
        _record(env, writer, "changed record payload", idempotency_key="rec-idem")
    assert excinfo.value.code is ErrorCode.CONFLICT
    row = (
        env.db.connect()
        .execute("SELECT request_hash FROM idempotency_records WHERE key = 'rec-idem'")
        .fetchone()
    )
    assert row["request_hash"] is not None

    entry_id = first.entry.entry_id
    current_revision = first.entry.revision_id
    propose_request = ProposeRevisionRequest(
        entry_id=entry_id,
        expected_revision=current_revision,
        entry=EntryPayload(kind=Kind.OBSERVATION, title="proposal", claim="proposal payload"),
        idempotency_key="prop-idem",
    )
    proposal = env.service.propose_revision(writer, propose_request)
    proposal_replay = env.service.propose_revision(
        writer,
        ProposeRevisionRequest(
            entry_id=entry_id,
            expected_revision=current_revision,
            entry=EntryPayload(kind=Kind.OBSERVATION, title="proposal", claim="proposal payload"),
            idempotency_key="prop-idem",
        ),
    )
    assert proposal_replay.idempotent is True
    assert proposal_replay.pending_revision_id == proposal.pending_revision_id
    with pytest.raises(ServiceError) as excinfo:
        env.service.propose_revision(
            writer,
            ProposeRevisionRequest(
                entry_id=entry_id,
                expected_revision=current_revision,
                entry=EntryPayload(kind=Kind.OBSERVATION, title="proposal", claim="changed proposal"),
                idempotency_key="prop-idem",
            ),
        )
    assert excinfo.value.code is ErrorCode.CONFLICT

    outcome_request = RecordOutcomeRequest(
        outcome="success",
        task_label="task-one",
        revision_ids=(current_revision,),
        notes="first outcome",
        idempotency_key="out-idem",
    )
    outcome = env.service.record_outcome(writer, outcome_request)
    outcome_replay = env.service.record_outcome(
        writer,
        RecordOutcomeRequest(
            outcome="success",
            task_label="task-one",
            revision_ids=(current_revision,),
            notes="first outcome",
            idempotency_key="out-idem",
        ),
    )
    assert outcome_replay.outcome_id == outcome.outcome_id
    with pytest.raises(ServiceError) as excinfo:
        env.service.record_outcome(
            writer,
            RecordOutcomeRequest(
                outcome="failure",
                task_label="task-one",
                revision_ids=(current_revision,),
                notes="changed outcome",
                idempotency_key="out-idem",
            ),
        )
    assert excinfo.value.code is ErrorCode.CONFLICT
    outcome_hash = (
        env.db.connect()
        .execute("SELECT request_hash FROM idempotency_records WHERE key = 'out-idem'")
        .fetchone()["request_hash"]
    )
    assert outcome_hash is not None


def test_strict_idempotency_rejects_unbound_legacy_row(env: ServiceEnv) -> None:
    writer = _register(env, "writer")
    request = _capture_request("legacy null hash claim", key="legacy-null")
    saved = env.service.knowledge.capture_checkpoint(writer, request)
    assert saved.items
    with env.db.transaction() as conn:
        conn.execute("UPDATE idempotency_records SET request_hash = NULL WHERE key = 'legacy-null'")
    with pytest.raises(ServiceError) as excinfo:
        env.service.knowledge.capture_checkpoint(writer, request)
    assert excinfo.value.code is ErrorCode.CONFLICT


# ---------------------------------------------------------------------------
# 4. Topic summary validity and applicability
# ---------------------------------------------------------------------------


def test_topic_summary_half_open_validity_and_applicability(env: ServiceEnv) -> None:
    start = env.clock.now
    valid_from = datetime.fromtimestamp(start + 100, UTC)
    valid_until = datetime.fromtimestamp(start + 200, UTC)
    writer = _register(env, "author")
    write = _record(
        env,
        writer,
        "VALIDWINDOW topic claim",
        title="valid window",
        valid_from=valid_from,
        valid_until=valid_until,
    )
    topics = _topics(env)
    topic_id = _link_topic(env, topics, write.entry.revision_id, "project/validity")
    _publish(env, write.entry.entry_id, write.entry.revision_id)
    reader = _register(env, "reader")

    assert build_topic_summary_lines(env.db.connect(), topic_id, "shared", env.service._now()) == ()
    assert len(build_topic_summary_lines(env.db.connect(), topic_id, "shared", valid_from)) == 1
    assert build_topic_summary_lines(env.db.connect(), topic_id, "shared", valid_until) == ()

    env.clock.now = start + 100
    rebuilt = topics.rebuild_topic(topic_id, "shared", worker_owner="worker")
    assert rebuilt["lines"] == 1
    at_start = topics.get_topic(reader, GetTopicRequest(namespace="shared", slug="project/validity"))
    assert any("VALIDWINDOW" in line.statement for line in at_start.statements)

    env.clock.now = start + 99
    before = topics.get_topic(reader, GetTopicRequest(namespace="shared", slug="project/validity"))
    assert before.statements == ()

    env.clock.now = start + 200
    expired = topics.get_topic(reader, GetTopicRequest(namespace="shared", slug="project/validity"))
    assert expired.statements == ()


def test_topic_scope_filter_uses_three_state_applicability(env: ServiceEnv) -> None:
    writer = _register(env, "author")
    broad = _record(
        env,
        writer,
        "BROADAPPLICABILITY broad claim",
        title="broad applicability",
        applies_all=(ScopeDimension.REPOSITORY,),
    )
    topics = _topics(env)
    _link_topic(env, topics, broad.entry.revision_id, "technology/broad")
    _publish(env, broad.entry.entry_id, broad.entry.revision_id)
    topic_rows = (
        env.db.connect().execute("SELECT topic_id FROM topics WHERE slug = 'technology/broad'").fetchone()
    )
    assert topic_rows is not None
    topics.rebuild_topic(str(topic_rows["topic_id"]), "shared", worker_owner="worker")
    reader = _register(env, "reader")

    matched = topics.get_topic(
        reader,
        GetTopicRequest(
            namespace="shared",
            slug="technology/broad",
            scope=Scope(repository="Example/Repo"),
        ),
    )
    assert any("BROADAPPLICABILITY" in line.statement for line in matched.statements)
    unknown = topics.get_topic(
        reader,
        GetTopicRequest(
            namespace="shared",
            slug="technology/broad",
            scope=Scope(backend="CUDA"),
        ),
    )
    assert unknown.statements == ()

    # Exact stored applicability is normalized by match_applicability.
    exact_write = _record(
        env,
        writer,
        "EXACTAPPLICABILITY exact claim",
        title="exact applicability",
        scope=Scope(repository="Example/Repo", backend="CUDA"),
    )
    exact_topic_id = _link_topic(env, topics, exact_write.entry.revision_id, "technology/exact")
    _publish(env, exact_write.entry.entry_id, exact_write.entry.revision_id)
    topics.rebuild_topic(exact_topic_id, "shared", worker_owner="worker")
    exact_match = topics.get_topic(
        reader,
        GetTopicRequest(
            namespace="shared",
            slug="technology/exact",
            scope=Scope(repository="example/repo", backend="cuda"),
        ),
    )
    assert any("EXACTAPPLICABILITY" in line.statement for line in exact_match.statements)
    exact_mismatch = topics.get_topic(
        reader,
        GetTopicRequest(
            namespace="shared",
            slug="technology/exact",
            scope=Scope(repository="example/repo", backend="hip"),
        ),
    )
    assert exact_mismatch.statements == ()


# ---------------------------------------------------------------------------
# 5. Cached review replay rechecks authorization, lease and visibility
# ---------------------------------------------------------------------------


def _review_setup(env: ServiceEnv) -> tuple[SessionInfo, object, SessionInfo, object, SubmitReviewRequest]:
    author = _register(env, "author")
    write = _record(env, author, "review cached replay claim", title="review replay")
    mentor, _ = make_mentor(env)
    job = env.service.review_next(mentor, ReviewFilters(namespace="shared"))
    assert job is not None
    assert job.revision_id == write.entry.revision_id
    request = SubmitReviewRequest(
        entry_id=write.entry.entry_id,
        revision_id=write.entry.revision_id,
        result=ReviewResult.SUPPORTS,
        method="manual verification",
        evidence="independently checked source",
        job_id=job.job_id,
        lease_id=job.lease_id,
        idempotency_key="review-replay-key",
    )
    return author, write, mentor, job, request


def test_cached_review_replay_rechecks_role_and_session(env: ServiceEnv) -> None:
    _, _, mentor, _, request = _review_setup(env)
    first = env.service.submit_review(mentor, request)
    replay = env.service.submit_review(mentor, request)
    assert replay.review_id == first.review_id

    now = env.service._now()
    with env.db.transaction() as conn:
        conn.execute("UPDATE grants SET revoked_at = ? WHERE agent_id = ?", (iso(now), mentor.agent_id))
    env.service.grants_add(mentor.agent_id, "shared", "reader")
    with pytest.raises(ServiceError) as excinfo:
        env.service.submit_review(mentor, request)
    assert excinfo.value.code is ErrorCode.REVIEW_INELIGIBLE

    env.service.revoke(mentor.agent_id)
    with pytest.raises(ServiceError) as excinfo:
        env.service.submit_review(mentor, request)
    assert excinfo.value.code is ErrorCode.SESSION_EXPIRED


def test_cached_review_replay_rechecks_visibility_and_lease(env: ServiceEnv) -> None:
    _, write, mentor, _, request = _review_setup(env)
    first = env.service.submit_review(mentor, request)
    assert first.published is True

    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE review_jobs SET state = 'leased', lease_owner = 'other-session', "
            "lease_id = 'other-lease', lease_expires_at = ? WHERE job_id = ?",
            (iso(env.service._now() + timedelta(seconds=600)), request.job_id),
        )
    with pytest.raises(ServiceError) as excinfo:
        env.service.submit_review(mentor, request)
    assert excinfo.value.code is ErrorCode.REVIEW_INELIGIBLE

    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE review_jobs SET state = 'done', lease_owner = NULL, lease_id = NULL, "
            "lease_expires_at = NULL WHERE job_id = ?",
            (request.job_id,),
        )
    env.service.memory_retract(write.entry.entry_id, "obsolete")
    with pytest.raises(ServiceError) as excinfo:
        env.service.submit_review(mentor, request)
    assert excinfo.value.code is ErrorCode.NOT_FOUND


# ---------------------------------------------------------------------------
# 6. Worker topic CAS and exact outbox completion
# ---------------------------------------------------------------------------


def test_worker_topic_rebuild_passes_expected_generation_cas(
    env: ServiceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _register(env, "author")
    write = _record(env, writer, "WORKERCAS topic claim", title="worker cas")
    topics = _topics(env)
    topic_id = _link_topic(env, topics, write.entry.revision_id, "project/worker-cas")
    _publish(env, write.entry.entry_id, write.entry.revision_id)
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM outbox WHERE operation IN ('topic.rebuild', 'summary.rebuild')")
    with env.db.transaction() as conn:
        invalidate_for_revisions(conn, [write.entry.revision_id], env.service._now(), reason="change")
    expected = int(
        env.db.connect()
        .execute("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,))
        .fetchone()["generation"]
    )
    job_row = (
        env.db.connect()
        .execute("SELECT generation_id, payload FROM outbox WHERE operation = 'topic.rebuild'")
        .fetchone()
    )
    assert job_row is not None
    assert str(job_row["generation_id"]) == f"{topic_id}:{expected}"
    payload = json.loads(str(job_row["payload"]))
    assert payload["expected_generation"] == expected
    assert "generation" not in payload

    calls: list[int | None] = []
    real_rebuild = env.service.topics.rebuild_topic

    def capturing(
        topic: str,
        namespace: str,
        *,
        worker_owner: str,
        expected_generation: int | None = None,
    ) -> dict[str, object]:
        calls.append(expected_generation)
        return real_rebuild(
            topic,
            namespace,
            worker_owner=worker_owner,
            expected_generation=expected_generation,
        )

    monkeypatch.setattr(env.service.topics, "rebuild_topic", capturing)
    workers = BackgroundWorkers(env.config, env.service, clock=env.clock)
    counts = workers.tick(now=env.service._now())
    assert expected in calls
    assert counts["outbox_done"] >= 1
    row = (
        env.db.connect()
        .execute("SELECT status FROM outbox WHERE generation_id = ?", (f"{topic_id}:{expected}",))
        .fetchone()
    )
    assert row["status"] == "done"
    current = int(
        env.db.connect()
        .execute("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,))
        .fetchone()["generation"]
    )
    assert current == expected + 1


def test_topic_rebuild_marks_only_exact_generation_job_done(env: ServiceEnv) -> None:
    writer = _register(env, "author")
    write = _record(env, writer, "EXACTJOB topic claim", title="exact job")
    topics = _topics(env)
    topic_id = _link_topic(env, topics, write.entry.revision_id, "project/exact-job")
    _publish(env, write.entry.entry_id, write.entry.revision_id)
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM outbox WHERE operation IN ('topic.rebuild', 'summary.rebuild')")
    with env.db.transaction() as conn:
        invalidate_for_revisions(conn, [write.entry.revision_id], env.service._now(), reason="one")
    conn = env.db.connect()
    first_gen_row = conn.execute("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,)).fetchone()
    first_gen = int(first_gen_row["generation"])
    with env.db.transaction() as tx:
        invalidate_for_revisions(tx, [write.entry.revision_id], env.service._now(), reason="two")
    second_gen_row = conn.execute("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,)).fetchone()
    second_gen = int(second_gen_row["generation"])
    assert second_gen == first_gen + 1

    with pytest.raises(ServiceError) as excinfo:
        topics.rebuild_topic(
            topic_id,
            "shared",
            worker_owner="worker-exact",
            expected_generation=first_gen,
        )
    assert excinfo.value.code is ErrorCode.STALE_SNAPSHOT

    rebuilt = topics.rebuild_topic(
        topic_id,
        "shared",
        worker_owner="worker-exact",
        expected_generation=second_gen,
    )
    assert rebuilt["lines"] == 1
    first_row = conn.execute(
        "SELECT status FROM outbox WHERE generation_id = ?", (f"{topic_id}:{first_gen}",)
    ).fetchone()
    second_row = conn.execute(
        "SELECT status FROM outbox WHERE generation_id = ?", (f"{topic_id}:{second_gen}",)
    ).fetchone()
    assert first_row["status"] != "done"
    assert second_row["status"] == "done"


# ---------------------------------------------------------------------------
# 7. Consolidation summarize proposal generation space
# ---------------------------------------------------------------------------


def test_review_consolidate_summarize_uses_proposal_generation_space(
    env: ServiceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _register(env, "author")
    write = _record(env, writer, "SUMMARIZESOURCE consolidation claim", title="summarize source")
    topics = _topics(env)
    topic_id = _link_topic(env, topics, write.entry.revision_id, "project/summarize")
    _publish(env, write.entry.entry_id, write.entry.revision_id)
    rebuilt = topics.rebuild_topic(topic_id, "shared", worker_owner="worker")
    current_generation = int(
        env.db.connect()
        .execute("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,))
        .fetchone()["generation"]
    )
    assert rebuilt["lines"] == 1
    mentor, _ = make_mentor(env)
    reader = _register(env, "reader")
    conn = env.db.connect()

    result = topics.consolidate(
        mentor,
        ReviewConsolidateRequest(
            operation=ConsolidationOperation.SUMMARIZE,
            namespace="shared",
            source_revision_ids=(write.entry.revision_id,),
            proposed_summary_lines=("DRAFTLINE one statement", "DRAFTLINE two statement"),
            rationale="independent summary proposal",
            idempotency_key="summ-1",
        ),
    )
    assert result.state == "candidate"
    drafts = conn.execute(
        "SELECT generation, ordinal, status, statement FROM summary_lines "
        "WHERE statement LIKE 'DRAFTLINE%' ORDER BY generation, ordinal"
    ).fetchall()
    assert len(drafts) == 2
    proposal_generation = int(drafts[0]["generation"])
    assert proposal_generation > current_generation
    assert all(int(row["generation"]) == proposal_generation for row in drafts)
    assert all(str(row["status"]) == "draft" for row in drafts)
    view = topics.get_topic(reader, GetTopicRequest(namespace="shared", slug="project/summarize"))
    assert "DRAFTLINE" not in json.dumps(view.model_dump(mode="json"))

    second = topics.consolidate(
        mentor,
        ReviewConsolidateRequest(
            operation=ConsolidationOperation.SUMMARIZE,
            namespace="shared",
            source_revision_ids=(write.entry.revision_id,),
            proposed_summary_lines=("DRAFTLINE three statement",),
            rationale="second independent summary proposal",
            idempotency_key="summ-2",
        ),
    )
    assert second.state == "candidate"
    generations = {
        int(row["generation"])
        for row in conn.execute(
            "SELECT generation FROM summary_lines WHERE statement LIKE 'DRAFTLINE%'"
        ).fetchall()
    }
    assert len(generations) == 2

    original_stable_id = topics_module.stable_id

    def colliding_stable_id(prefix: str, *parts: object, **kwargs: object) -> str:
        if prefix == "smlp":
            return "smlp_forced_collision"
        return original_stable_id(prefix, *parts, **kwargs)

    monkeypatch.setattr(topics_module, "stable_id", colliding_stable_id)
    entries_before = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    with pytest.raises(ServiceError) as excinfo:
        topics.consolidate(
            mentor,
            ReviewConsolidateRequest(
                operation=ConsolidationOperation.SUMMARIZE,
                namespace="shared",
                source_revision_ids=(write.entry.revision_id,),
                proposed_summary_lines=("COLLIDE one", "COLLIDE two"),
                rationale="forced ordinal collision",
                idempotency_key="summ-collide",
            ),
        )
    assert excinfo.value.code is ErrorCode.CONFLICT
    assert conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == entries_before
    assert (
        conn.execute("SELECT COUNT(*) FROM summary_lines WHERE statement LIKE 'COLLIDE%'").fetchone()[0] == 0
    )


def test_cleanup_orphaned_uploads_inside_transaction_defers_unlink(env: ServiceEnv) -> None:
    now = env.service._now()
    old = now - timedelta(hours=2)
    orphan = env.evidence.put(b"cleanup transaction rollback body\n", "text/plain")
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO evidence_objects "
            "(evidence_id, sha256, size_bytes, media_type, storage_path, redacted, created_at, revision_id) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, NULL)",
            (
                orphan.evidence_id,
                orphan.sha256,
                orphan.size_bytes,
                orphan.media_type,
                orphan.storage_path,
                iso(old),
            ),
        )
    with pytest.raises(RuntimeError), env.db.transaction() as conn:
        deleted = env.evidence.cleanup_orphaned_uploads(conn, now, grace_seconds=3600)
        assert deleted == 1
        assert env.evidence.exists(orphan.evidence_id) is True
        raise RuntimeError("abort cleanup")
    conn = env.db.connect()
    assert env.evidence.exists(orphan.evidence_id) is True
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM evidence_objects WHERE evidence_id = ?", (orphan.evidence_id,)
        ).fetchone()[0]
        == 1
    )


def test_nested_forget_commit_is_flushed_by_worker_cleanup(env: ServiceEnv) -> None:
    writer = _register(env, "writer")
    stored = env.evidence.put(b"nested commit evidence body\n", "text/plain")
    ref = EvidenceRef(
        evidence_id=stored.evidence_id,
        sha256=stored.sha256,
        size_bytes=stored.size_bytes,
        media_type="text/plain",
    )
    saved = env.service.knowledge.capture_checkpoint(
        writer,
        CaptureCheckpointRequest(
            namespace="shared",
            event="experiment_completed",
            idempotency_key="nested-forget",
            items=(
                CheckpointItem(
                    entry=EntryPayload(
                        kind=Kind.OBSERVATION,
                        title="nested forget",
                        claim="nested forget evidence claim",
                        evidence=(ref,),
                    )
                ),
            ),
        ),
    )
    entry_id = saved.items[0].entry_id
    with env.db.transaction():
        env.service.memory_forget(entry_id)
    # The outer transaction committed after memory_forget returned; the
    # content-free path ledger is processed by the maintenance worker.
    assert env.evidence.exists(stored.evidence_id) is True
    tick = manual_tick(env.config, env.service, now=env.service._now())
    assert tick["orphan_evidence_deleted"] >= 1
    assert env.evidence.exists(stored.evidence_id) is False
