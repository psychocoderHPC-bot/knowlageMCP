# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase E: mentor review queue, topics/summaries, consolidation, feedback."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import ServiceEnv, make_mentor
from knowlage_mcp.db import iso
from knowlage_mcp.feedback import FeedbackManager, feedback_priority_counts, utility_counts
from knowlage_mcp.knowledge import (
    ensure_topic,
    set_topic_parent,
)
from knowlage_mcp.models import (
    EntryPayload,
    ErrorCode,
    EvidenceClass,
    FeedbackCategory,
    Kind,
    Lifecycle,
    ProposeRevisionRequest,
    RecordFeedbackRequest,
    RecordRequest,
    ReviewFilters,
    ReviewResult,
    Scope,
    ServiceError,
    SessionInfo,
    SubmitReviewRequest,
)
from knowlage_mcp.review import ReviewManager
from knowlage_mcp.topics import (
    ConsolidationOperation,
    GetTopicRequest,
    ReviewConsolidateRequest,
    SummaryStatus,
    TopicManager,
    invalidate_for_revisions,
)


def _candidate(
    env: ServiceEnv, session: SessionInfo, claim: str = "phase e claim", *, title: str = "phase e"
) -> tuple[str, str]:
    write = env.service.record(
        session,
        RecordRequest(
            namespace="shared",
            entry=EntryPayload(kind=Kind.OBSERVATION, title=title, claim=claim),
        ),
    )
    return write.entry.entry_id, write.entry.revision_id


def _mentor_session(env: ServiceEnv) -> SessionInfo:
    mentor, _ = make_mentor(env)
    return mentor


def _submit(
    env: ServiceEnv,
    session: SessionInfo,
    entry_id: str,
    revision_id: str,
    job_id: str,
    lease_id: str | None,
    *,
    result: ReviewResult = ReviewResult.SUPPORTS,
    evidence: str = "independently verified source",
    method: str = "source inspection",
    conditions: str | None = None,
    limitations: str | None = None,
    evidence_class: EvidenceClass | None = None,
    idempotency_key: str | None = None,
) -> Any:
    return env.service.submit_review(
        session,
        SubmitReviewRequest(
            entry_id=entry_id,
            revision_id=revision_id,
            result=result,
            method=method,
            evidence=evidence,
            conditions=conditions,
            limitations=limitations,
            evidence_class=evidence_class,
            job_id=job_id,
            lease_id=lease_id,
            idempotency_key=idempotency_key,
        ),
    )


def _publish(
    env: ServiceEnv,
    entry_id: str,
    revision_id: str,
    *,
    evidence_class: EvidenceClass = EvidenceClass.SOURCE_CHECKED,
    tags: tuple[str, ...] = (),
) -> None:
    mentor = _mentor_session(env)
    job = env.service.review_next(mentor, ReviewFilters(tags=tags))
    assert job is not None
    assert job.revision_id == revision_id
    result = _submit(
        env,
        mentor,
        entry_id,
        revision_id,
        job.job_id,
        job.lease_id,
        evidence="independently inspected source",
        evidence_class=evidence_class,
        conditions="repository example/phase-e",
        limitations="single independent check",
    )
    assert result.published is True


def _topics(env: ServiceEnv) -> TopicManager:
    return TopicManager(env.config, env.db, env.service.knowledge, env.clock)


def _feedback(env: ServiceEnv) -> FeedbackManager:
    return FeedbackManager(env.config, env.db, env.service.knowledge, env.clock)


def _register(
    env: ServiceEnv,
    label: str,
    *,
    task: str | None = None,
    source: str | None = None,
    mode: str = "root",
    ticket: str | None = None,
):
    registration = env.service.register(
        mode=mode,
        ticket=ticket,
        label=label,
        task=task,
        source=source or label,
    )
    env.registrations.append(registration)
    return registration


# -- review eligibility, priority, CAS, evidence classes --------------


def test_review_priority_tiers_and_starvation_reservation(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    _plain_entry, plain_rev = _candidate(env, author, "priority plain", title="plain")
    _harmful_entry, harmful_rev = _candidate(env, author, "priority harmful", title="harmful")
    _correction_entry, correction_rev = _candidate(env, author, "priority correction", title="correction")
    _expensive_entry, expensive_rev = _candidate(env, author, "priority expensive", title="expensive")
    _stale_entry, stale_rev = _candidate(env, author, "priority stale", title="stale")
    with env.db.transaction() as conn:
        conn.execute("UPDATE revision_policy SET importance = 5 WHERE revision_id = ?", (expensive_rev,))
        conn.execute(
            "UPDATE revision_policy SET review_after = ? WHERE revision_id = ?",
            (iso(env.service._now() - timedelta(days=1)), stale_rev),
        )
        conn.execute(
            "UPDATE entry_revisions SET source_role = 'agent_reported_user' WHERE revision_id = ?",
            (correction_rev,),
        )
        harmful_agent = env.register(label="harmful-voter", source="voter")
        voter = env.session(harmful_agent)
        conn.execute(
            "INSERT INTO feedback (feedback_id, revision_id, namespace, task_binding, root_id, "
            "category, reason, created_at, updated_at) VALUES (?, ?, 'shared', ?, ?, 'misleading', "
            "'wrong', ?, ?)",
            (
                "fbk_test_harmful",
                harmful_rev,
                "tb",
                voter.root_agent_id,
                iso(env.service._now()),
                iso(env.service._now()),
            ),
        )
    manager = env.service.review
    conn = env.db.connect()
    scores = {
        revision_id: manager._priority(conn, revision_id, "unverified", 0.0)
        for revision_id in (plain_rev, harmful_rev, correction_rev, expensive_rev, stale_rev)
    }
    assert scores[harmful_rev] > scores[correction_rev] > scores[expensive_rev]
    assert scores[correction_rev] > scores[stale_rev] > scores[plain_rev]
    assert scores[expensive_rev] > scores[stale_rev]

    # A harmless candidate from before should win when a starvation lease is due.
    _old_entry, old_rev = _candidate(env, author, "starvation oldest", title="oldest")
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE review_jobs SET created_at = ? WHERE revision_id = ?",
            (iso(env.service._now() - timedelta(hours=10)), old_rev),
        )
        for index in range(9):
            conn.execute(
                "INSERT INTO audit_events (ts, actor_agent_id, action, object_type, object_id, "
                "details) VALUES (?, ?, 'review.lease', 'review_job', ?, '{}')",
                (iso(env.service._now() - timedelta(minutes=index)), author.agent_id, f"seed-{index}"),
            )
    mentor = _mentor_session(env)
    job = env.service.review_next(mentor, ReviewFilters(tags=()))
    assert job is not None
    assert job.revision_id == old_rev
    assert any(
        row["action"] == "review.lease" and "starvation_reserved" in str(row["details"])
        for row in env.db.connect().execute("SELECT action, details FROM audit_events").fetchall()
    )


def test_review_lease_id_capability_and_evidence_class_rules(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    entry_id, revision_id = _candidate(env, author, "evidence class claim", title="rules")
    mentor = _mentor_session(env)
    job = env.service.review_next(mentor)
    assert job is not None

    # Wrong lease id must not publish.
    with pytest.raises(ServiceError) as excinfo:
        _submit(env, mentor, entry_id, revision_id, job.job_id, "lse_wrong")
    assert excinfo.value.code is ErrorCode.REVIEW_INELIGIBLE
    assert (
        env.db.connect()
        .execute("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
        .fetchone()["lifecycle"]
        == "candidate"
    )

    # Re-lease after the rejected attempt and reject operator_confirmed and copied reports.
    job = env.service.review_next(mentor)
    assert job is not None
    with pytest.raises(ServiceError) as excinfo:
        _submit(
            env,
            mentor,
            entry_id,
            revision_id,
            job.job_id,
            job.lease_id,
            evidence_class=EvidenceClass.OPERATOR_CONFIRMED,
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    job = env.service.review_next(mentor)
    assert job is not None
    with pytest.raises(ServiceError) as excinfo:
        _submit(
            env,
            mentor,
            entry_id,
            revision_id,
            job.job_id,
            job.lease_id,
            evidence_class=EvidenceClass.REPRODUCED,
            evidence="trust me",
            method="said so",
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    # Peer report from the same family cannot be re-used as independent support.
    peer = env.session(_register(env, label="peer", source="peer"))
    peer_lease = env.service.review_next(peer)
    assert peer_lease is not None
    _submit(
        env,
        peer,
        entry_id,
        revision_id,
        peer_lease.job_id,
        peer_lease.lease_id,
        evidence="copied report output",
    )
    peer_mentor_request = env.service.request_mentor(peer, "shared", ["review", "publish"])
    env.service.approve(peer_mentor_request.request_id, role="mentor", namespace="shared")
    peer_mentor = env.service.authenticate(
        next(reg.session_token for reg in env.registrations if reg.agent_id == peer.agent_id)
    )
    job = env.service.review_next(peer_mentor)
    assert job is not None
    with pytest.raises(ServiceError) as excinfo:
        _submit(
            env,
            peer_mentor,
            entry_id,
            revision_id,
            job.job_id,
            job.lease_id,
            evidence="copied report output",
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT

    # Independent reproduced support needs environment context and publishes once.
    mentor2 = _mentor_session(env)
    job = env.service.review_next(mentor2)
    assert job is not None
    result = _submit(
        env,
        mentor2,
        entry_id,
        revision_id,
        job.job_id,
        job.lease_id,
        evidence="compiled and ran the reproduction in the matching environment",
        method="independent rerun",
        conditions="compiler gcc-15; backend cuda; host hal",
        evidence_class=EvidenceClass.REPRODUCED,
    )
    assert result.published is True
    assert result.evidence_class is EvidenceClass.REPRODUCED
    assert result.lifecycle is Lifecycle.PUBLISHED


def test_capability_routing_soft_prefers_matching_job(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    _entry_gpu, gpu_rev = _candidate(env, author, "requires gpu", title="gpu")
    entry_cpu, cpu_rev = _candidate(env, author, "cpu only", title="cpu")
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE entry_revisions SET tags = ? WHERE revision_id = ?",
            (json.dumps(["requires:gpu"]), gpu_rev),
        )
    fake_config = SimpleNamespace(
        review=SimpleNamespace(
            lease_seconds=600,
            max_attempts=3,
            starvation_every=0,
            capability_routing=True,
        )
    )
    manager = ReviewManager(fake_config, env.db, clock=env.clock)  # type: ignore[arg-type]
    mentor = env.session(_register(env, label="cpu-mentor", source="mentor"))
    request = env.service.request_mentor(mentor, "shared", ["review", "capability:cpu"])
    env.service.approve(request.request_id, role="mentor", namespace="shared")
    mentor = env.service.authenticate(
        next(reg.session_token for reg in env.registrations if reg.agent_id == mentor.agent_id)
    )
    job = manager.review_next(mentor, ReviewFilters(tags=()))
    assert job is not None
    assert job.revision_id == cpu_rev
    assert job.entry_id == entry_cpu


def test_inconclusive_requeue_and_operator_requeue_audit(env: ServiceEnv) -> None:
    env.config.review = env.config.review.model_copy(update={"max_attempts": 2})
    author = env.session(_register(env, label="author", source="author"))
    entry_id, revision_id = _candidate(env, author, "requeue probe claim", title="requeue")
    mentor = _mentor_session(env)
    for attempt in range(2):
        job = env.service.review_next(mentor)
        assert job is not None
        result = _submit(
            env,
            mentor,
            entry_id,
            revision_id,
            job.job_id,
            job.lease_id,
            result=ReviewResult.INCONCLUSIVE,
            evidence=f"missing gpu attempt {attempt}",
        )
        assert result.job_state == ("exhausted" if attempt == 1 else "queued")
        assert result.published is False
    row = (
        env.db.connect().execute("SELECT * FROM review_jobs WHERE revision_id = ?", (revision_id,)).fetchone()
    )
    assert row["state"] == "exhausted"
    assert row["attempts"] == 2
    assert env.service.review_next(mentor) is None
    assert env.service.review.list_exhausted()

    requeued = env.service.review.requeue_job(str(row["job_id"]), "new evidence ev-123")
    assert requeued["state"] == "queued"
    stored = (
        env.db.connect()
        .execute("SELECT state, attempts, lease_owner FROM review_jobs WHERE job_id = ?", (row["job_id"],))
        .fetchone()
    )
    assert stored["state"] == "queued"
    assert stored["attempts"] == 0
    assert stored["lease_owner"] is None
    audits = (
        env.db.connect()
        .execute("SELECT action, details FROM audit_events WHERE action LIKE '%requeue%'")
        .fetchall()
    )
    assert audits
    blob = json.dumps([dict(a) for a in audits])
    assert str(row["job_id"]) in blob and "new evidence ev-123" in blob
    assert "requeue probe claim" not in blob
    with pytest.raises(ServiceError) as excinfo:
        env.service.review.requeue_job(str(row["job_id"]), "   ")
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT

    # After a fresh lease the revision can be published at the same evidence class.
    job = env.service.review_next(mentor)
    assert job is not None
    published = _submit(
        env,
        mentor,
        entry_id,
        revision_id,
        job.job_id,
        job.lease_id,
        evidence="independent rerun on new GPU evidence",
        method="independent rerun",
        conditions="gpu available",
    )
    assert published.published is True


def test_duplicate_and_out_of_scope_remove_pending_discovery(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    base_entry, base_rev = _candidate(env, author, "canonical base claim", title="canonical")
    _publish(env, base_entry, base_rev)
    writer = env.session(_register(env, label="writer", source="writer"))
    duplicate_proposal = env.service.propose_revision(
        writer,
        ProposeRevisionRequest(
            entry_id=base_entry,
            expected_revision=base_rev,
            entry=EntryPayload(
                kind=Kind.OBSERVATION,
                title="canonical duplicate proposal",
                claim="duplicate wording claim",
            ),
        ),
    )
    assert duplicate_proposal.pending_revision_id is not None
    dup_rev = duplicate_proposal.pending_revision_id
    mentor = _mentor_session(env)
    job = env.service.review_next(mentor, ReviewFilters(namespace="shared"))
    assert job is not None and job.revision_id == dup_rev
    result = _submit(
        env,
        mentor,
        base_entry,
        dup_rev,
        job.job_id,
        job.lease_id,
        result=ReviewResult.DUPLICATE,
        evidence=f"same meaning as {base_rev}",
    )
    assert result.published is False
    assert result.job_state == "done"
    assert result.lifecycle is Lifecycle.ARCHIVED
    conn = env.db.connect()
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM discovery WHERE revision_id = ? AND slot = 'pending'", (dup_rev,)
        ).fetchone()[0]
        == 0
    )
    edge = conn.execute(
        "SELECT relation FROM provenance_edges WHERE from_revision_id = ? AND to_revision_id = ? "
        "AND relation = 'duplicate_of'",
        (dup_rev, base_rev),
    ).fetchone()
    assert edge is not None
    assert (
        conn.execute("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (base_rev,)).fetchone()[
            "lifecycle"
        ]
        == "published"
    )

    # out_of_scope archives a separate candidate and leaves no pending discovery.
    scope_proposal = env.service.propose_revision(
        writer,
        ProposeRevisionRequest(
            entry_id=base_entry,
            expected_revision=base_rev,
            entry=EntryPayload(
                kind=Kind.OBSERVATION,
                title="scope mismatch proposal",
                claim="out of scope wording",
            ),
        ),
    )
    assert scope_proposal.pending_revision_id is not None
    scope_rev = scope_proposal.pending_revision_id
    mentor2 = _mentor_session(env)
    job2 = env.service.review_next(mentor2, ReviewFilters(namespace="shared"))
    assert job2 is not None and job2.revision_id == scope_rev
    out = _submit(
        env,
        mentor2,
        base_entry,
        scope_rev,
        job2.job_id,
        job2.lease_id,
        result=ReviewResult.OUT_OF_SCOPE,
        evidence="scope mismatch: different repository",
    )
    assert out.published is False
    assert out.job_state == "done"
    assert out.lifecycle is Lifecycle.ARCHIVED
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM discovery WHERE revision_id = ? AND slot = 'pending'", (scope_rev,)
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (base_rev,)).fetchone()[
            "lifecycle"
        ]
        == "published"
    )


def test_contradiction_preserves_base_and_rejects_environment_mismatch(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    entry_id, base_rev = _candidate(env, author, "gcc15 build succeeds", title="env")
    with env.db.transaction() as conn:
        scope = json.dumps({"compiler": "gcc-15", "backend": "cuda"})
        conn.execute(
            "UPDATE entry_revisions SET scope = ?, conditions = ? WHERE revision_id = ?",
            (scope, "compiler gcc-15; backend cuda", base_rev),
        )
    _publish(env, entry_id, base_rev)
    writer = env.session(_register(env, label="writer", source="writer"))
    conflict = env.service.propose_revision(
        writer,
        ProposeRevisionRequest(
            entry_id=entry_id,
            expected_revision=base_rev,
            entry=EntryPayload(
                kind=Kind.OBSERVATION,
                title="env conflict",
                claim="gcc15 build fails",
                conditions="compiler gcc-15; backend cuda",
                provenance=(
                    __import__("knowlage_mcp.models", fromlist=["ProvenanceRef"]).ProvenanceRef(
                        to_revision_id=base_rev, relation="contradicts"
                    ),
                ),
                scope=Scope(compiler="gcc-15", backend="cuda"),
            ),
        ),
    )
    assert conflict.pending_revision_id is not None
    conflict_rev = conflict.pending_revision_id
    mentor = _mentor_session(env)
    job = env.service.review_next(mentor, ReviewFilters(namespace="shared"))
    assert job is not None and job.revision_id == conflict_rev
    with pytest.raises(ServiceError) as excinfo:
        _submit(
            env,
            mentor,
            entry_id,
            conflict_rev,
            job.job_id,
            job.lease_id,
            result=ReviewResult.CONTRADICTS,
            method="independent rerun",
            evidence="build fails under gcc-13",
            conditions="compiler gcc-13",
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    conn = env.db.connect()
    assert (
        conn.execute("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (base_rev,)).fetchone()[
            "lifecycle"
        ]
        == "published"
    )
    assert conn.execute(
        "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (conflict_rev,)
    ).fetchone()["lifecycle"] in {"candidate", "disputed"}

    # Compatible conditions keep both sides and mark the competing proposal disputed.
    mentor2 = _mentor_session(env)
    job2 = env.service.review_next(mentor2, ReviewFilters(namespace="shared"))
    assert job2 is not None and job2.revision_id == conflict_rev
    result = _submit(
        env,
        mentor2,
        entry_id,
        conflict_rev,
        job2.job_id,
        job2.lease_id,
        result=ReviewResult.CONTRADICTS,
        method="independent rerun",
        evidence="build fails under the same gcc-15 environment",
        conditions="compiler gcc-15; backend cuda",
    )
    assert result.published is False
    assert result.lifecycle is Lifecycle.DISPUTED
    assert (
        env.db.connect()
        .execute("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (conflict_rev,))
        .fetchone()["lifecycle"]
        == "disputed"
    )
    assert (
        env.db.connect()
        .execute("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (base_rev,))
        .fetchone()["lifecycle"]
        == "published"
    )
    assert (
        env.db.connect()
        .execute("SELECT conditions FROM entry_revisions WHERE revision_id = ?", (base_rev,))
        .fetchone()["conditions"]
        == "compiler gcc-15; backend cuda"
    )


def test_competing_approval_cas_raises_and_keeps_newer_base(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    entry_id, base_rev = _candidate(env, author, "cas base", title="cas")
    _publish(env, entry_id, base_rev)
    writer_a = env.session(_register(env, label="a", source="a"))
    writer_b = env.session(_register(env, label="b", source="b"))
    first = env.service.propose_revision(
        writer_a,
        ProposeRevisionRequest(
            entry_id=entry_id,
            expected_revision=base_rev,
            entry=EntryPayload(kind=Kind.OBSERVATION, title="cas", claim="replacement one"),
        ),
    )
    second = env.service.propose_revision(
        writer_b,
        ProposeRevisionRequest(
            entry_id=entry_id,
            expected_revision=base_rev,
            entry=EntryPayload(kind=Kind.OBSERVATION, title="cas", claim="replacement two"),
        ),
    )
    assert first.pending_revision_id and second.pending_revision_id
    mentor = _mentor_session(env)
    job = env.service.review_next(mentor, ReviewFilters(namespace="shared"))
    assert job is not None
    published = _submit(
        env,
        mentor,
        entry_id,
        job.revision_id,
        job.job_id,
        job.lease_id,
        evidence="checked replacement",
    )
    assert published.published is True
    winner = job.revision_id
    job2 = env.service.review_next(mentor, ReviewFilters(namespace="shared"))
    assert job2 is not None
    loser = job2.revision_id
    with pytest.raises(ServiceError) as excinfo:
        _submit(
            env,
            mentor,
            entry_id,
            loser,
            job2.job_id,
            job2.lease_id,
            evidence="checked competing replacement",
        )
    assert excinfo.value.code is ErrorCode.CONFLICT
    conn = env.db.connect()
    assert (
        conn.execute("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()[
            "current_revision_id"
        ]
        == winner
    )
    assert (
        conn.execute("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (loser,)).fetchone()[
            "lifecycle"
        ]
        == "candidate"
    )
    assert (
        conn.execute("SELECT state FROM review_jobs WHERE job_id = ?", (job2.job_id,)).fetchone()["state"]
        == "queued"
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'review.cas_conflict'").fetchone()[0]
        == 1
    )


# -- topics and summaries --------------------------------------------


def test_topic_slug_aliases_resolution_and_cycle_guard(env: ServiceEnv) -> None:
    topics = _topics(env)
    with env.db.transaction() as conn:
        topic_id = topics.resolve_or_create(conn, "shared", "Project/Phase E SIMD", env.service._now())
        row = conn.execute("SELECT slug, parent_id FROM topics WHERE topic_id = ?", (topic_id,)).fetchone()
        assert row["slug"] == "project/phase-e-simd"
        assert row["parent_id"] is not None
        parent_slug = conn.execute(
            "SELECT slug FROM topics WHERE topic_id = ?", (row["parent_id"],)
        ).fetchone()["slug"]
        assert parent_slug == "project"
        assert topics.add_alias(conn, "shared", topic_id, "simd", env.service._now()) == ("simd",)
        assert topics.resolve(conn, "shared", "simd") == topic_id
        assert topics.resolve(conn, "other", "simd") is None
        # Namespace-local topics: the same slug in another namespace is distinct.
        env.service.namespace_create("other", kind="shared")
        other_id = topics.resolve_or_create(conn, "other", "Project/Phase E SIMD", env.service._now())
        assert other_id != topic_id
        assert topics.resolve_or_create(conn, "other", "project/phase-e-simd", env.service._now()) == other_id
        # Alias reuse across topics in the same namespace is rejected.
        other_topic = topics.resolve_or_create(conn, "shared", "project/other", env.service._now())
        with pytest.raises(ServiceError) as excinfo:
            topics.add_alias(conn, "shared", other_topic, "simd", env.service._now())
        assert excinfo.value.code in {ErrorCode.CONFLICT, ErrorCode.INVALID_ARGUMENT}
        root = ensure_topic(conn, namespace="shared", slug="cycle/a", at=env.service._now())
        child = ensure_topic(
            conn, namespace="shared", slug="cycle/a/b", parent_id=root, at=env.service._now()
        )
        with pytest.raises(ServiceError) as excinfo:
            set_topic_parent(conn, namespace="shared", topic_id=root, parent_id=child, at=env.service._now())
        assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
        # Path resolution never creates a cycle.
        topics.resolve_or_create(conn, "shared", "cycle/a/b/a", env.service._now())
    parent_map = {
        str(row["topic_id"]): row["parent_id"]
        for row in env.db.connect().execute("SELECT topic_id, parent_id FROM topics").fetchall()
    }
    for start in parent_map:
        seen: set[str] = set()
        current: str | None = start
        while current is not None:
            assert current not in seen
            seen.add(current)
            current = parent_map.get(current)


def test_rebuild_get_topic_stale_blocking_and_budget(env: ServiceEnv) -> None:
    topics = _topics(env)
    author = env.session(_register(env, label="author", source="author"))
    published: list[tuple[str, str]] = []
    for index in range(2):
        entry_id, revision_id = _candidate(
            env,
            author,
            f"TOPICSOURCE{index} complete claim under conditions",
            title=f"topic source {index}",
        )
        with env.db.transaction() as conn:
            conn.execute(
                "UPDATE entry_revisions SET conditions = ? WHERE revision_id = ?",
                (f"condition {index}", revision_id),
            )
            topics.link_revision(
                conn, "shared", revision_id, ["project/phase-e", "technology/cuda"], env.service._now()
            )
        _publish(env, entry_id, revision_id)
        published.append((entry_id, revision_id))
    r1 = published[0][1]
    r2 = published[1][1]
    conn = env.db.connect()
    topic_id = conn.execute(
        "SELECT topic_id FROM topics WHERE namespace = 'shared' AND slug = 'technology/cuda'"
    ).fetchone()["topic_id"]
    rebuilt = topics.rebuild_topic(str(topic_id), "shared", worker_owner="worker-1")
    assert rebuilt["lines"] == 2
    assert rebuilt["generation"] >= 1
    rows = conn.execute(
        "SELECT l.line_id, l.statement, l.status FROM summary_lines l WHERE l.topic_id = ? "
        "AND l.status IN ('current', 'ready')",
        (topic_id,),
    ).fetchall()
    assert rows
    sources = conn.execute(
        "SELECT ss.revision_id FROM summary_sources ss JOIN summary_lines l ON l.line_id = ss.line_id "
        "WHERE l.topic_id = ? AND l.status IN ('current', 'ready')",
        (topic_id,),
    ).fetchall()
    assert {str(row["revision_id"]) for row in sources} == {r1, r2}

    reader = env.session(_register(env, label="reader", source="reader"))
    view = topics.get_topic(
        reader, GetTopicRequest(namespace="shared", slug="technology/cuda", max_bytes=2400)
    )
    assert view.statements
    assert all(statement.status is SummaryStatus.READY for statement in view.statements)
    assert {rid for statement in view.statements for rid in statement.revision_ids} >= {r1, r2}
    assert all(statement.last_verified_at is not None for statement in view.statements)
    assert all(statement.evidence_class is EvidenceClass.SOURCE_CHECKED for statement in view.statements)
    assert view.approx_bytes > 0 and view.estimated_tokens >= 1
    assert view.approx_bytes <= 2400

    # Delayed worker line against an older generation is never served.
    old_generation = rebuilt["generation"] - 1
    with env.db.transaction() as tx:
        now = iso(env.service._now())
        tx.execute(
            "INSERT INTO summary_lines (line_id, topic_id, namespace, generation, ordinal, statement, "
            "scope, status, created_at, updated_at) VALUES ('line_delayed', ?, 'shared', ?, 99, "
            "'DELAYEDTOKEN stale line', '{}', 'current', ?, ?)",
            (topic_id, old_generation, now, now),
        )
        tx.execute("INSERT INTO summary_sources (line_id, revision_id) VALUES ('line_delayed', ?)", (r2,))
    delayed_view = topics.get_topic(
        reader, GetTopicRequest(namespace="shared", slug="technology/cuda", max_bytes=2400)
    )
    assert "DELAYEDTOKEN" not in json.dumps(delayed_view.model_dump(mode="json"))

    # Retracting one source blocks its statement at read time even before rebuild.
    env.service.memory_retract(published[1][0], "no longer valid")
    after_retract = topics.get_topic(
        reader, GetTopicRequest(namespace="shared", slug="technology/cuda", max_bytes=2400)
    )
    blob = json.dumps(after_retract.model_dump(mode="json"))
    assert "TOPICSOURCE1" not in blob
    assert r2 not in blob

    # Invalidation bumps generation and blocks old lines; rebuild restores only
    # currently valid sources and supports a CAS expectation.
    with env.db.transaction() as tx:
        invalidate_for_revisions(tx, [r1], env.service._now(), reason="dispute")
    stale_view = topics.get_topic(
        reader, GetTopicRequest(namespace="shared", slug="technology/cuda", max_bytes=2400)
    )
    assert stale_view.statements == ()
    assert any("stale" in warning for warning in stale_view.warnings)
    with pytest.raises(ServiceError) as excinfo:
        topics.rebuild_topic(
            str(topic_id),
            "shared",
            worker_owner="worker-2",
            expected_generation=rebuilt["generation"],
        )
    assert excinfo.value.code is ErrorCode.STALE_SNAPSHOT

    # Budget truncation returns a consistent envelope; impossible budget rejects.
    full = topics.get_topic(reader, GetTopicRequest(namespace="shared", slug="technology/cuda"))
    small = topics.get_topic(
        reader,
        GetTopicRequest(namespace="shared", slug="technology/cuda", max_bytes=500),
    )
    assert small.approx_bytes <= 500
    assert small.approx_bytes == len(
        json.dumps(small.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode()
    )
    assert small.estimated_tokens == (small.approx_bytes + 3) // 4
    if len(full.statements) > len(small.statements):
        assert small.truncated is True
    with pytest.raises(ServiceError) as excinfo:
        topics.get_topic(
            reader,
            GetTopicRequest(namespace="shared", slug="technology/cuda", max_bytes=10),
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT


def test_review_consolidate_mentor_only_independent_review_and_m06_rejections(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    entry_id, source_rev = _candidate(env, author, "consolidation source claim", title="consolidation source")
    _publish(env, entry_id, source_rev)
    topics = _topics(env)
    now = env.service._now()
    with env.db.transaction() as conn:
        topics.link_revision(conn, "shared", source_rev, ["project/phase-e"], now)

    # Non-mentor cannot consolidate.
    peer = env.session(_register(env, label="peer", source="peer"))
    with pytest.raises(ServiceError) as excinfo:
        topics.consolidate(
            peer,
            ReviewConsolidateRequest(
                operation=ConsolidationOperation.CORRECTION,
                namespace="shared",
                source_revision_ids=(source_rev,),
                proposed_claim="peer proposal should fail",
                rationale="not allowed",
            ),
        )
    assert excinfo.value.code is ErrorCode.FORBIDDEN

    # Cross-namespace sources are rejected before any write.
    env.service.namespace_create("other", kind="shared")
    other = env.service.memory_add(
        kind="observation",
        namespace="other",
        text="OTHERNS token source",
        title="other",
    )
    mentor = _mentor_session(env)
    with pytest.raises(ServiceError) as excinfo:
        topics.consolidate(
            mentor,
            ReviewConsolidateRequest(
                operation=ConsolidationOperation.SUMMARIZE,
                namespace="shared",
                source_revision_ids=(source_rev, other.entry.revision_id),
                proposed_summary_lines=("CROSSTOKEN must not persist",),
                rationale="mixed access must be rejected",
            ),
        )
    assert excinfo.value.code in {ErrorCode.INVALID_ARGUMENT, ErrorCode.FORBIDDEN, ErrorCode.CONFLICT}
    assert "CROSSTOKEN" not in json.dumps(
        [dict(row) for row in env.db.connect().execute("SELECT * FROM audit_events").fetchall()],
        default=str,
    )
    assert (
        env.db.connect()
        .execute("SELECT COUNT(*) FROM summary_lines WHERE statement LIKE '%CROSSTOKEN%'")
        .fetchone()[0]
        == 0
    )

    # Self-authored consolidation is rejected without publishing anything.
    self_mentor_request = env.service.request_mentor(author, "shared", ["review", "publish"])
    env.service.approve(self_mentor_request.request_id, role="mentor", namespace="shared")
    self_mentor = env.service.authenticate(
        next(reg.session_token for reg in env.registrations if reg.agent_id == author.agent_id)
    )
    with pytest.raises(ServiceError) as excinfo:
        topics.consolidate(
            self_mentor,
            ReviewConsolidateRequest(
                operation=ConsolidationOperation.SUMMARIZE,
                namespace="shared",
                source_revision_ids=(source_rev,),
                proposed_summary_lines=("SELFCONSOLIDATE must stay draft",),
                rationale="requires independent review",
            ),
        )
    assert excinfo.value.code in {
        ErrorCode.FORBIDDEN,
        ErrorCode.REVIEW_INELIGIBLE,
        ErrorCode.INVALID_ARGUMENT,
    }
    assert (
        env.db.connect()
        .execute(
            "SELECT COUNT(*) FROM summary_lines WHERE statement LIKE '%SELFCONSOLIDATE%' "
            "AND status IN ('current', 'ready')"
        )
        .fetchone()[0]
        == 0
    )

    # An independent mentor proposes a correction; the creator cannot review it.
    independent = _mentor_session(env)
    proposal = topics.consolidate(
        independent,
        ReviewConsolidateRequest(
            operation=ConsolidationOperation.CORRECTION,
            namespace="shared",
            source_revision_ids=(source_rev,),
            scope=Scope(repository="example/phase-e"),
            proposed_claim="PROPOSALTOKEN independent correction",
            rationale="requires independent review before publication",
            idempotency_key="consolidate-1",
        ),
    )
    assert proposal.proposal_id
    assert proposal.state == "candidate"
    assert proposal.entry_id and proposal.revision_id and proposal.job_id
    replay = topics.consolidate(
        independent,
        ReviewConsolidateRequest(
            operation=ConsolidationOperation.CORRECTION,
            namespace="shared",
            source_revision_ids=(source_rev,),
            scope=Scope(repository="example/phase-e"),
            proposed_claim="PROPOSALTOKEN independent correction",
            rationale="requires independent review before publication",
            idempotency_key="consolidate-1",
        ),
    )
    assert replay.proposal_id == proposal.proposal_id
    with pytest.raises(ServiceError) as excinfo:
        topics.consolidate(
            independent,
            ReviewConsolidateRequest(
                operation=ConsolidationOperation.CORRECTION,
                namespace="shared",
                source_revision_ids=(source_rev,),
                proposed_claim="CHANGED proposal",
                rationale="changed payload",
                idempotency_key="consolidate-1",
            ),
        )
    assert excinfo.value.code is ErrorCode.CONFLICT
    conn = env.db.connect()
    assert (
        conn.execute(
            "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (proposal.revision_id,)
        ).fetchone()["lifecycle"]
        == "candidate"
    )
    # Creator cannot lease its own proposal.
    own_job = env.service.review_next(independent, ReviewFilters(namespace="shared"))
    assert own_job is None or own_job.revision_id != proposal.revision_id
    # Independent reviewer publishes it.
    reviewer = _mentor_session(env)
    job = env.service.review_next(reviewer, ReviewFilters(namespace="shared"))
    assert job is not None
    assert job.revision_id == proposal.revision_id
    # Filter by entry to target the correction proposal deterministically.
    while job is not None and job.revision_id != proposal.revision_id:
        _submit(
            env,
            reviewer,
            job.entry_id,
            job.revision_id,
            job.job_id,
            job.lease_id,
            result=ReviewResult.OUT_OF_SCOPE,
            evidence="not the target proposal",
        )
        job = env.service.review_next(reviewer, ReviewFilters(namespace="shared"))
    assert job is not None and job.revision_id == proposal.revision_id
    result = _submit(
        env,
        reviewer,
        proposal.entry_id,
        proposal.revision_id,
        job.job_id,
        job.lease_id,
        evidence="checked the proposed consolidation sources",
    )
    assert result.published is True


# -- feedback and utility accounting ---------------------------------


def test_feedback_effective_vote_dedupe_idempotency_and_utility(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    entry_id, revision_id = _candidate(env, author, "feedback target claim", title="feedback")
    _publish(env, entry_id, revision_id)
    voter_reg = _register(env, "voter", task="phase-e-task", source="voter")
    voter = env.session(voter_reg)
    manager = _feedback(env)
    first = manager.record_feedback(
        voter,
        RecordFeedbackRequest(
            revision_id=revision_id,
            feedback=FeedbackCategory.HELPFUL,
            reason="avoided_reinvestigation",
            estimated_time_saved_minutes=30,
            idempotency_key="fb-first",
        ),
    )
    assert first.effective is True
    assert first.idempotent is False
    for index in range(5):
        repeated = manager.record_feedback(
            voter,
            RecordFeedbackRequest(
                revision_id=revision_id,
                feedback=FeedbackCategory.HELPFUL,
                idempotency_key=f"fb-repeat-{index}",
            ),
        )
        assert repeated.feedback_id == first.feedback_id
        assert repeated.effective is False
    replay = manager.record_feedback(
        voter,
        RecordFeedbackRequest(
            revision_id=revision_id,
            feedback=FeedbackCategory.HELPFUL,
            reason="avoided_reinvestigation",
            estimated_time_saved_minutes=30,
            idempotency_key="fb-first",
        ),
    )
    assert replay.feedback_id == first.feedback_id
    assert replay.idempotent is True
    with pytest.raises(ServiceError) as excinfo:
        manager.record_feedback(
            voter,
            RecordFeedbackRequest(
                revision_id=revision_id,
                feedback=FeedbackCategory.HELPFUL,
                idempotency_key="fb-first",
            ),
        )
    assert excinfo.value.code is ErrorCode.CONFLICT
    conn = env.db.connect()
    assert (
        conn.execute("SELECT COUNT(*) FROM feedback WHERE revision_id = ?", (revision_id,)).fetchone()[0] == 1
    )
    breakdown = manager.utility_counts([revision_id])[revision_id]
    assert breakdown.helpful == 1
    assert breakdown.total_effective == 1
    assert breakdown.utility == pytest.approx((1 + 2) / (1 + 4))

    # A different root family adds a second effective contribution; ranking
    # utility counts one effective vote per root/revision.
    ticket = env.service.delegate_child(voter, ttl_s=600).ticket
    child_reg = _register(env, "voter-child", mode="child", ticket=ticket, source="voter-child")
    child = env.session(child_reg)
    child_result = manager.record_feedback(
        child,
        RecordFeedbackRequest(
            revision_id=revision_id,
            feedback=FeedbackCategory.MISLEADING,
        ),
    )
    # Children inherit the root task binding, so this is the same effective vote.
    assert child_result.effective is False
    assert child_result.feedback_id == first.feedback_id
    other_voter = env.session(_register(env, "voter-other-root", task="other-task", source="voter2"))
    other_result = manager.record_feedback(
        other_voter,
        RecordFeedbackRequest(
            revision_id=revision_id,
            feedback=FeedbackCategory.MISLEADING,
        ),
    )
    assert other_result.effective is True
    assert other_result.feedback_id != first.feedback_id
    breakdown = utility_counts(conn, [revision_id])[revision_id]
    assert breakdown.total_effective == 2
    assert breakdown.helpful == 1
    assert breakdown.misleading == 1
    assert breakdown.utility == pytest.approx((1 + 2) / (2 + 4))
    harmful, helpful = feedback_priority_counts(conn, revision_id)
    assert harmful == 1 and helpful == 1


def test_feedback_visibility_task_and_harmful_flag(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    entry_id, revision_id = _candidate(env, author, "feedback visibility claim", title="visibility")
    # Missing task association is rejected.
    no_task = env.session(_register(env, label="no-task", source="no-task"))
    manager = _feedback(env)
    with pytest.raises(ServiceError) as excinfo:
        manager.record_feedback(
            no_task, RecordFeedbackRequest(revision_id=revision_id, feedback=FeedbackCategory.HELPFUL)
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT

    voter = env.session(_register(env, "voter", task="task-1", source="voter"))
    result = manager.record_feedback(
        voter, RecordFeedbackRequest(revision_id=revision_id, feedback=FeedbackCategory.MISLEADING)
    )
    assert result.effective is True
    conn = env.db.connect()
    assert feedback_priority_counts(conn, revision_id) == (1, 0)

    # Unreadable namespace is rejected.
    outsider = env.session(_register(env, label="outsider", task="task-2", source="outsider"))
    env.service.namespace_create("private-ns", kind="personal")
    private_write = env.service.memory_add(
        kind="observation", namespace="private-ns", text="private claim", title="private"
    )
    with pytest.raises(ServiceError) as excinfo:
        manager.record_feedback(
            outsider,
            RecordFeedbackRequest(
                revision_id=private_write.entry.revision_id, feedback=FeedbackCategory.HELPFUL
            ),
        )
    assert excinfo.value.code is ErrorCode.FORBIDDEN

    # Archived revisions are not visible.
    env.service.memory_retract(entry_id, "archived")
    with pytest.raises(ServiceError) as excinfo:
        manager.record_feedback(
            voter, RecordFeedbackRequest(revision_id=revision_id, feedback=FeedbackCategory.OUTDATED)
        )
    assert excinfo.value.code is ErrorCode.NOT_FOUND


def test_review_publication_invalidates_linked_topic_and_forget_blocks_read(env: ServiceEnv) -> None:
    topics = _topics(env)
    author = env.session(_register(env, label="author", source="author"))
    entry_id, revision_id = _candidate(
        env, author, "FORGETSOURCE leaked summary claim", title="forget source"
    )
    with env.db.transaction() as conn:
        topics.link_revision(
            conn,
            "shared",
            revision_id,
            ["project/forget-test"],
            env.service._now(),
        )
    _publish(env, entry_id, revision_id)
    conn = env.db.connect()
    topic_id = str(
        conn.execute(
            "SELECT topic_id FROM topics WHERE namespace = 'shared' AND slug = 'project/forget-test'"
        ).fetchone()["topic_id"]
    )
    first = topics.rebuild_topic(topic_id, "shared", worker_owner="worker-a")
    reader = env.session(_register(env, label="reader", source="reader"))
    view = topics.get_topic(
        reader, GetTopicRequest(namespace="shared", slug="project/forget-test", max_bytes=2400)
    )
    assert any("FORGETSOURCE" in statement.statement for statement in view.statements)

    # Forgetting the source removes it and blocks derived lines at read time.
    env.service.memory_forget(entry_id)
    after = topics.get_topic(
        reader, GetTopicRequest(namespace="shared", slug="project/forget-test", max_bytes=2400)
    )
    blob = json.dumps(after.model_dump(mode="json"))
    assert "FORGETSOURCE" not in blob
    assert revision_id not in blob
    assert (
        conn.execute("SELECT COUNT(*) FROM summary_sources WHERE revision_id = ?", (revision_id,)).fetchone()[
            0
        ]
        == 0
    )
    assert first["generation"] >= 1

    # A delayed summary generation written after forget is never served.
    with env.db.transaction() as tx:
        tx.execute(
            "INSERT INTO summary_lines (line_id, topic_id, namespace, generation, ordinal, statement, "
            "scope, status, created_at, updated_at) VALUES ('line_late', ?, 'shared', 0, 0, "
            "'LATETOKEN resurrected', '{}', 'current', ?, ?)",
            (topic_id, iso(env.service._now()), iso(env.service._now())),
        )
    late = topics.get_topic(
        reader, GetTopicRequest(namespace="shared", slug="project/forget-test", max_bytes=2400)
    )
    assert "LATETOKEN" not in json.dumps(late.model_dump(mode="json"))


def test_topic_invalidate_event_and_scope_filtering(env: ServiceEnv) -> None:
    topics = _topics(env)
    author = env.session(_register(env, label="author", source="author"))
    entry_id, revision_id = _candidate(env, author, "scope filtered summary claim", title="scope")
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE entry_revisions SET scope = ? WHERE revision_id = ?",
            (json.dumps({"repository": "example/phase-e", "backend": "cuda"}), revision_id),
        )
        topics.link_revision(conn, "shared", revision_id, ["technology/gpu-summary"], env.service._now())
    _publish(env, entry_id, revision_id)
    conn = env.db.connect()
    topic_id = str(
        conn.execute("SELECT topic_id FROM topics WHERE slug = 'technology/gpu-summary'").fetchone()[
            "topic_id"
        ]
    )
    topics.rebuild_topic(topic_id, "shared", worker_owner="worker")
    reader = env.session(_register(env, label="reader", source="reader"))
    matched = topics.get_topic(
        reader,
        GetTopicRequest(
            namespace="shared",
            slug="technology/gpu-summary",
            scope=Scope(repository="example/phase-e", backend="cuda"),
        ),
    )
    assert matched.statements
    mismatched = topics.get_topic(
        reader,
        GetTopicRequest(
            namespace="shared",
            slug="technology/gpu-summary",
            scope=Scope(repository="other/repo"),
        ),
    )
    assert mismatched.statements == ()

    # Event-driven invalidation marks generation stale and queues a rebuild.
    before = topics.get_topic(reader, GetTopicRequest(namespace="shared", slug="technology/gpu-summary"))
    assert before.statements
    with env.db.transaction() as tx:
        topics.invalidate_event(
            tx,
            {"action": "disputed", "entry_id": entry_id, "revision_id": revision_id},
            env.service._now(),
        )
    stale = topics.get_topic(reader, GetTopicRequest(namespace="shared", slug="technology/gpu-summary"))
    assert stale.statements == ()
    assert any("stale" in warning for warning in stale.warnings)
    outbox = conn.execute(
        "SELECT operation, status FROM outbox WHERE operation = 'topic.rebuild' ORDER BY created_at"
    ).fetchall()
    assert outbox and all(row["operation"] == "topic.rebuild" for row in outbox)


def test_feedback_forget_and_cached_revocation_blocked(env: ServiceEnv) -> None:
    author = env.session(_register(env, label="author", source="author"))
    entry_id, revision_id = _candidate(env, author, "revoked feedback target", title="revoked")
    _publish(env, entry_id, revision_id)
    voter = env.session(_register(env, "voter", task="revoke-task", source="voter"))
    manager = _feedback(env)
    request = RecordFeedbackRequest(
        revision_id=revision_id,
        feedback=FeedbackCategory.HELPFUL,
        idempotency_key="revoke-fb-1",
    )
    first = manager.record_feedback(voter, request)
    assert first.effective is True
    # Forgetting purges feedback and prevents cached replay.
    env.service.memory_forget(entry_id)
    with pytest.raises(ServiceError) as excinfo:
        manager.record_feedback(voter, request)
    assert excinfo.value.code in {ErrorCode.NOT_FOUND, ErrorCode.CONFLICT}
    assert (
        env.db.connect()
        .execute("SELECT COUNT(*) FROM feedback WHERE revision_id = ?", (revision_id,))
        .fetchone()[0]
        == 0
    )
