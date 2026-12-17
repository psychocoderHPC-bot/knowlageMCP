# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Acceptance M01-M06: review eligibility, trust, exhaustion, labels, topics."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from acceptance_support import (
    AcceptanceEnv,
    assert_error,
    build_acceptance_env,
    checkpoint_item,
    entry_payload,
)

from knowlage_mcp.models import ServiceError


def _candidate(
    env: AcceptanceEnv,
    author: Any,
    claim: str,
    title: str,
    *,
    tags: list[str],
    **entry_kwargs: Any,
) -> dict[str, Any]:
    return env.capture(
        author,
        event="checkpoint",
        items=[checkpoint_item(entry_payload(claim, title=title, tags=tags, **entry_kwargs))],
    )["items"][0]


def _job_row(env: AcceptanceEnv, revision_id: str) -> Any:
    rows = env.rows("SELECT * FROM review_jobs WHERE revision_id = ?", (revision_id,))
    assert rows, f"no review job for {revision_id}"
    return rows[0]


def test_M01_only_eligible_reviewer_with_current_lease_publishes(tmp_path: Path) -> None:
    env = build_acceptance_env(tmp_path, lane="lexical", review={"max_attempts": 20, "lease_seconds": 600})
    try:
        author = env.client(label="author")
        candidate = _candidate(
            env,
            author,
            "M01 eligibility probe claim",
            "M01 eligibility probe",
            tags=["m01-target"],
        )
        entry_id = candidate["entry_id"]
        revision_id = candidate["revision_id"]

        # Author gets a mentor grant, but self and own-family reviews stay ineligible.
        self_request = env.service.request_mentor(env.session(author), "shared", ["review"])
        env.service.approve(self_request.request_id, role="mentor", namespace="shared")
        self_lease = env.ok(author, "review_next", filters={"tags": ["m01-target"]})
        assert self_lease.get("available") is False
        job = _job_row(env, revision_id)
        self_submit = env.call(
            author,
            "submit_review",
            entry_id=entry_id,
            revision_id=revision_id,
            result="supports",
            method="self check",
            evidence="self report",
            job_id=job["job_id"],
            lease_id="lse_forged_self",
        )
        assert_error(self_submit, "REVIEW_INELIGIBLE")
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "candidate"
        )

        child = env.child(author, label="child")
        assert env.ok(child, "review_next", filters={"tags": ["m01-target"]}).get("available") is False

        # A non-mentor contributor/peer can lease and advise, but cannot publish.
        contributor = env.client(label="contributor")
        peer_lease = env.ok(
            contributor,
            "review_next",
            filters={"tags": ["m01-target"]},
        )
        assert peer_lease.get("available") is True
        peer_job = peer_lease["job"]
        peer_result = env.ok(
            contributor,
            "submit_review",
            entry_id=entry_id,
            revision_id=revision_id,
            result="supports",
            method="peer inspection",
            evidence="peer read the claim",
            job_id=peer_job["job_id"],
            lease_id=peer_job["lease_id"],
        )
        assert peer_result["published"] is False
        assert peer_result["lifecycle"] == "candidate"
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "candidate"
        )

        # Expired mentor grant cannot publish.
        expired = env.make_mentor(label="expired-mentor", ttl=60)
        env.clock.advance(61)
        expired_lease = env.ok(
            expired,
            "review_next",
            filters={"tags": ["m01-target"]},
        )
        if expired_lease.get("available") is True:
            expired_job = expired_lease["job"]
            expired_result = env.call(
                expired,
                "submit_review",
                entry_id=entry_id,
                revision_id=revision_id,
                result="supports",
                method="expired check",
                evidence="expired credential",
                job_id=expired_job["job_id"],
                lease_id=expired_job["lease_id"],
            )
            if expired_result.get("ok") is True:
                assert expired_result["data"]["published"] is False
            else:
                assert_error(expired_result, "REVIEW_INELIGIBLE", "FORBIDDEN")
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "candidate"
        )

        # Current lease: an expired lease is rejected.
        lease_holder = env.make_mentor(label="lease-holder")
        held = env.ok(lease_holder, "review_next", filters={"tags": ["m01-target"]})
        assert held.get("available") is True
        held_job = held["job"]
        env.clock.advance(601)
        expired_lease_submit = env.call(
            lease_holder,
            "submit_review",
            entry_id=entry_id,
            revision_id=revision_id,
            result="supports",
            method="late check",
            evidence="expired lease",
            job_id=held_job["job_id"],
            lease_id=held_job["lease_id"],
        )
        assert_error(expired_lease_submit, "REVIEW_INELIGIBLE")
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "candidate"
        )

        # Wrong lease id is rejected.
        wrong_mentor = env.make_mentor(label="wrong-lease")
        current_job = _job_row(env, revision_id)
        wrong = env.call(
            wrong_mentor,
            "submit_review",
            entry_id=entry_id,
            revision_id=revision_id,
            result="supports",
            method="wrong lease",
            evidence="not the current lease",
            job_id=current_job["job_id"],
            lease_id="lse_wrong_lease_id",
        )
        assert_error(wrong, "REVIEW_INELIGIBLE")
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "candidate"
        )

        # The unrelated eligible mentor with the current lease publishes exactly once.
        eligible = env.make_mentor(label="eligible")
        final_lease = env.ok(eligible, "review_next", filters={"tags": ["m01-target"]})
        assert final_lease.get("available") is True
        final_job = final_lease["job"]
        published = env.ok(
            eligible,
            "submit_review",
            entry_id=entry_id,
            revision_id=revision_id,
            result="supports",
            method="independent source check",
            evidence="checked authoritative source tree",
            job_id=final_job["job_id"],
            lease_id=final_job["lease_id"],
            evidence_class="source_checked",
        )
        assert published["published"] is True
        assert published["lifecycle"] == "published"
        assert published["evidence_class"] == "source_checked"
        assert (
            env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,))
            == revision_id
        )
        assert (
            env.count(
                "entry_revisions",
                "entry_id = ? AND lifecycle = 'published'",
                (entry_id,),
            )
            == 1
        )
    finally:
        env.close()


def test_M02_copied_reports_and_repeated_votes_do_not_raise_trust(tmp_path: Path) -> None:
    env = build_acceptance_env(tmp_path, lane="lexical", review={"max_attempts": 20})
    try:
        author = env.client(label="author")
        evidence = env.ok(author, "upload_evidence", text="copied report output: build ok")
        candidate = _candidate(
            env,
            author,
            "M02 copied report source claim",
            "M02 copied report",
            tags=["m02"],
            evidence=[{"evidence_id": evidence["evidence_id"]}],
        )
        entry_id = candidate["entry_id"]
        revision_id = candidate["revision_id"]

        peer_family = env.client(label="peer-family")
        copied_text = "copied report output: build ok"
        submitted_reports = 0
        for index in range(10):
            reporter = env.child(peer_family, label=f"copied-{index}")
            lease = env.ok(reporter, "review_next", filters={"tags": ["m02"]})
            assert lease.get("available") is True, lease
            job = lease["job"]
            envelope = env.call(
                reporter,
                "submit_review",
                entry_id=entry_id,
                revision_id=revision_id,
                result="supports",
                method="copied report",
                evidence=copied_text,
                conditions="same reported environment",
                limitations="copied, not independently reproduced",
                job_id=job["job_id"],
                lease_id=job["lease_id"],
                evidence_class="reproduced",
            )
            if envelope.get("ok") is True:
                assert envelope["data"]["published"] is False
                submitted_reports += 1
            else:
                assert_error(envelope, "INVALID_ARGUMENT", "REVIEW_INELIGIBLE", "FORBIDDEN")
            assert (
                env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
                == "candidate"
            )
            assert (
                env.scalar("SELECT evidence_class FROM entry_revisions WHERE revision_id = ?", (revision_id,))
                == "unverified"
            )
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "candidate"
        )
        assert (
            env.scalar("SELECT evidence_class FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "unverified"
        )

        mentor = env.make_mentor(label="publishing-mentor")
        published = env.publish(
            entry_id,
            revision_id,
            mentor=mentor,
            evidence="independently inspected source",
            evidence_class="source_checked",
            tags=["m02"],
        )
        assert published["published"] is True
        assert published["evidence_class"] == "source_checked"
        assert submitted_reports <= 10

        voter = env.client(label="voter", task="m02-vote-task")
        votes: list[dict[str, Any]] = []
        for index in range(100):
            votes.append(
                env.ok(
                    voter,
                    "record_feedback",
                    revision_id=revision_id,
                    feedback="helpful",
                    reason="avoided_reinvestigation",
                    estimated_time_saved_minutes=5,
                    idempotency_key=f"m02-vote-{index}",
                )
            )
        feedback_id = votes[0]["feedback_id"]
        assert votes[0]["effective"] is True
        assert all(vote["feedback_id"] == feedback_id for vote in votes)
        assert all(vote["effective"] is False for vote in votes[1:])
        assert env.scalar("SELECT COUNT(*) FROM feedback WHERE revision_id = ?", (revision_id,)) == 1
        effective_votes = env.scalar(
            "SELECT COUNT(*) FROM feedback WHERE revision_id = ? AND category = 'helpful'",
            (revision_id,),
        )
        assert effective_votes == 1
        replay = env.ok(
            voter,
            "record_feedback",
            revision_id=revision_id,
            feedback="helpful",
            reason="avoided_reinvestigation",
            estimated_time_saved_minutes=5,
            idempotency_key="m02-vote-0",
        )
        assert replay["feedback_id"] == feedback_id
        assert env.scalar("SELECT COUNT(*) FROM feedback WHERE revision_id = ?", (revision_id,)) == 1
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "published"
        )
        assert (
            env.scalar("SELECT evidence_class FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "source_checked"
        )
    finally:
        env.close()


def test_M03_inconclusive_exhaustion_and_audited_requeue(tmp_path: Path) -> None:
    env = build_acceptance_env(tmp_path, lane="lexical", review={"max_attempts": 2, "lease_seconds": 600})
    try:
        author = env.client(label="author")
        candidate = _candidate(
            env,
            author,
            "M03 inconclusive probe claim",
            "M03 inconclusive probe",
            tags=["m03"],
        )
        entry_id = candidate["entry_id"]
        revision_id = candidate["revision_id"]
        mentor = env.make_mentor(label="mentor")

        job_id = ""
        for attempt in range(2):
            lease = env.ok(mentor, "review_next", filters={"tags": ["m03"]})
            assert lease.get("available") is True, (attempt, lease)
            job = lease["job"]
            job_id = job["job_id"]
            result = env.ok(
                mentor,
                "submit_review",
                entry_id=entry_id,
                revision_id=revision_id,
                result="inconclusive",
                method="needs matching GPU",
                evidence=f"attempt {attempt} could not run reproduction",
                limitations="no matching GPU available",
                job_id=job_id,
                lease_id=job["lease_id"],
            )
            assert result["published"] is False
            assert result["lifecycle"] == "candidate"
        row = _job_row(env, revision_id)
        assert row["state"] == "exhausted"
        assert row["attempts"] == 2
        assert env.ok(mentor, "review_next", filters={"tags": ["m03"]}).get("available") is False
        jobs = env.service.list_review_jobs()
        assert any(item["job_id"] == job_id and item["state"] == "exhausted" for item in jobs)
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "candidate"
        )
        assert (
            env.scalar("SELECT evidence_class FROM entry_revisions WHERE revision_id = ?", (revision_id,))
            == "unverified"
        )

        new_evidence = env.ok(author, "upload_evidence", text="M03 new GPU reproduction output")
        reason = f"new evidence uploaded {new_evidence['evidence_id']}"
        requeued = env.service.admin_dispatch("review.requeue", {"job_id": job_id, "reason": reason})
        assert requeued is not None
        requeued_row = _job_row(env, revision_id)
        assert requeued_row["state"] == "queued"
        assert requeued_row["lease_owner"] is None
        audits = env.rows("SELECT action, object_id, details FROM audit_events WHERE action LIKE '%requeue%'")
        assert audits, "operator requeue was not audited"
        audit_blob = json.dumps([dict(row) for row in audits], default=str)
        assert job_id in audit_blob and reason in audit_blob
        assert "M03 inconclusive probe claim" not in audit_blob

        after = env.ok(mentor, "review_next", filters={"tags": ["m03"]})
        assert after.get("available") is True, after
        final_job = after["job"]
        published = env.ok(
            mentor,
            "submit_review",
            entry_id=entry_id,
            revision_id=revision_id,
            result="supports",
            method="independent rerun with new GPU evidence",
            evidence="reran reproduction under matching conditions",
            evidence_class="reproduced",
            job_id=final_job["job_id"],
            lease_id=final_job["lease_id"],
        )
        assert published["published"] is True
        assert published["lifecycle"] == "published"
        assert published["evidence_class"] == "reproduced"
    finally:
        env.close()


def test_M04_separate_evidence_labels_and_version_mismatch(tmp_path: Path) -> None:
    env = build_acceptance_env(tmp_path, lane="lexical", review={"max_attempts": 20})
    try:
        author = env.client(label="author")

        source_candidate = _candidate(
            env,
            author,
            "M04 source-checked build succeeds on gcc-15 cuda",
            "M04 source build",
            tags=["m04-source"],
            conditions="compiler gcc-15; backend cuda; host hal",
            scope={"compiler": "gcc-15", "backend": "cuda", "host": "hal"},
        )
        source_mentor = env.make_mentor(label="source-mentor")
        source_lease = env.ok(source_mentor, "review_next", filters={"tags": ["m04-source"]})
        assert source_lease.get("available") is True
        source_job = source_lease["job"]
        source_result = env.ok(
            source_mentor,
            "submit_review",
            entry_id=source_candidate["entry_id"],
            revision_id=source_candidate["revision_id"],
            result="supports",
            method="source inspection",
            evidence="read the authoritative source path",
            conditions="compiler gcc-15; backend cuda; host hal",
            limitations="source only",
            evidence_class="source_checked",
            job_id=source_job["job_id"],
            lease_id=source_job["lease_id"],
        )
        assert source_result["published"] is True
        assert source_result["lifecycle"] == "published"
        assert source_result["evidence_class"] == "source_checked"
        assert (
            env.scalar(
                "SELECT evidence_class FROM entry_revisions WHERE revision_id = ?",
                (source_candidate["revision_id"],),
            )
            == "source_checked"
        )

        operator_attempt_candidate = _candidate(
            env,
            author,
            "M04 mentor cannot assign operator confirmation",
            "M04 operator label probe",
            tags=["m04-op"],
            conditions="compiler gcc-15; backend cuda; host hal",
        )
        op_mentor = env.make_mentor(label="op-mentor")
        op_lease = env.ok(op_mentor, "review_next", filters={"tags": ["m04-op"]})
        assert op_lease.get("available") is True
        op_job = op_lease["job"]
        op_envelope = env.call(
            op_mentor,
            "submit_review",
            entry_id=operator_attempt_candidate["entry_id"],
            revision_id=operator_attempt_candidate["revision_id"],
            result="supports",
            method="source inspection",
            evidence="source check",
            evidence_class="operator_confirmed",
            job_id=op_job["job_id"],
            lease_id=op_job["lease_id"],
        )
        if op_envelope.get("ok") is True:
            assert op_envelope["data"]["evidence_class"] != "operator_confirmed"
            assert op_envelope["data"]["published"] is False or (
                op_envelope["data"]["evidence_class"] == "source_checked"
            )
        else:
            assert_error(op_envelope, "INVALID_ARGUMENT", "REVIEW_INELIGIBLE")
        assert (
            env.scalar(
                "SELECT evidence_class FROM entry_revisions WHERE revision_id = ?",
                (operator_attempt_candidate["revision_id"],),
            )
            != "operator_confirmed"
        )

        repro_candidate = _candidate(
            env,
            author,
            "M04 independent matching build succeeds on gcc-15 cuda",
            "M04 independent build",
            tags=["m04-repro"],
            conditions="compiler gcc-15; backend cuda; host hal",
            scope={"compiler": "gcc-15", "backend": "cuda", "host": "hal"},
        )
        repro_mentor = env.make_mentor(label="repro-mentor")
        repro_lease = env.ok(repro_mentor, "review_next", filters={"tags": ["m04-repro"]})
        assert repro_lease.get("available") is True
        repro_job = repro_lease["job"]
        repro_result = env.ok(
            repro_mentor,
            "submit_review",
            entry_id=repro_candidate["entry_id"],
            revision_id=repro_candidate["revision_id"],
            result="supports",
            method="independent rerun",
            evidence="compiled and ran the build in the matching environment",
            conditions="compiler gcc-15; backend cuda; host hal",
            limitations="single independent run",
            evidence_class="reproduced",
            job_id=repro_job["job_id"],
            lease_id=repro_job["lease_id"],
        )
        assert repro_result["published"] is True
        assert repro_result["evidence_class"] == "reproduced"
        assert (
            env.scalar(
                "SELECT evidence_class FROM entry_revisions WHERE revision_id = ?",
                (repro_candidate["revision_id"],),
            )
            == "reproduced"
        )
        assert source_result["evidence_class"] != repro_result["evidence_class"]

        original_entry = source_candidate["entry_id"]
        original_revision = source_candidate["revision_id"]
        conflicting_proposal = env.capture(
            author,
            event="checkpoint",
            items=[
                checkpoint_item(
                    entry_payload(
                        "M04 source-checked build fails on gcc-15 cuda",
                        title="M04 source build",
                        tags=["m04-mismatch"],
                        conditions="compiler gcc-15; backend cuda; host hal",
                        provenance=[{"to_revision_id": original_revision, "relation": "contradicts"}],
                    ),
                    entry_id=original_entry,
                    expected_revision=original_revision,
                )
            ],
        )["items"][0]
        conflict_revision = conflicting_proposal.get("revision_id") or conflicting_proposal.get(
            "pending_revision_id"
        )
        assert conflict_revision
        conflict_mentor = env.make_mentor(label="conflict-mentor")
        conflict_lease = env.ok(conflict_mentor, "review_next", filters={"tags": ["m04-mismatch"]})
        assert conflict_lease.get("available") is True
        conflict_job = conflict_lease["job"]
        mismatch_envelope = env.call(
            conflict_mentor,
            "submit_review",
            entry_id=original_entry,
            revision_id=conflict_revision,
            result="contradicts",
            method="independent rerun",
            evidence="build fails under a different compiler version",
            conditions="compiler gcc-13",
            limitations="conflicting compiler version gcc-13",
            job_id=conflict_job["job_id"],
            lease_id=conflict_job["lease_id"],
        )
        if mismatch_envelope.get("ok") is True:
            assert mismatch_envelope["data"]["published"] is False
        else:
            assert_error(mismatch_envelope, "INVALID_ARGUMENT", "REVIEW_INELIGIBLE", "CONFLICT")
        assert (
            env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (original_entry,))
            == original_revision
        )
        assert (
            env.scalar(
                "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?",
                (original_revision,),
            )
            == "published"
        )
        assert env.scalar(
            "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?",
            (conflict_revision,),
        ) in {"candidate", "disputed"}
        assert (
            env.scalar(
                "SELECT conditions FROM entry_revisions WHERE revision_id = ?",
                (original_revision,),
            )
            == "compiler gcc-15; backend cuda; host hal"
        )
        reviews = env.rows(
            "SELECT conditions, limitations FROM reviews WHERE revision_id = ?",
            (conflict_revision,),
        )
        if reviews:
            assert "gcc-13" in json.dumps([dict(row) for row in reviews])
    finally:
        env.close()


def test_M05_topic_summary_invalidation_and_delayed_worker_ignored(
    lexical_env: AcceptanceEnv,
) -> None:
    env = lexical_env
    author = env.client(label="author")
    entries: list[dict[str, Any]] = []
    for index in (1, 2):
        item = env.capture(
            author,
            event="checkpoint",
            items=[
                checkpoint_item(
                    entry_payload(
                        f"M05SOURCE{index} published topic source statement",
                        title=f"M05SOURCE{index} topic source",
                        tags=[f"m05-{index}"],
                        conditions=f"topic condition {index}",
                    ),
                    topics=["project/m05", "technology/cuda"],
                )
            ],
        )["items"][0]
        env.publish(
            item["entry_id"],
            item["revision_id"],
            evidence_class="source_checked",
            tags=[f"m05-{index}"],
        )
        entries.append(item)
    rev1, rev2 = entries[0]["revision_id"], entries[1]["revision_id"]
    topic_rows = env.rows(
        "SELECT t.topic_id, t.slug FROM topics t JOIN revision_topics rt ON rt.topic_id = t.topic_id "
        "WHERE t.namespace = 'shared' AND rt.revision_id IN (?, ?) "
        "GROUP BY t.topic_id HAVING COUNT(DISTINCT rt.revision_id) = 2",
        (rev1, rev2),
    )
    assert topic_rows, "checkpoint topics were not linked to a shared topic"
    topic_id = str(topic_rows[0]["topic_id"])
    slug = str(topic_rows[0]["slug"])
    topics = env.service.topics
    rebuilt = topics.rebuild_topic(topic_id, "shared", worker_owner="acceptance-worker")
    assert rebuilt is not None
    ready = env.rows(
        "SELECT l.line_id, l.statement, l.status FROM summary_lines l WHERE l.topic_id = ? "
        "AND l.status IN ('ready', 'current')",
        (topic_id,),
    )
    assert ready, "rebuild_topic produced no ready summary line"
    sources = env.rows(
        "SELECT ss.revision_id FROM summary_sources ss JOIN summary_lines l "
        "ON l.line_id = ss.line_id WHERE l.topic_id = ? AND l.status IN ('ready', 'current')",
        (topic_id,),
    )
    source_ids = {str(row["revision_id"]) for row in sources}
    assert {rev1, rev2} <= source_ids

    reader = env.client(label="reader")
    topic_view = env.ok(reader, "get_topic", namespace="shared", slug=slug, max_bytes=2400)
    assert topic_view["statements"]
    statement_revisions = {
        revision_id for line in topic_view["statements"] for revision_id in line["revision_ids"]
    }
    assert {rev1, rev2} <= statement_revisions
    for line in topic_view["statements"]:
        assert "last_verified_at" in line and "evidence_class" in line

    old_generation = int(env.scalar("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,)) or 0)
    env.service.memory_forget(entries[0]["entry_id"])
    new_generation = int(env.scalar("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,)) or 0)
    assert new_generation > old_generation
    assert env.scalar("SELECT COUNT(*) FROM summary_sources WHERE revision_id = ?", (rev1,)) == 0

    # A delayed worker writes a line against the old generation after invalidation.
    with env.db.transaction() as conn:
        now = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO summary_lines (line_id, topic_id, generation, ordinal, statement, scope, "
            "status, created_at, updated_at) VALUES (?, ?, ?, 99, ?, '{}', 'ready', ?, ?)",
            (
                "line_m05_stale",
                topic_id,
                old_generation,
                "M05STALE delayed worker line M05STALETOKEN",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO summary_sources (line_id, revision_id) VALUES (?, ?)",
            ("line_m05_stale", rev2),
        )

    after_forget = env.ok(reader, "get_topic", namespace="shared", slug=slug, max_bytes=2400)
    blob = json.dumps(after_forget, ensure_ascii=False)
    assert "M05STALE" not in blob
    assert "M05SOURCE1" not in blob
    assert rev1 not in blob
    assert env.scalar("SELECT COUNT(*) FROM entry_revisions WHERE revision_id = ?", (rev1,)) == 0

    env.service.memory_retract(entries[1]["entry_id"], "M05 dispute/retract source")
    after_retract = env.ok(reader, "get_topic", namespace="shared", slug=slug, max_bytes=2400)
    retract_blob = json.dumps(after_retract, ensure_ascii=False)
    assert "M05SOURCE2" not in retract_blob
    assert "M05STALE" not in retract_blob
    assert rev2 not in retract_blob


def test_M06_cycle_cross_namespace_and_self_consolidation(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    author = env.client(label="author")
    env.service.namespace_create("m06other", kind="shared")
    source_shared = env.published_entry(
        "M06SHARED published source one",
        title="M06 shared source",
        tags=["m06-shared"],
    )
    source_other_write = env.service.memory_add(
        kind="observation",
        namespace="m06other",
        text="M06OTHER published source from another namespace",
        title="M06 other source",
    )
    source_other_rev = source_other_write.entry.revision_id
    mentor = env.make_mentor(label="mentor")
    env.service.grants_add(mentor.agent_id, "m06other", "mentor")

    cross = env.call(
        mentor,
        "review_consolidate",
        operation="summarize",
        namespace="shared",
        source_revision_ids=[source_shared["revision_id"], source_other_rev],
        scope={},
        proposed_summary_lines=["M06CROSS mixed namespace summary CROSSTOKEN"],
        rationale="mixed namespace access must be rejected",
    )
    assert_error(cross, "INVALID_ARGUMENT", "FORBIDDEN", "CONFLICT")
    assert "CROSSTOKEN" not in env.all_db_text()

    self_candidate = _candidate(
        env,
        author,
        "M06SELF author owned source claim",
        "M06 self source",
        tags=["m06-self"],
    )
    env.publish(
        self_candidate["entry_id"],
        self_candidate["revision_id"],
        tags=["m06-self"],
        evidence_class="source_checked",
    )
    self_request = env.service.request_mentor(env.session(author), "shared", ["review"])
    env.service.approve(self_request.request_id, role="mentor", namespace="shared")
    self_consolidation = env.call(
        author,
        "review_consolidate",
        operation="summarize",
        namespace="shared",
        source_revision_ids=[self_candidate["revision_id"]],
        scope={},
        proposed_summary_lines=["M06SELF self-authored summary SELFCONSOLIDATE"],
        rationale="must not self-publish",
    )
    if self_consolidation.get("ok") is True:
        data = self_consolidation["data"]
        assert data.get("state") not in {"published", "approved"}
        assert (
            env.scalar(
                "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?",
                (self_candidate["revision_id"],),
            )
            == "published"
        )
    else:
        assert_error(
            self_consolidation,
            "FORBIDDEN",
            "REVIEW_INELIGIBLE",
            "INVALID_ARGUMENT",
        )
    ready_self_lines = env.rows(
        "SELECT l.line_id FROM summary_lines l JOIN topics t ON t.topic_id = l.topic_id "
        "WHERE l.status IN ('ready', 'current') AND l.generation = t.generation "
        "AND l.statement LIKE '%SELFCONSOLIDATE%'"
    )
    assert ready_self_lines == []

    independent = env.make_mentor(label="independent-consolidator")
    proposal = env.ok(
        independent,
        "review_consolidate",
        operation="correction",
        namespace="shared",
        source_revision_ids=[source_shared["revision_id"]],
        scope={"repository": "alpaka"},
        proposed_claim="M06PROPOSAL independent consolidation correction PROPOSALTOKEN",
        rationale="requires independent review before publication",
        idempotency_key="m06-consolidate-1",
    )
    proposal_revision = proposal.get("revision_id")
    proposal_entry = proposal.get("entry_id")
    assert proposal.get("proposal_id")
    assert proposal.get("state") not in {"published", "approved"}
    if proposal_revision:
        assert env.scalar(
            "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (proposal_revision,)
        ) in {"candidate", "disputed"}
    if proposal_entry:
        entry_row = env.rows("SELECT current_revision_id FROM entries WHERE entry_id = ?", (proposal_entry,))
        if entry_row:
            current = entry_row[0]["current_revision_id"]
            if current:
                assert (
                    env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (current,))
                    != "published"
                    or current == source_shared["revision_id"]
                )
    verified = env.ok(
        env.client(label="reader"),
        "get_context",
        task="M06PROPOSAL PROPOSALTOKEN",
        mode="verified",
        format="compact",
        max_bytes=2000,
    )
    assert "PROPOSALTOKEN" not in json.dumps(verified, ensure_ascii=False)

    # The creator cannot self-review the proposal; an independent mentor can.
    creator_lease = env.call(
        independent,
        "review_next",
        filters={"namespace": "shared"},
    )
    if creator_lease.get("ok") is True and creator_lease["data"].get("available"):
        job = creator_lease["data"]["job"]
        assert job.get("entry_id") != proposal_entry
    reviewer = env.make_mentor(label="independent-reviewer")
    if proposal_entry and proposal_revision:
        lease = env.ok(reviewer, "review_next", filters={"namespace": "shared"})
        assert lease.get("available") is True, lease
        job = lease["job"]
        assert job["entry_id"] == proposal_entry or job["revision_id"] == proposal_revision
        reviewed = env.ok(
            reviewer,
            "submit_review",
            entry_id=job["entry_id"],
            revision_id=job["revision_id"],
            result="supports",
            method="independent review",
            evidence="checked the proposed consolidation sources",
            evidence_class="source_checked",
            job_id=job["job_id"],
            lease_id=job["lease_id"],
        )
        assert reviewed["published"] is True
        assert (
            env.scalar(
                "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?",
                (job["revision_id"],),
            )
            == "published"
        )

    # Parent cycle rejection (the contract does not pin a public parent-update method).
    columns = {str(row["name"]) for row in env.rows("PRAGMA table_info(topics)")}
    assert {"topic_id", "namespace", "slug", "parent_topic_id"} <= columns
    topics = env.service.topics
    now = datetime.now(UTC)
    with env.db.transaction() as conn:
        cycle_parent = topics.resolve_or_create(conn, "shared", "project/m06/cycle-parent", now)
        cycle_child = topics.resolve_or_create(conn, "shared", "project/m06/cycle-parent/cycle-child", now)
        set_parent = next(
            (
                getattr(topics, name)
                for name in ("set_parent", "update_parent", "reparent")
                if hasattr(topics, name)
            ),
            None,
        )
        if set_parent is not None:
            with pytest.raises(ServiceError):
                set_parent(conn, cycle_parent, cycle_child)
        else:
            # Path resolution must not silently turn an existing topic into its own descendant.
            with contextlib.suppress(ServiceError):
                topics.resolve_or_create(
                    conn, "shared", "project/m06/cycle-parent/cycle-child/cycle-parent", now
                )
    parent_map = {
        str(row["topic_id"]): (str(row["parent_topic_id"]) if row["parent_topic_id"] else None)
        for row in env.rows("SELECT topic_id, parent_topic_id FROM topics WHERE namespace = 'shared'")
    }
    assert not any(_has_parent_cycle(topic, parent_map) for topic in parent_map), parent_map


def _has_parent_cycle(start: str, parents: dict[str, str | None]) -> bool:
    seen: set[str] = set()
    current: str | None = start
    while current is not None:
        if current in seen:
            return True
        seen.add(current)
        current = parents.get(current)
    return False
