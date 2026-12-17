# SPDX-FileCopyrightText: 2026 René Widerå
# SPDX-License-Identifier: ISC
"""Regression tests for F9c page snapshot cleanup commit semantics."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.db import Database, iso
from knowlage_mcp.models import ErrorCode, ServiceError, SessionInfo
from knowlage_mcp.retrieval import SearchCompactRequest


def _seed(env: ServiceEnv, marker: str, count: int = 3) -> None:
    for index in range(count):
        env.service.memory_add(
            namespace="shared",
            kind="observation",
            text=f"{marker} entry {index}",
            title=f"{marker} {index}",
        )


def _first_cursor(env: ServiceEnv, session: SessionInfo, marker: str) -> str:
    page = env.service.retrieval.search_compact(
        session,
        SearchCompactRequest(query=marker, max_results=1, max_bytes=1800),
    )
    assert page.next_cursor is not None
    return page.next_cursor


def _snapshot_exists(env: ServiceEnv, handle: str) -> bool:
    row = (
        env.db.connect()
        .execute(
            "SELECT 1 FROM page_snapshots WHERE handle_id = ?",
            (handle,),
        )
        .fetchone()
    )
    return row is not None


def test_F9c_valid_consumption_deletes_snapshot_and_reuse_restarts(env: ServiceEnv) -> None:
    _seed(env, "F9CVALID")
    reader = env.session(env.register(label="reader"))
    cursor = _first_cursor(env, reader, "F9CVALID")
    assert _snapshot_exists(env, cursor)

    second = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="F9CVALID", max_results=1, max_bytes=1800, cursor=cursor),
    )
    assert second.results
    assert not _snapshot_exists(env, cursor)

    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="F9CVALID", max_results=1, max_bytes=1800, cursor=cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    assert not _snapshot_exists(env, cursor)


def test_F9c_expired_snapshot_row_is_deleted_on_restart(env: ServiceEnv) -> None:
    _seed(env, "F9CEXPIRE")
    reader = env.session(env.register(label="reader"))
    cursor = _first_cursor(env, reader, "F9CEXPIRE")
    assert _snapshot_exists(env, cursor)

    env.clock.advance(3 * 3600)
    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="F9CEXPIRE", max_results=1, max_bytes=1800, cursor=cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    assert not _snapshot_exists(env, cursor)


def test_F9c_epoch_mismatch_snapshot_row_is_deleted_on_restart(env: ServiceEnv) -> None:
    _seed(env, "F9CEPOCH")
    reader = env.session(env.register(label="reader"))
    cursor = _first_cursor(env, reader, "F9CEPOCH")
    assert _snapshot_exists(env, cursor)

    env.db.rotate_epoch()
    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="F9CEPOCH", max_results=1, max_bytes=1800, cursor=cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    assert not _snapshot_exists(env, cursor)


def test_F9c_grant_mismatch_snapshot_row_is_deleted_on_restart(env: ServiceEnv) -> None:
    _seed(env, "F9CGRANT")
    reader = env.session(env.register(label="reader"))
    cursor = _first_cursor(env, reader, "F9CGRANT")
    assert _snapshot_exists(env, cursor)

    # Revoke one role while reader access to the shared namespace remains so
    # the query hash and namespace set still match and the grant fingerprint
    # is the restart trigger.
    with env.db.transaction() as conn:
        changed = conn.execute(
            "UPDATE grants SET revoked_at = ? "
            "WHERE agent_id = ? AND namespace = 'shared' AND role = 'contributor' "
            "AND revoked_at IS NULL",
            (iso(env.service._now()), reader.agent_id),
        ).rowcount
    assert changed == 1

    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="F9CGRANT", max_results=1, max_bytes=1800, cursor=cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    assert not _snapshot_exists(env, cursor)


def test_F9c_query_mismatch_restarts_without_consuming_snapshot(env: ServiceEnv) -> None:
    _seed(env, "F9CQUERY")
    reader = env.session(env.register(label="reader"))
    cursor = _first_cursor(env, reader, "F9CQUERY")
    assert _snapshot_exists(env, cursor)

    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="F9COTHER", max_results=1, max_bytes=1800, cursor=cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    assert _snapshot_exists(env, cursor)

    # The legitimate query still consumes the snapshot atomically.
    page = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="F9CQUERY", max_results=1, max_bytes=1800, cursor=cursor),
    )
    assert page.results
    assert not _snapshot_exists(env, cursor)


def test_F9c_cleanup_delete_is_committed_for_new_connections(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        _seed(env, "F9CRESTART")
        reader = env.session(env.register(label="reader"))
        cursor = _first_cursor(env, reader, "F9CRESTART")
        assert _snapshot_exists(env, cursor)
        env.clock.advance(3 * 3600)
        with pytest.raises(ServiceError) as excinfo:
            env.service.retrieval.search_compact(
                reader,
                SearchCompactRequest(query="F9CRESTART", max_results=1, max_bytes=1800, cursor=cursor),
            )
        assert excinfo.value.code is ErrorCode.CURSOR_RESTART
        fresh = Database(env.config.storage.database)
        try:
            row = (
                fresh.connect()
                .execute(
                    "SELECT 1 FROM page_snapshots WHERE handle_id = ?",
                    (cursor,),
                )
                .fetchone()
            )
        finally:
            fresh.close()
        assert row is None
    finally:
        env.db.close()
