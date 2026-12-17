# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for F5c latency, telemetry buffering, and index wiring."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.db import Database, iso
from knowlage_mcp.models import ErrorCode, SearchFilters, SearchRequest, ServiceError
from knowlage_mcp.stats import TelemetryBuffer


def test_identity_authenticate_throttles_session_touch(env: ServiceEnv) -> None:
    registration = env.register(label="throttle")
    session = env.session(registration)
    conn = env.db.connect()
    row = conn.execute(
        "SELECT last_seen_at, idle_expires_at FROM sessions WHERE session_id = ?",
        (registration.session_id,),
    ).fetchone()
    assert row is not None
    initial_last_seen = str(row["last_seen_at"])
    initial_idle = str(row["idle_expires_at"])
    assert iso(session.last_seen_at) == initial_last_seen

    env.clock.advance(10)
    refreshed = env.service.authenticate(registration.session_token)
    row = conn.execute(
        "SELECT last_seen_at, idle_expires_at FROM sessions WHERE session_id = ?",
        (registration.session_id,),
    ).fetchone()
    assert row is not None
    # The persisted touch is throttled, but the returned derived values reflect this call.
    assert str(row["last_seen_at"]) == initial_last_seen
    assert str(row["idle_expires_at"]) == initial_idle
    assert iso(refreshed.last_seen_at) == iso(env.service._now())

    env.clock.advance(20)
    env.service.authenticate(registration.session_token)
    row = conn.execute(
        "SELECT last_seen_at, idle_expires_at FROM sessions WHERE session_id = ?",
        (registration.session_id,),
    ).fetchone()
    assert row is not None
    assert str(row["last_seen_at"]) == iso(env.service._now())
    assert str(row["idle_expires_at"]) != initial_idle

    # Cache use never bypasses revocation or expiry checks.
    env.service.session_close(refreshed)
    with pytest.raises(ServiceError) as excinfo:
        env.service.authenticate(registration.session_token)
    assert excinfo.value.code is ErrorCode.SESSION_EXPIRED


def test_identity_touch_interval_is_capped_by_idle_timeout(tmp_path: Path) -> None:
    env = build_env(
        tmp_path,
        identity={"session_idle_timeout": 60},
    )
    try:
        registration = env.register(label="short-idle")
        env.session(registration)
        conn = env.db.connect()
        before = conn.execute(
            "SELECT last_seen_at FROM sessions WHERE session_id = ?", (registration.session_id,)
        ).fetchone()
        assert before is not None
        # Default touch interval (30s) is capped at idle/4 = 15s.
        env.clock.advance(16)
        env.service.authenticate(registration.session_token)
        after = conn.execute(
            "SELECT last_seen_at FROM sessions WHERE session_id = ?", (registration.session_id,)
        ).fetchone()
        assert after is not None
        assert str(after["last_seen_at"]) == iso(env.service._now())
    finally:
        env.db.close()


def test_identity_touch_disabled_zero_updates_every_call(tmp_path: Path) -> None:
    env = build_env(tmp_path, identity={"session_touch_interval": 0})
    try:
        registration = env.register(label="no-throttle")
        env.session(registration)
        env.clock.advance(1)
        env.service.authenticate(registration.session_token)
        row = (
            env.db.connect()
            .execute("SELECT last_seen_at FROM sessions WHERE session_id = ?", (registration.session_id,))
            .fetchone()
        )
        assert row is not None
        assert str(row["last_seen_at"]) == iso(env.service._now())
    finally:
        env.db.close()


def test_identity_cache_reflects_grant_changes(env: ServiceEnv) -> None:
    registration = env.register(label="grant-refresh")
    session = env.session(registration)
    assert all(grant.role.value != "operator" for grant in session.grants)
    request = env.service.request_mentor(session, "shared", ["operator"])
    env.service.approve(request.request_id, role="operator", namespace="shared")
    refreshed = env.service.authenticate(registration.session_token)
    assert any(grant.role.value == "operator" for grant in refreshed.grants)


def test_telemetry_buffer_aggregates_and_stats_flushes(env: ServiceEnv) -> None:
    registration = env.register(label="reader")
    session = env.session(registration)
    conn = env.db.connect()
    before_reads = conn.execute(
        "SELECT COALESCE(SUM(count), 0) FROM counters WHERE operation = 'read'"
    ).fetchone()[0]
    assert int(before_reads) == 0

    for index in range(3):
        env.service.search(
            session,
            SearchRequest(query=f"buffered query {index}", filters=SearchFilters(namespace="shared")),
        )
    after_calls = conn.execute(
        "SELECT COALESCE(SUM(count), 0) FROM counters WHERE operation = 'read'"
    ).fetchone()[0]
    assert int(after_calls) == 0
    assert env.service._telemetry.pending_events >= 3

    stats = env.service.memory_stats(days=30, namespaces=["shared"])
    assert stats["metrics"]["retrieval_funnel"]["reads"] == 3
    persisted = conn.execute(
        "SELECT COALESCE(SUM(count), 0) FROM counters WHERE operation = 'read'"
    ).fetchone()[0]
    assert int(persisted) == 3
    assert env.service._telemetry.pending_events == 0

    env.service.search(
        session,
        SearchRequest(query="pending before close", filters=SearchFilters(namespace="shared")),
    )
    assert env.service._telemetry.pending_events == 1
    db_path = env.config.storage.database
    env.service.close()
    raw = sqlite3.connect(str(db_path))
    try:
        final = raw.execute(
            "SELECT COALESCE(SUM(count), 0) FROM counters WHERE operation = 'read'"
        ).fetchone()[0]
    finally:
        raw.close()
    assert int(final) == 4


def test_rejected_and_unauthorized_requests_are_counted(env: ServiceEnv) -> None:
    registration = env.register(label="normal")
    session = env.session(registration)
    with pytest.raises(ServiceError) as bad_token:
        env.service.authenticate("invalid-token")
    assert bad_token.value.code is ErrorCode.AUTH_REQUIRED
    with pytest.raises(ServiceError) as forbidden:
        env.service.get_memory_stats(session, days=30, namespaces=["shared"])
    assert forbidden.value.code is ErrorCode.FORBIDDEN

    stats = env.service.memory_stats(days=30, namespaces=["shared"])
    assert stats["metrics"]["cost"]["errors"] >= 2
    assert stats["metrics"]["write_distribution"]["permission_failures"] >= 2
    rows = (
        env.db.connect()
        .execute("SELECT operation, status, count FROM counters WHERE operation = 'error'")
        .fetchall()
    )
    statuses = {str(row["status"]): int(row["count"]) for row in rows}
    assert statuses.get("auth_required", 0) >= 1
    assert statuses.get("forbidden", 0) >= 1


def test_telemetry_buffer_flush_failure_requeues_and_bounds(env: ServiceEnv) -> None:
    buffer = TelemetryBuffer(flush_interval_s=0.5, max_pending_events=10, max_pending_buckets=10)
    buffer.add_counter(namespace="shared", operation="read", status="ok", at=env.clock(), now=0.0)
    buffer.add_counter(namespace="shared", operation="read", status="ok", at=env.clock(), now=0.0)
    assert buffer.pending_events == 2
    assert not buffer.should_flush(now=0.0)
    assert not buffer.should_flush(now=0.4)
    assert buffer.should_flush(now=0.6)

    blocker = sqlite3.connect(str(env.config.storage.database), timeout=0, isolation_level=None)
    try:
        blocker.execute("PRAGMA busy_timeout=0")
        blocker.execute("BEGIN IMMEDIATE")
        assert buffer.flush(env.db, busy_timeout_ms=20, force=True, now=1.0) is False
        assert buffer.pending_events == 2
        assert buffer.flush_failures == 1
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert buffer.flush(env.db, force=True, now=2.0) is True
    row = (
        env.db.connect()
        .execute(
            "SELECT count FROM counters WHERE namespace = 'shared' AND operation = 'read' AND status = 'ok'"
        )
        .fetchone()
    )
    assert row is not None and int(row["count"]) == 2

    # The hard bound drops excess increments only after flush retries fail.
    bounded = TelemetryBuffer(flush_interval_s=0.5, max_pending_events=2, max_pending_buckets=2)
    assert bounded.should_flush(now=0.0) is False
    bounded.add_counter(namespace="shared", operation="read", status="ok", at=env.clock(), now=0.0)
    bounded.add_counter(namespace="shared", operation="read", status="ok", at=env.clock(), now=0.0)
    assert bounded.should_flush(now=0.0)
    for _ in range(8):
        bounded.add_counter(namespace="shared", operation="read", status="ok", at=env.clock(), now=3.0)
    assert bounded.pending_events <= bounded.max_pending_events * 2
    assert bounded.dropped_events >= 1


def test_memory_add_and_correct_maintain_identifier_index(env: ServiceEnv) -> None:
    added = env.service.memory_add(
        kind="observation",
        namespace="shared",
        text="Use SimdPtr::shift for lane moves.",
        title="SimdPtr::shift note",
    )
    conn = env.db.connect()
    added_tokens = {
        str(row["token"])
        for row in conn.execute(
            "SELECT token, field FROM entry_identifiers WHERE revision_id = ?",
            (added.entry.revision_id,),
        ).fetchall()
    }
    assert "simdptr::shift" in added_tokens

    corrected = env.service.memory_correct(
        added.entry.entry_id,
        added.entry.revision_id,
        "Use hipStreamLegacy for legacy streams.",
    )
    assert corrected.entry.revision_id != added.entry.revision_id
    corrected_rows = conn.execute(
        "SELECT token, field FROM entry_identifiers WHERE revision_id = ?",
        (corrected.entry.revision_id,),
    ).fetchall()
    corrected_tokens = {str(row["token"]): str(row["field"]) for row in corrected_rows}
    assert "hipstreamlegacy" in corrected_tokens
    assert corrected_tokens["hipstreamlegacy"] == "claim"

    # Searching the corrected identifier succeeds through the indexed table lane.
    registration = env.register(label="identifier-reader")
    session = env.session(registration)
    from knowlage_mcp.retrieval import SearchCompactRequest

    response = env.service.retrieval.search_compact(session, SearchCompactRequest(query="hipStreamLegacy"))
    assert any(result.revision_id == corrected.entry.revision_id for result in response.results)


def test_sqlite_configuration_is_applied_and_explicit_timeout_preserved(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        conn = env.db.connect()
        assert env.db.busy_timeout_ms == env.config.storage.sqlite_busy_timeout_ms
        busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        assert busy_timeout == env.config.storage.sqlite_busy_timeout_ms
        assert int(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]) == (
            env.config.storage.sqlite_wal_autocheckpoint_pages
        )
        cache_size = int(conn.execute("PRAGMA cache_size").fetchone()[0])
        assert cache_size == -env.config.storage.sqlite_cache_size_kib
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
    finally:
        env.db.close()

    database = Database(tmp_path / "explicit.sqlite3", busy_timeout_ms=321)
    try:
        database.migrate()
        from knowlage_mcp.config import Config, StorageConfig, resolve_paths
        from knowlage_mcp.evidence import EvidenceStore
        from knowlage_mcp.service import KnowledgeService

        config = resolve_paths(
            Config(
                storage=StorageConfig(
                    database=tmp_path / "explicit.sqlite3",
                    evidence_dir=tmp_path / "evidence",
                    backup_dir=tmp_path / "backups",
                )
            )
        )
        evidence = EvidenceStore(
            config.storage.evidence_dir,
            quota_bytes=8 * 1024 * 1024,
            max_object_bytes=config.limits.evidence_object_bytes,
        )
        service = KnowledgeService(config, database, evidence)
        try:
            assert database.busy_timeout_ms == 321
            assert int(database.connect().execute("PRAGMA busy_timeout").fetchone()[0]) == 321
        finally:
            service.close()
    finally:
        database.close()


def test_scoring_version_docs_and_example_match_v21() -> None:
    root = Path(__file__).resolve().parents[2]
    example = (root / "config.example.toml").read_text(encoding="utf-8")
    docs = (root / "docs" / "configuration.md").read_text(encoding="utf-8")
    assert 'scoring_version = "v2.1"' in example
    assert "v2.0" not in example
    assert "| `scoring_version` | `v2.1` |" in docs
    assert "| `scoring_version` | `v2.0` |" not in docs
