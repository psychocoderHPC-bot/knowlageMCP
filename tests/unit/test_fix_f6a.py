# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for the F6a seeding performance fixes."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.db import Database
from knowlage_mcp.migrations import MAX_VERSION, V4_PERFORMANCE_INDEXES
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    Kind,
    Lifecycle,
    RecordRequest,
    ServiceError,
)


def _checkpoint_items(claims: list[str], *, start: int = 0, published: bool = False) -> tuple[Any, ...]:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    items: list[CheckpointItem] = []
    for offset, claim in enumerate(claims):
        index = start + offset
        payload = EntryPayload(
            kind=Kind.OBSERVATION,
            title=f"fix-f6a title {index}",
            claim=claim,
            observed_at=base + timedelta(seconds=index),
            lifecycle=Lifecycle.PUBLISHED if published else Lifecycle.CANDIDATE,
        )
        items.append(CheckpointItem(entry=payload))
    return tuple(items)


def _capture(
    env: ServiceEnv,
    session: Any,
    claims: list[str],
    key: str,
    *,
    start: int = 0,
    published: bool = False,
):
    request = CaptureCheckpointRequest(
        namespace="shared",
        event="fix_f6a",
        items=_checkpoint_items(claims, start=start, published=published),
        idempotency_key=key,
    )
    return env.service.knowledge.capture_checkpoint(session, request)


def _plan_detail(conn: Any, sql: str) -> str:
    return " ".join(str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql))


def _quota_statements(statements: list[str]) -> list[str]:
    return [
        sql
        for sql in statements
        if sql.lstrip().startswith("SELECT COUNT(*)")
        and "lifecycle = 'candidate'" in sql
        and "created_at >" in sql
    ]


def test_performance_indexes_exist_and_heal_existing_v4(tmp_path: Path) -> None:
    database = Database(tmp_path / "knowledge.sqlite3")
    try:
        assert database.migrate() == MAX_VERSION == 4
        conn = database.connect()
        names = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        for name, _statement in V4_PERFORMANCE_INDEXES:
            assert name in names

        conn.execute("DROP INDEX idx_entry_revisions_candidate_created")
        assert database.migrate() == 4
        names = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        assert "idx_entry_revisions_candidate_created" in names
    finally:
        database.close()


def test_write_path_queries_use_indexes_and_bounded_quota(tmp_path: Path) -> None:
    env = build_env(
        tmp_path,
        limits={"candidate_writes_per_hour": 50, "candidate_writes_per_hour_global": 100},
    )
    try:
        registration = env.register()
        session = env.session(registration)
        conn = env.db.connect()
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            _capture(env, session, ["indexed quota probe"], "plan-checkpoint")
            env.service.record(
                session,
                RecordRequest(
                    namespace="shared",
                    entry=EntryPayload(
                        kind=Kind.OBSERVATION,
                        title="plan record",
                        claim="indexed record probe",
                        observed_at=datetime(2026, 1, 1, tzinfo=UTC),
                    ),
                ),
            )
        finally:
            conn.set_trace_callback(None)

        quota_sql = _quota_statements(statements)
        assert len(quota_sql) >= 2
        for sql in quota_sql:
            plan = _plan_detail(conn, sql)
            assert "LIMIT" in sql.upper()
            assert "SCAN entry_revisions" not in plan
            assert "SCAN r" not in plan
            assert "idx_entry_revisions_candidate" in plan

        semantic_sql = [
            sql for sql in statements if sql.lstrip().startswith("SELECT") and "semantic_hash" in sql
        ]
        assert semantic_sql
        for sql in semantic_sql:
            plan = _plan_detail(conn, sql)
            assert "idx_revision_policy_semantic_hash" in plan
            assert "SCAN entries" not in plan
            assert "SCAN revision_policy" not in plan

        dedupe_sql = [
            sql for sql in statements if sql.lstrip().startswith("SELECT") and "content_hash" in sql
        ]
        assert len(dedupe_sql) >= 2
        for sql in dedupe_sql:
            plan = _plan_detail(conn, sql)
            assert "idx_entry_revisions_content_hash" in plan
    finally:
        env.db.close()


def test_quota_semantics_window_duplicate_and_batch_rollback(tmp_path: Path) -> None:
    env = build_env(
        tmp_path / "window",
        limits={"candidate_writes_per_hour": 2, "candidate_writes_per_hour_global": 100},
    )
    try:
        registration = env.register()
        session = env.session(registration)
        first = _capture(env, session, ["one"], "k1")
        assert first.items[0].action == "created"
        second = _capture(env, session, ["two"], "k2")
        assert second.items[0].action == "created"

        duplicate = _capture(env, session, ["one"], "k3")
        assert duplicate.items[0].action == "duplicate"
        with pytest.raises(ServiceError) as excinfo:
            _capture(env, session, ["three"], "k4")
        assert excinfo.value.code is ErrorCode.RATE_LIMITED

        conn = env.db.connect()
        assert int(conn.execute("SELECT COUNT(*) FROM entry_revisions").fetchone()[0]) == 2

        env.clock.advance(3601)
        after_window = _capture(env, session, ["four"], "k5")
        assert after_window.items[0].action == "created"
        assert int(conn.execute("SELECT COUNT(*) FROM entry_revisions").fetchone()[0]) == 3
    finally:
        env.db.close()

    batch_env = build_env(
        tmp_path / "batch",
        limits={"candidate_writes_per_hour": 2, "candidate_writes_per_hour_global": 100},
    )
    try:
        registration = batch_env.register()
        session = batch_env.session(registration)
        with pytest.raises(ServiceError) as excinfo:
            _capture(batch_env, session, ["a", "b", "c"], "batch")
        assert excinfo.value.code is ErrorCode.RATE_LIMITED
        conn = batch_env.db.connect()
        assert int(conn.execute("SELECT COUNT(*) FROM entry_revisions").fetchone()[0]) == 0
        assert int(conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]) == 0
    finally:
        batch_env.db.close()


def _seed_published(count: int, root: Path) -> float:
    env = build_env(
        root,
        limits={
            "candidate_writes_per_hour": count + 100,
            "candidate_writes_per_hour_global": count + 100,
        },
    )
    try:
        registration = env.register(label="f6a-seed", source="f6a")
        env.service.grants_add(registration.agent_id, "shared", "operator")
        session = env.service.authenticate(registration.session_token)
        started = time.perf_counter()
        for start in range(0, count, 3):
            claims = [f"scale claim {index}" for index in range(start, min(start + 3, count))]
            result = _capture(
                env,
                session,
                claims,
                f"scale-{start}",
                start=start,
                published=True,
            )
            assert all(item.action == "created" for item in result.items)
        elapsed = time.perf_counter() - started
        assert elapsed > 0
        return count / elapsed
    finally:
        env.db.close()


def test_seeding_throughput_scales_near_linearly(tmp_path: Path) -> None:
    small_rate = _seed_published(1_000, tmp_path / "small")
    large_rate = _seed_published(5_000, tmp_path / "large")
    # Five times as many rows must not collapse throughput. A quadratic quota
    # scan drops well below this bound; indexed/bounded quotas stay near flat.
    assert large_rate >= small_rate * 0.55
