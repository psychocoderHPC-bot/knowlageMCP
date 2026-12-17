# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase F statistics: exact denominators, dedupe, redaction and formatting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import ServiceEnv
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    FeedbackCategory,
    Kind,
    RecordFeedbackRequest,
    RecordOutcomeRequest,
    ServiceError,
)
from knowlage_mcp.stats import (
    MemoryStatsEngine,
    compute_memory_stats,
    record_counter,
    record_retrieval,
    render_human,
)


def _item(claim: str, title: str = "finding") -> CheckpointItem:
    return CheckpointItem(entry=EntryPayload(kind=Kind.OBSERVATION, title=title, claim=claim))


def test_record_counter_buckets_pseudonym_and_redaction(env: ServiceEnv) -> None:
    at = env.clock()
    with env.db.transaction() as conn:
        record_counter(
            conn,
            namespace="shared",
            operation="read",
            status="ok",
            latency_ms=12.0,
            bytes_len=2100,
            task_label="SECRET-TASK-LABEL",
            at=at,
        )
        record_counter(
            conn,
            namespace="shared",
            operation="read",
            status="ok",
            latency_ms=12.0,
            bytes_len=2100,
            task_label="SECRET-TASK-LABEL",
            at=at,
        )
        record_counter(
            conn,
            namespace="shared",
            operation="filtered",
            status="scope",
            latency_ms=200.0,
            bytes_len=100,
            task_label="other-task",
            at=at,
        )
    rows = env.db.connect().execute("SELECT * FROM counters ORDER BY count DESC").fetchall()
    assert rows[0]["count"] == 2
    assert rows[0]["latency_bucket"] == "10-50ms"
    assert rows[0]["byte_bucket"] == "2000-2400"
    assert rows[0]["task_pseudonym"] and rows[0]["task_pseudonym"] != "SECRET-TASK-LABEL"
    assert len(rows[0]["task_pseudonym"]) == 16
    blob = json.dumps([dict(row) for row in rows], default=str)
    assert "SECRET-TASK-LABEL" not in blob
    stats = compute_memory_stats(env.db, days=30, namespaces=["shared"], now=at, min_group=2)
    rendered = json.dumps(stats, default=str)
    assert "SECRET-TASK-LABEL" not in rendered
    assert stats["metrics"]["retrieval_funnel"]["reads"] == 2
    assert stats["metrics"]["retrieval_funnel"]["filtered"]["reasons"]["scope"] == 1
    assert stats["metrics"]["cost"]["byte_buckets"]["2000-2400"] == 2
    assert stats["metrics"]["cost"]["token_estimate_method"] == "ceil(utf8_bytes/4)"
    assert stats["metrics"]["cost"]["measured_tokens"] == "unknown"
    assert "unknown" in stats["metrics"]["repeated_investigation"]["status"]
    assert "unknown" in stats["metrics"]["capture_recall"]["status"]


def test_record_retrieval_rejects_unknown_operation(env: ServiceEnv) -> None:
    registration = env.register(label="agent")
    session = env.session(registration)
    with env.db.transaction() as conn:
        record_retrieval(
            conn,
            session=session,
            operation="returned",
            namespace="shared",
            bytes_len=512,
            latency_ms=5.0,
            at=env.clock(),
        )
        with pytest.raises(ServiceError) as excinfo:
            record_retrieval(conn, session=session, operation="bogus_operation")
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT


def test_o06_denominators_dedupe_helpful_and_unknowns(env: ServiceEnv) -> None:
    first = env.service.register(label="task-one-agent", task="o06-task-one", source="t")
    second = env.service.register(label="task-two-agent", task="o06-task-two", source="t")
    voter = env.service.register(label="voter", task="o06-voter-task", source="t")
    first_session = env.session(first)
    second_session = env.session(second)
    voter_session = env.session(voter)
    knowledge = env.service.knowledge
    request = CaptureCheckpointRequest(
        namespace="shared",
        event="checkpoint",
        idempotency_key="o06-capture-1",
        items=(_item("O06CLAIMTOKEN unique observation for task one", "O06 task one"),),
    )
    captured = knowledge.capture_checkpoint(first_session, request)
    replay = knowledge.capture_checkpoint(first_session, request)
    assert replay.items[0].revision_id == captured.items[0].revision_id
    revision_id = captured.items[0].revision_id
    outcome_one = RecordOutcomeRequest(
        outcome="success",
        task_label="o06-task-one",
        revision_ids=(revision_id,),
        idempotency_key="o06-outcome-1",
    )
    first_outcome = env.service.record_outcome(first_session, outcome_one)
    env.service.record_outcome(first_session, outcome_one)
    env.service.record_outcome(
        second_session,
        RecordOutcomeRequest(
            outcome="success",
            task_label="o06-task-two",
            revision_ids=(),
            idempotency_key="o06-outcome-2",
        ),
    )
    feedback_request = RecordFeedbackRequest(
        revision_id=revision_id,
        feedback=FeedbackCategory.HELPFUL,
        reason="avoided_reinvestigation",
        idempotency_key="o06-feedback-1",
    )
    feedback = knowledge.record_feedback(voter_session, feedback_request)
    replay_feedback = knowledge.record_feedback(voter_session, feedback_request)
    assert replay_feedback.feedback_id == feedback.feedback_id
    assert first_outcome.outcome == "success"

    stats = compute_memory_stats(env.db, days=30, namespaces=["shared"], now=env.clock(), min_group=5)
    metrics = stats["metrics"]
    coverage = metrics["capture_coverage"]
    assert coverage["completed_families"] == 2
    assert coverage["families_with_substantive_capture"] == 1
    assert coverage["coverage"] == 0.5
    assert "unfinished" in json.dumps(coverage).lower()
    assert metrics["retrieval_funnel"]["helpful"] == 1
    assert metrics["retrieval_funnel"]["use"]["helpful"] == 1
    assert metrics["retrieval_funnel"]["feedback_total"] == 1
    for key in ("repeated_investigation", "capture_recall"):
        assert "unknown" in json.dumps(metrics[key]).lower()
    for key in (
        "capture_coverage",
        "write_distribution",
        "review_health",
        "retrieval_funnel",
        "cost",
        "repeated_investigation",
        "capture_recall",
    ):
        assert key in metrics
    blob = json.dumps(stats, ensure_ascii=False, default=str)
    assert "O06CLAIMTOKEN" not in blob
    assert "o06-task-one" not in blob
    assert stats["client_labels_unverified"] is True
    assert isinstance(stats["suppressed_groups"], int)

    # Deterministic repeated reads and human rendering.
    again = compute_memory_stats(env.db, days=30, namespaces=["shared"], now=env.clock(), min_group=5)
    assert again["metrics"] == metrics
    human = render_human(stats)
    assert human.strip()
    assert "capture" in human.lower()
    assert "knowledge" in human.lower()
    assert "O06CLAIMTOKEN" not in human


def test_stats_window_bounds_and_engine_wrapper(env: ServiceEnv) -> None:
    engine = MemoryStatsEngine(env.db, min_group=5)
    stats = engine.compute(days=30, now=env.clock())
    assert stats["window_days"] == 30
    assert stats["namespaces"]
    with pytest.raises(ServiceError) as excinfo:
        compute_memory_stats(env.db, days=0)
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(ServiceError) as excinfo:
        compute_memory_stats(env.db, days=366)
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(ServiceError) as excinfo:
        compute_memory_stats(env.db, days=30, min_group=0)
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    with env.db.transaction() as conn:
        record_counter(
            conn,
            namespace="shared",
            operation="returned",
            status="ok",
            bytes_len=900,
            latency_ms=4.0,
            task_label="task-a",
            at=env.clock(),
        )
    day_one = env.clock()
    env.clock.advance(40 * 86400)
    recent = compute_memory_stats(env.db, days=30, now=env.clock(), min_group=1)
    assert recent["metrics"]["retrieval_funnel"]["returned"] == 0
    env.clock.now = day_one
    in_window = compute_memory_stats(env.db, days=30, now=env.clock(), min_group=1)
    assert in_window["metrics"]["retrieval_funnel"]["returned"] == 1


def test_min_group_suppression_counts_small_groups(env: ServiceEnv) -> None:
    for index in range(2):
        registration = env.service.register(
            label=f"small-{index}", task=f"task-{index}", model=f"model-{index}", source="t"
        )
        session = env.session(registration)
        env.service.record_outcome(
            session,
            RecordOutcomeRequest(
                outcome="success",
                task_label=f"task-{index}",
                idempotency_key=f"out-{index}",
            ),
        )
    stats = compute_memory_stats(env.db, days=30, min_group=5, now=env.clock())
    assert stats["breakdowns"]["client_labels"]["trust"] == "unverified_client_reported"
    assert stats["breakdowns"]["client_labels"]["model"] == {}
    assert stats["suppressed_groups"] >= 2
    visible = compute_memory_stats(env.db, days=30, min_group=1, now=env.clock())
    assert visible["breakdowns"]["client_labels"]["model"]
    assert visible["suppressed_groups"] == 0


def test_compute_metrics_do_not_leak_claim_or_query(env: ServiceEnv, tmp_path: Path) -> None:
    registration = env.service.register(label="agent", task="sensitive-task", source="t")
    session = env.session(registration)
    captured = env.service.knowledge.capture_checkpoint(
        session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="leak-key",
            items=(_item("LEAK-TOKEN-4571 claim body", "LEAK title"),),
        ),
    )
    assert captured.items
    with env.db.transaction() as conn:
        record_counter(
            conn,
            namespace="shared",
            operation="read",
            status="ok",
            task_label="QUERYTOKEN-SECRET",
            at=env.clock(),
        )
    stats = compute_memory_stats(env.db, days=30, namespaces=["shared"], now=env.clock())
    blob = json.dumps(stats, ensure_ascii=False)
    assert "LEAK-TOKEN-4571" not in blob
    assert "QUERYTOKEN-SECRET" not in blob
    assert not list(tmp_path.glob("*.jsonl"))
