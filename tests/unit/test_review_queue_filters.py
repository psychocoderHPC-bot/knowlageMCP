# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for review_next renewal filters, capabilities, and expiry."""

from __future__ import annotations

import concurrent.futures
import json
import threading
from datetime import timedelta
from typing import Any

import pytest

from conftest import ServiceEnv, build_env, make_mentor
from knowlage_mcp.db import iso
from knowlage_mcp.models import (
    EntryPayload,
    ErrorCode,
    Kind,
    RecordRequest,
    ReviewFilters,
    ReviewJob,
    ReviewResult,
    Scope,
    ServiceError,
    SessionInfo,
    SubmitReviewRequest,
)


def _candidate(
    env: ServiceEnv,
    session: SessionInfo,
    claim: str,
    *,
    tags: tuple[str, ...] = (),
    kind: Kind = Kind.OBSERVATION,
    scope: Scope | None = None,
    importance: int | None = None,
) -> tuple[str, str]:
    write = env.service.record(
        session,
        RecordRequest(
            namespace="shared",
            entry=EntryPayload(
                kind=kind,
                title=claim[:60],
                claim=claim,
                tags=tags,
                scope=scope or Scope(),
            ),
        ),
    )
    revision_id = write.entry.revision_id
    if importance is not None:
        with env.db.transaction() as conn:
            conn.execute(
                "UPDATE revision_policy SET importance = ? WHERE revision_id = ?",
                (importance, revision_id),
            )
    return write.entry.entry_id, revision_id


def _mentor_with_scopes(
    env: ServiceEnv,
    scopes: list[str],
    *,
    label: str = "mentor",
    ttl: int | None = None,
) -> tuple[SessionInfo, str]:
    registration = env.register(label=label, source="mentor")
    session = env.session(registration)
    request = env.service.request_mentor(session, "shared", scopes)
    env.service.approve(request.request_id, role="mentor", ttl=ttl, namespace="shared")
    return env.service.authenticate(registration.session_token), registration.session_token


def _job_row(env: ServiceEnv, job_id: str) -> Any:
    row = env.db.connect().execute("SELECT * FROM review_jobs WHERE job_id = ?", (job_id,)).fetchone()
    assert row is not None
    return row


def _active_leases(env: ServiceEnv, session_id: str) -> list[Any]:
    return (
        env.db.connect()
        .execute(
            "SELECT job_id, lease_id FROM review_jobs WHERE state = 'leased' AND lease_owner = ?",
            (session_id,),
        )
        .fetchall()
    )


def _submit_supports(env: ServiceEnv, session: SessionInfo, job: ReviewJob) -> Any:
    return env.service.submit_review(
        session,
        SubmitReviewRequest(
            entry_id=job.entry_id,
            revision_id=job.revision_id,
            result=ReviewResult.SUPPORTS,
            method="source inspection",
            evidence="independently inspected the claim",
            job_id=job.job_id,
            lease_id=job.lease_id,
        ),
    )


def test_review_next_same_request_renews_existing_lease(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _entry, revision = _candidate(env, author, "same request renewal claim", tags=("v100",))
        mentor, _ = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == revision
        env.clock.advance(100)
        renewed = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert renewed is not None
        assert renewed.job_id == first.job_id
        assert renewed.lease_id == first.lease_id
        assert renewed.lease_expires_at is not None and first.lease_expires_at is not None
        assert renewed.lease_expires_at > first.lease_expires_at
    finally:
        env.db.close()


def test_review_next_other_tag_selects_matching_job_and_requeues_old_lease(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _v_entry, v100 = _candidate(
            env,
            author,
            "V100 cuda stack claim",
            tags=("v100", "cuda"),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        _d_entry, docs = _candidate(
            env,
            author,
            "docs category claim",
            tags=("docs",),
            kind=Kind.PROCEDURE,
            scope=Scope(host="docs-host"),
            importance=1,
        )
        mentor, _ = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == v100

        second = env.service.review_next(mentor, ReviewFilters(tags=("docs",)))
        assert second is not None
        assert second.revision_id == docs
        assert second.revision_id != first.revision_id
        old_row = _job_row(env, first.job_id)
        assert old_row["state"] == "queued"
        assert old_row["lease_owner"] is None
        assert old_row["lease_id"] is None
        assert old_row["attempts"] == 0
        active = _active_leases(env, mentor.session_id)
        assert [str(row["job_id"]) for row in active] == [second.job_id]

        # A kind filter renews the matching lease idempotently.
        kind_renewal = env.service.review_next(mentor, ReviewFilters(kinds=(Kind.PROCEDURE,)))
        assert kind_renewal is not None
        assert kind_renewal.job_id == second.job_id
        assert kind_renewal.lease_id == second.lease_id

        # A scope change displaces the docs lease and selects the matching V100 job.
        scoped = env.service.review_next(mentor, ReviewFilters(scope=Scope(backend="cuda")))
        assert scoped is not None
        assert scoped.revision_id == v100
        docs_row = _job_row(env, second.job_id)
        assert docs_row["state"] == "queued"
        assert docs_row["lease_owner"] is None

        # A request with no matching job returns empty and releases its lease.
        empty = env.service.review_next(mentor, ReviewFilters(tags=("does-not-exist",)))
        assert empty is None
        v100_row = _job_row(env, scoped.job_id)
        assert v100_row["state"] == "queued"
        assert v100_row["lease_owner"] is None
    finally:
        env.db.close()


def test_review_next_reconnect_uses_same_session_and_honors_filters(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _v_entry, v100 = _candidate(env, author, "V100 cuda stack claim", tags=("v100",), importance=5)
        _d_entry, docs = _candidate(env, author, "docs category claim", tags=("docs",), kind=Kind.PROCEDURE)
        mentor, registration = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == v100
        reconnected = env.service.authenticate(registration.session_token)
        assert reconnected.session_id == mentor.session_id
        second = env.service.review_next(reconnected, ReviewFilters(tags=("docs",)))
        assert second is not None and second.revision_id == docs
        assert second.revision_id != first.revision_id
        assert _job_row(env, first.job_id)["state"] == "queued"
    finally:
        env.db.close()


def test_review_next_capability_mismatch_displaces_lease_and_matches_declared_scope(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "starvation_every": 0, "capability_routing": True},
    )
    try:
        author = env.session(env.register(source="author"))
        _c_entry, cuda_rev = _candidate(
            env,
            author,
            "requires CUDA backend claim",
            tags=("requires:cuda",),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        cpu_mentor, _ = _mentor_with_scopes(env, ["review", "capability:cpu"], label="cpu-mentor")
        # Soft routing: the lone incompatible job is still leased.
        first = env.service.review_next(cpu_mentor)
        assert first is not None and first.revision_id == cuda_rev

        _cpu_entry, cpu_rev = _candidate(
            env, author, "requires CPU claim", tags=("requires:cpu",), importance=1
        )
        second = env.service.review_next(cpu_mentor)
        assert second is not None
        assert second.revision_id == cpu_rev
        assert second.revision_id != first.revision_id
        assert _job_row(env, first.job_id)["state"] == "queued"

        # capability:cuda matches both requires:cuda and backend:cuda requirements.
        cuda_mentor, _ = _mentor_with_scopes(env, ["review", "capability:cuda"], label="cuda-mentor")
        cuda_job = env.service.review_next(cuda_mentor)
        assert cuda_job is not None and cuda_job.revision_id == cuda_rev
        renewed = env.service.review_next(cuda_mentor)
        assert renewed is not None
        assert renewed.job_id == cuda_job.job_id
        assert renewed.lease_id == cuda_job.lease_id
    finally:
        env.db.close()


def test_review_next_expired_or_revoked_capability_grant_is_not_trusted(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "starvation_every": 0, "capability_routing": True},
    )
    try:
        author = env.session(env.register(source="author"))
        _c_entry, cuda_rev = _candidate(
            env,
            author,
            "requires CUDA grant expiry claim",
            tags=("requires:cuda",),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        _n_entry, plain_rev = _candidate(env, author, "plain docs claim", tags=("docs",), importance=1)

        # Grant expires before the lease does.
        mentor, token = _mentor_with_scopes(
            env, ["review", "capability:cuda"], label="expiring-mentor", ttl=60
        )
        first = env.service.review_next(mentor)
        assert first is not None and first.revision_id == cuda_rev
        env.clock.advance(61)
        reconnected = env.service.authenticate(token)
        conn = env.db.connect()
        assert env.service.review._declared_capabilities(conn, mentor.agent_id, "shared") == set()
        second = env.service.review_next(reconnected)
        assert second is not None and second.revision_id == plain_rev
        assert _job_row(env, first.job_id)["state"] == "queued"

        # Revoking the mentor grant similarly removes its declared capabilities.
        revoked_mentor, _ = _mentor_with_scopes(env, ["review", "capability:cuda"], label="revoked-mentor")
        with env.db.transaction() as tx:
            tx.execute(
                "UPDATE grants SET revoked_at = ? WHERE agent_id = ? AND role = 'mentor'",
                (iso(env.service._now()), revoked_mentor.agent_id),
            )
        assert env.service.review._declared_capabilities(conn, revoked_mentor.agent_id, "shared") == set()
        # Expire the remaining lease so both jobs compete. Without a live capability
        # grant the required-CUDA job is incompatible and the plain job wins even
        # though the CUDA job has higher importance.
        env.clock.advance(601)
        remaining = env.service.review_next(revoked_mentor)
        assert remaining is not None and remaining.revision_id == plain_rev
    finally:
        env.db.close()


def test_review_next_capability_aware_starvation_prefers_oldest_compatible(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "starvation_every": 10, "capability_routing": True},
    )
    try:
        author = env.session(env.register(source="author"))
        _c_entry, cuda_rev = _candidate(
            env,
            author,
            "old incompatible CUDA claim",
            tags=("requires:cuda",),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        _p_entry, plain_rev = _candidate(env, author, "newer compatible claim", tags=("docs",), importance=1)
        with env.db.transaction() as conn:
            conn.execute(
                "UPDATE review_jobs SET created_at = ? WHERE revision_id = ?",
                (iso(env.service._now() - timedelta(hours=10)), cuda_rev),
            )
            conn.execute(
                "UPDATE review_jobs SET created_at = ? WHERE revision_id = ?",
                (iso(env.service._now() - timedelta(hours=1)), plain_rev),
            )
            for index in range(9):
                conn.execute(
                    "INSERT INTO audit_events (ts, actor_agent_id, action, object_type, object_id, details) "
                    "VALUES (?, ?, 'review.lease', 'review_job', ?, '{}')",
                    (iso(env.service._now() - timedelta(minutes=index)), author.agent_id, f"seed-{index}"),
                )
        mentor, _ = _mentor_with_scopes(env, ["review", "capability:cpu"], label="cpu-mentor")
        job = env.service.review_next(mentor)
        assert job is not None and job.revision_id == plain_rev
        assert job.revision_id != cuda_rev
        audit = (
            env.db.connect()
            .execute(
                "SELECT details FROM audit_events WHERE action = 'review.lease' AND object_id = ?",
                (job.job_id,),
            )
            .fetchone()
        )
        assert audit is not None and "starvation_reserved" in str(audit["details"])
    finally:
        env.db.close()


def test_review_next_expiry_advances_queue_and_other_reviewer_claims_expired_job(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "max_attempts": 3, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _v_entry, v100 = _candidate(env, author, "V100 cuda stack claim", tags=("v100",), importance=5)
        _d_entry, docs = _candidate(env, author, "docs category claim", tags=("docs",), kind=Kind.PROCEDURE)
        mentor, registration = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == v100
        env.clock.advance(601)

        reconnected = env.service.authenticate(registration.session_token)
        other_category = env.service.review_next(reconnected, ReviewFilters(tags=("docs",)))
        assert other_category is not None and other_category.revision_id == docs
        expired_row = _job_row(env, first.job_id)
        assert expired_row["state"] == "queued"
        assert expired_row["lease_owner"] is None
        assert expired_row["attempts"] == 0

        other_mentor, _ = make_mentor(env)
        reclaimed = env.service.review_next(other_mentor, ReviewFilters(tags=("v100",)))
        assert reclaimed is not None
        assert reclaimed.revision_id == v100
        assert reclaimed.job_id == first.job_id
        assert reclaimed.lease_owner == other_mentor.session_id
        assert reclaimed.lease_id != first.lease_id
        assert _job_row(env, first.job_id)["attempts"] == 0

        # The expired session's stale lease can no longer submit or consume attempts.
        with pytest.raises(ServiceError):
            env.service.submit_review(
                reconnected,
                SubmitReviewRequest(
                    entry_id=first.entry_id,
                    revision_id=first.revision_id,
                    result=ReviewResult.SUPPORTS,
                    method="stale",
                    evidence="stale lease after reclaim",
                    job_id=first.job_id,
                    lease_id=first.lease_id,
                ),
            )
        assert _job_row(env, first.job_id)["attempts"] == 0
    finally:
        env.db.close()


def test_review_next_single_job_expiry_reclaims_and_publishes_without_attempt_penalty(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "max_attempts": 3, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _entry, revision = _candidate(env, author, "single job expiry claim", tags=("v100",))
        mentor, registration = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == revision
        env.clock.advance(601)

        reconnected = env.service.authenticate(registration.session_token)
        reclaimed = env.service.review_next(reconnected, ReviewFilters(tags=("v100",)))
        assert reclaimed is not None
        assert reclaimed.job_id == first.job_id
        assert reclaimed.revision_id == revision
        assert reclaimed.lease_id != first.lease_id
        assert _job_row(env, first.job_id)["attempts"] == 0
        result = _submit_supports(env, reconnected, reclaimed)
        assert result.published is True
        assert result.lifecycle.value == "published"
    finally:
        env.db.close()


def test_review_next_single_job_expiry_other_filter_returns_empty_and_requeues(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "max_attempts": 3, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _entry, revision = _candidate(env, author, "single job other filter claim", tags=("v100",))
        mentor, registration = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == revision
        env.clock.advance(601)
        reconnected = env.service.authenticate(registration.session_token)
        assert env.service.review_next(reconnected, ReviewFilters(tags=("docs",))) is None
        row = _job_row(env, first.job_id)
        assert row["state"] == "queued"
        assert row["lease_owner"] is None
        assert row["attempts"] == 0
        other_mentor, _ = make_mentor(env)
        reclaimed = env.service.review_next(other_mentor)
        assert reclaimed is not None and reclaimed.revision_id == revision
    finally:
        env.db.close()


def test_review_next_releases_extra_legacy_session_leases(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _a_entry, alpha = _candidate(env, author, "alpha lease claim", tags=("alpha",), importance=5)
        _b_entry, beta = _candidate(env, author, "beta lease claim", tags=("beta",), importance=1)
        mentor, _ = make_mentor(env)
        alpha_job = env.service.review_next(mentor, ReviewFilters(tags=("alpha",)))
        assert alpha_job is not None and alpha_job.revision_id == alpha
        beta_row = (
            env.db.connect()
            .execute("SELECT job_id FROM review_jobs WHERE revision_id = ?", (beta,))
            .fetchone()
        )
        assert beta_row is not None
        with env.db.transaction() as conn:
            conn.execute(
                "UPDATE review_jobs SET state = 'leased', lease_owner = ?, lease_id = 'lse_legacy', "
                "lease_expires_at = ? WHERE job_id = ?",
                (mentor.session_id, iso(env.service._now() + timedelta(seconds=300)), beta_row["job_id"]),
            )

        renewed = env.service.review_next(mentor, ReviewFilters(tags=("alpha",)))
        assert renewed is not None and renewed.job_id == alpha_job.job_id
        assert renewed.lease_id == alpha_job.lease_id
        legacy_row = _job_row(env, str(beta_row["job_id"]))
        assert legacy_row["state"] == "queued"
        assert legacy_row["lease_owner"] is None
        assert [str(row["job_id"]) for row in _active_leases(env, mentor.session_id)] == [alpha_job.job_id]
    finally:
        env.db.close()


def test_review_next_filters_none_and_empty_are_unconstrained(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _entry, revision = _candidate(env, author, "unconstrained filter claim", tags=("v100",))
        mentor, _ = make_mentor(env)
        job = env.service.review_next(mentor, None)
        assert job is not None and job.revision_id == revision
        env.clock.advance(100)
        renewed = env.service.review_next(mentor, ReviewFilters())
        assert renewed is not None
        assert renewed.job_id == job.job_id
        assert renewed.lease_id == job.lease_id
    finally:
        env.db.close()


def test_review_next_concurrent_reviewers_claim_distinct_jobs(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _r_entry, rev_a = _candidate(env, author, "concurrent job a claim", tags=("a",))
        _s_entry, rev_b = _candidate(env, author, "concurrent job b claim", tags=("b",))
        mentor_a, _ = make_mentor(env)
        mentor_b, _ = make_mentor(env)
        barrier = threading.Barrier(2)

        def take(session: SessionInfo) -> ReviewJob | None:
            barrier.wait()
            return env.service.review_next(session)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(take, mentor_a), pool.submit(take, mentor_b)]
            jobs = [future.result(timeout=30) for future in futures]
        assert all(job is not None for job in jobs)
        revisions = {job.revision_id for job in jobs if job is not None}
        assert revisions == {rev_a, rev_b}
    finally:
        env.db.close()


def test_review_next_displaced_unclaimed_stale_submit_preserves_attempts(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "max_attempts": 1, "starvation_every": 0},
    )
    try:
        author = env.session(env.register(source="author"))
        _v_entry, v100 = _candidate(env, author, "displaced V100 claim", tags=("v100",), importance=5)
        _d_entry, docs = _candidate(env, author, "docs replacement claim", tags=("docs",))
        mentor, _ = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == v100
        second = env.service.review_next(mentor, ReviewFilters(tags=("docs",)))
        assert second is not None and second.revision_id == docs

        row = _job_row(env, first.job_id)
        assert row["state"] == "queued"
        assert row["lease_owner"] is None
        assert row["lease_id"] is None
        assert row["lease_expires_at"] is None
        assert row["attempts"] == 0
        audit = (
            env.db.connect()
            .execute(
                "SELECT details FROM audit_events WHERE action = 'review.lease_released' AND object_id = ?",
                (first.job_id,),
            )
            .fetchone()
        )
        assert audit is not None
        assert json.loads(str(audit["details"]))["reason"] == "review_next request supersedes lease"

        for _ in range(2):
            with pytest.raises(ServiceError) as excinfo:
                env.service.submit_review(
                    mentor,
                    SubmitReviewRequest(
                        entry_id=first.entry_id,
                        revision_id=first.revision_id,
                        result=ReviewResult.SUPPORTS,
                        method="stale",
                        evidence="stale submit after displacement",
                        job_id=first.job_id,
                        lease_id=first.lease_id,
                    ),
                )
            assert excinfo.value.code is ErrorCode.REVIEW_INELIGIBLE
            row = _job_row(env, first.job_id)
            assert row["state"] == "queued"
            assert row["attempts"] == 0
            assert row["lease_owner"] is None
    finally:
        env.db.close()


def test_review_next_expired_unclaimed_stale_submit_preserves_attempts(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "max_attempts": 1, "starvation_every": 0},
    )
    try:
        author = env.session(env.register(source="author"))
        _entry, revision = _candidate(env, author, "expired unclaimed claim", tags=("v100",))
        mentor, _ = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("v100",)))
        assert first is not None and first.revision_id == revision
        env.clock.advance(601)
        assert env.service.review_next(mentor, ReviewFilters(tags=("docs",))) is None
        row = _job_row(env, first.job_id)
        assert row["state"] == "queued"
        assert row["lease_owner"] is None
        assert row["lease_id"] is None
        assert row["lease_expires_at"] is None
        assert row["attempts"] == 0

        with pytest.raises(ServiceError) as excinfo:
            env.service.submit_review(
                mentor,
                SubmitReviewRequest(
                    entry_id=first.entry_id,
                    revision_id=first.revision_id,
                    result=ReviewResult.SUPPORTS,
                    method="stale",
                    evidence="stale submit after expiry requeue",
                    job_id=first.job_id,
                    lease_id=first.lease_id,
                ),
            )
        assert excinfo.value.code is ErrorCode.REVIEW_INELIGIBLE
        row = _job_row(env, first.job_id)
        assert row["state"] == "queued"
        assert row["attempts"] == 0
    finally:
        env.db.close()


def test_review_next_lone_soft_incompatible_lease_renews_without_churn(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "starvation_every": 0, "capability_routing": True},
    )
    try:
        author = env.session(env.register(source="author"))
        _entry, cuda_rev = _candidate(
            env,
            author,
            "lone incompatible CUDA claim",
            tags=("requires:cuda",),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        cpu_mentor, _ = _mentor_with_scopes(env, ["review", "capability:cpu"], label="cpu-mentor")
        first = env.service.review_next(cpu_mentor)
        assert first is not None and first.revision_id == cuda_rev
        env.clock.advance(100)
        second = env.service.review_next(cpu_mentor)
        assert second is not None
        assert second.job_id == first.job_id
        assert second.lease_id == first.lease_id
        assert second.lease_expires_at is not None and first.lease_expires_at is not None
        assert second.lease_expires_at > first.lease_expires_at
        env.clock.advance(100)
        third = env.service.review_next(cpu_mentor)
        assert third is not None
        assert third.job_id == first.job_id
        assert third.lease_id == first.lease_id
        released = (
            env.db.connect()
            .execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'review.lease_released' AND object_id = ?",
                (first.job_id,),
            )
            .fetchone()[0]
        )
        assert released == 0
        assert [str(row["job_id"]) for row in _active_leases(env, cpu_mentor.session_id)] == [first.job_id]
    finally:
        env.db.close()


def test_review_next_narrowed_reapproval_drops_old_capability(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "starvation_every": 0, "capability_routing": True},
    )
    try:
        author = env.session(env.register(source="author"))
        _c_entry, cuda_rev = _candidate(
            env,
            author,
            "narrowed reapproval CUDA claim",
            tags=("requires:cuda",),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        _p_entry, plain_rev = _candidate(env, author, "narrowed reapproval plain claim", tags=("docs",))
        registration = env.register(label="narrowed-mentor", source="mentor")
        session = env.session(registration)
        first_request = env.service.request_mentor(session, "shared", ["review", "capability:cuda"])
        env.service.approve(first_request.request_id, role="mentor", ttl=60, namespace="shared")
        active = env.service.authenticate(registration.session_token)
        conn = env.db.connect()
        assert "cuda" in env.service.review._declared_capabilities(conn, active.agent_id, "shared")

        env.clock.advance(61)
        reconnected = env.service.authenticate(registration.session_token)
        second_request = env.service.request_mentor(reconnected, "shared", ["review"])
        env.service.approve(second_request.request_id, role="mentor", ttl=7200, namespace="shared")
        refreshed = env.service.authenticate(registration.session_token)
        assert env.service.review._declared_capabilities(conn, refreshed.agent_id, "shared") == set()
        job = env.service.review_next(refreshed)
        assert job is not None and job.revision_id == plain_rev
        assert job.revision_id != cuda_rev
    finally:
        env.db.close()


def test_review_next_capability_routing_default_prefers_compatible(tmp_path: Any) -> None:
    env = build_env(tmp_path)
    try:
        assert env.config.review.capability_routing is True
        author = env.session(env.register(source="author"))
        _c_entry, cuda_rev = _candidate(
            env,
            author,
            "default routing CUDA claim",
            tags=("requires:cuda",),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        _d_entry, plain_rev = _candidate(
            env, author, "default routing plain claim", tags=("docs",), importance=1
        )
        cpu_mentor, _ = _mentor_with_scopes(env, ["review", "capability:cpu"], label="cpu-mentor")
        job = env.service.review_next(cpu_mentor)
        assert job is not None
        assert job.revision_id == plain_rev
        assert job.revision_id != cuda_rev
    finally:
        env.db.close()


def test_review_next_mentor_items_per_session_budget(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "starvation_every": 0, "mentor_items_per_session": 2},
    )
    try:
        author = env.session(env.register(source="author"))
        revisions = [
            _candidate(env, author, f"session budget claim {index}", tags=(f"budget-{index}",))[1]
            for index in range(3)
        ]
        mentor, _ = make_mentor(env)
        first = env.service.review_next(mentor)
        assert first is not None and first.revision_id in revisions
        env.clock.advance(100)
        renewed = env.service.review_next(mentor)
        assert renewed is not None
        assert renewed.job_id == first.job_id
        assert renewed.lease_id == first.lease_id
        assert _submit_supports(env, mentor, first).published is True

        second = env.service.review_next(mentor)
        assert second is not None and second.job_id != first.job_id
        assert _submit_supports(env, mentor, second).published is True
        assert env.service.review_next(mentor) is None

        # The cap is per session: another session gets its own budget.
        other_mentor, _ = make_mentor(env)
        remaining = env.service.review_next(other_mentor)
        assert remaining is not None
        assert remaining.revision_id not in {first.revision_id, second.revision_id}
    finally:
        env.db.close()


def test_review_next_soft_incompatible_renews_at_session_budget_cap(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={
            "lease_seconds": 600,
            "starvation_every": 0,
            "capability_routing": True,
            "mentor_items_per_session": 1,
        },
    )
    try:
        author = env.session(env.register(source="author"))
        _entry, cuda_rev = _candidate(
            env,
            author,
            "budget cap soft-incompatible CUDA claim",
            tags=("requires:cuda",),
            scope=Scope(backend="cuda"),
            importance=5,
        )
        _plain_entry, plain_rev = _candidate(env, author, "budget cap compatible plain claim", tags=("docs",))
        cpu_mentor, _ = _mentor_with_scopes(env, ["review", "capability:cpu"], label="budget-cpu")
        first = env.service.review_next(cpu_mentor, ReviewFilters(tags=("requires:cuda",)))
        assert first is not None and first.revision_id == cuda_rev
        assert first.revision_id != plain_rev
        assert _job_row(env, first.job_id)["state"] == "leased"
        env.clock.advance(100)

        # The session is at its distinct-item cap. Renewing the held
        # soft-incompatible lease is free and must not churn or return empty.
        second = env.service.review_next(cpu_mentor, ReviewFilters(tags=("requires:cuda",)))
        assert second is not None
        assert second.job_id == first.job_id
        assert second.lease_id == first.lease_id
        assert second.lease_expires_at is not None and first.lease_expires_at is not None
        assert second.lease_expires_at > first.lease_expires_at
        released = (
            env.db.connect()
            .execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'review.lease_released' AND object_id = ?",
                (first.job_id,),
            )
            .fetchone()[0]
        )
        assert released == 0
        lease_audits = (
            env.db.connect()
            .execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'review.lease' "
                "AND json_extract(details, '$.session_id') = ?",
                (cpu_mentor.session_id,),
            )
            .fetchone()[0]
        )
        assert lease_audits == 1
        assert [str(row["job_id"]) for row in _active_leases(env, cpu_mentor.session_id)] == [first.job_id]
    finally:
        env.db.close()


def test_review_next_nonmatching_request_at_session_budget_cap_releases_lease(tmp_path: Any) -> None:
    env = build_env(
        tmp_path,
        review={"lease_seconds": 600, "starvation_every": 0, "mentor_items_per_session": 1},
    )
    try:
        author = env.session(env.register(source="author"))
        _a_entry, alpha = _candidate(env, author, "budget cap alpha claim", tags=("alpha",))
        _b_entry, beta = _candidate(env, author, "budget cap beta claim", tags=("beta",))
        mentor, _ = make_mentor(env)
        first = env.service.review_next(mentor, ReviewFilters(tags=("alpha",)))
        assert first is not None and first.revision_id == alpha

        # A non-matching request at the cap releases the old lease before the
        # budget check, then returns empty because no new item is affordable.
        assert env.service.review_next(mentor, ReviewFilters(tags=("beta",))) is None
        row = _job_row(env, first.job_id)
        assert row["state"] == "queued"
        assert row["lease_owner"] is None
        assert row["lease_id"] is None
        assert row["lease_expires_at"] is None
        assert row["attempts"] == 0
        assert _active_leases(env, mentor.session_id) == []
        audit = (
            env.db.connect()
            .execute(
                "SELECT details FROM audit_events WHERE action = 'review.lease_released' AND object_id = ?",
                (first.job_id,),
            )
            .fetchone()
        )
        assert audit is not None
        assert json.loads(str(audit["details"]))["reason"] == "review_next request supersedes lease"
        other_mentor, _ = make_mentor(env)
        taken = env.service.review_next(other_mentor, ReviewFilters(tags=("beta",)))
        assert taken is not None and taken.revision_id == beta
    finally:
        env.db.close()


def test_review_next_single_job_concurrent_claim_leases_once(tmp_path: Any) -> None:
    env = build_env(tmp_path, review={"lease_seconds": 600, "starvation_every": 0})
    try:
        author = env.session(env.register(source="author"))
        _entry, revision = _candidate(env, author, "single concurrent claim", tags=("single",))
        mentor_a, _ = make_mentor(env)
        mentor_b, _ = make_mentor(env)
        barrier = threading.Barrier(2)

        def take(session: SessionInfo) -> ReviewJob | None:
            barrier.wait()
            return env.service.review_next(session)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(take, mentor_a), pool.submit(take, mentor_b)]
            jobs = [future.result(timeout=30) for future in futures]
        claimed = [job for job in jobs if job is not None]
        assert len(claimed) == 1
        assert claimed[0].revision_id == revision
    finally:
        env.db.close()
