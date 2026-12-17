# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for F9b import/restore identifiers and stats flush warnings."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.config import resolve_paths
from knowlage_mcp.db import Database, iso, utcnow
from knowlage_mcp.evidence import EvidenceStore
from knowlage_mcp.models import ErrorCode, SearchFilters, SearchRequest, ServiceError
from knowlage_mcp.service import KnowledgeService


def _identifier_rows(
    conn: sqlite3.Connection,
    *,
    revision_id: str | None = None,
    entry_id: str | None = None,
) -> list[tuple[str, str, str, str]]:
    clauses: list[str] = []
    params: list[str] = []
    if revision_id is not None:
        clauses.append("revision_id = ?")
        params.append(revision_id)
    if entry_id is not None:
        clauses.append("entry_id = ?")
        params.append(entry_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        "SELECT token, revision_id, entry_id, field FROM entry_identifiers" + where,
        tuple(params),
    ).fetchall()
    return sorted(
        (str(row["token"]), str(row["revision_id"]), str(row["entry_id"]), str(row["field"])) for row in rows
    )


def _search_revision_ids(
    service: KnowledgeService,
    session: Any,
    query: str,
    namespace: str = "shared",
) -> set[str]:
    response = service.search(
        session,
        SearchRequest(query=query, filters=SearchFilters(namespace=namespace)),
    )
    return {result.revision_id for result in response.results}


def _restored_service(env: ServiceEnv, destination: Path) -> tuple[KnowledgeService, Database]:
    config = env.config.model_copy(deep=True)
    config.storage.database = destination / "knowledge.sqlite3"
    config.storage.evidence_dir = destination / "evidence"
    config.storage.backup_dir = destination / "backups"
    config = resolve_paths(config)
    db = Database(config.storage.database)
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=config.storage.evidence_quota_bytes,
        max_object_bytes=config.limits.evidence_object_bytes,
    )
    service = KnowledgeService(config, db, evidence, clock=env.clock, monotonic=env.monotonic)
    return service, db


def test_v2_export_import_populates_identifiers_and_rebuild_is_idempotent(
    env: ServiceEnv, tmp_path: Path
) -> None:
    entry = env.service.memory_add(
        kind="observation",
        namespace="shared",
        text="Import keeps SimdPtr::shift and hipStreamLegacy searchable",
        title="Import identifier maintenance SimdPtr::shift",
    )
    entry_id = entry.entry.entry_id
    revision_id = entry.entry.revision_id
    source_rows = _identifier_rows(env.db.connect(), revision_id=revision_id)
    assert {"simdptr::shift", "hipstreamlegacy"} <= {row[0] for row in source_rows}

    export_path = tmp_path / "f9b-export.jsonl"
    exported = env.service.export_jsonl_v2(None, export_path)
    assert exported["schema_version"] == 2

    dry_env = build_env(tmp_path / "f9b-dry")
    try:
        dry = dry_env.service.import_jsonl_v2(export_path, dry_run=True)
        assert dry["created_revisions"] >= 1
        assert _identifier_rows(dry_env.db.connect()) == []
    finally:
        dry_env.service.close()

    imported_env = build_env(tmp_path / "f9b-imported")
    try:
        imported = imported_env.service.import_jsonl_v2(export_path)
        assert imported["created_revisions"] >= 1
        conn = imported_env.db.connect()
        imported_rows = _identifier_rows(conn, revision_id=revision_id)
        assert imported_rows == source_rows

        reader = imported_env.session(imported_env.register(label="f9b-reader"))
        for query in ("SimdPtr::shift", "hipStreamLegacy"):
            assert revision_id in _search_revision_ids(imported_env.service, reader, query)
        detail = imported_env.service.get_entry(reader, entry_id)
        assert detail.revision_id == revision_id
        assert detail.lifecycle.value == "published"
        assert detail.evidence_class.value == "operator_confirmed"
        assert "SimdPtr::shift" in detail.claim

        again = imported_env.service.import_jsonl_v2(export_path)
        assert again["created_revisions"] == 0
        assert _identifier_rows(conn, revision_id=revision_id) == imported_rows

        rebuilt = imported_env.service.index_rebuild()
        assert rebuilt is not None
        assert _identifier_rows(conn, revision_id=revision_id) == imported_rows
        for query in ("SimdPtr::shift", "hipStreamLegacy"):
            assert revision_id in _search_revision_ids(imported_env.service, reader, query)
        assert imported_env.service.get_entry(reader, entry_id).revision_id == revision_id

        rebuilt_again = imported_env.service.index_rebuild()
        assert rebuilt_again is not None
        assert _identifier_rows(conn, revision_id=revision_id) == imported_rows
    finally:
        imported_env.service.close()


def test_legacy_v1_import_populates_identifiers_and_keeps_trust_downgrade(
    env: ServiceEnv, repo_root: Path, tmp_path: Path
) -> None:
    fixture = repo_root / "tests" / "fixtures" / "export_v1.jsonl"
    revision_id = "rev_fixture0000000000000001"
    entry_id = "ent_fixture0000000000000001"

    legacy = env.service.import_jsonl(fixture)
    assert legacy["created_revisions"] == 1
    conn = env.db.connect()
    tokens = {row[0] for row in _identifier_rows(conn, revision_id=revision_id)}
    assert {"sy-42", "nebula-7", "orbit-lib"} <= tokens

    registration = env.register(label="f9b-legacy-reader")
    env.service.grants_add(registration.agent_id, "synthetic-lab", "reader")
    session = env.session(registration)
    assert revision_id in _search_revision_ids(env.service, session, "SY-42", namespace="synthetic-lab")
    detail = env.service.get_entry(session, entry_id)
    assert detail.revision_id == revision_id
    assert detail.lifecycle.value == "candidate"
    assert detail.evidence_class.value == "unverified"

    v1_env = build_env(tmp_path / "f9b-v1-transfer")
    try:
        imported = v1_env.service.import_jsonl_v2(fixture)
        assert imported["schema_version"] == 1
        v1_tokens = {row[0] for row in _identifier_rows(v1_env.db.connect(), revision_id=revision_id)}
        assert {"sy-42", "nebula-7", "orbit-lib"} <= v1_tokens
    finally:
        v1_env.service.close()


def test_import_identifiers_respect_deletion_ledger_and_rebuild_safety(tmp_path: Path) -> None:
    source_env = build_env(tmp_path / "f9b-ledger-source")
    target_env = build_env(tmp_path / "f9b-ledger-target")
    try:
        kept = source_env.service.memory_add(
            kind="observation",
            namespace="shared",
            text="Ledger keeps f9b-keep-token",
            title="Keep f9b-keep-token",
        )
        deleted = source_env.service.memory_add(
            kind="observation",
            namespace="shared",
            text="Ledger deletes f9b-forget-token",
            title="Delete f9b-forget-token",
        )
        export_path = tmp_path / "f9b-ledger-export.jsonl"
        source_env.service.export_jsonl_v2(None, export_path)
        ledger_path = tmp_path / "f9b-ledger.jsonl"
        deleted_at = iso(utcnow())
        ledger_path.write_text(
            "\n".join(
                json.dumps(
                    {
                        "object_type": object_type,
                        "object_id": object_id,
                        "deleted_at": deleted_at,
                        "reason": "forget",
                    }
                )
                for object_type, object_id in (
                    ("entry", deleted.entry.entry_id),
                    ("revision", deleted.entry.revision_id),
                )
            )
            + "\n",
            encoding="utf-8",
        )

        result = target_env.service.import_jsonl_v2(export_path, extra_ledger=ledger_path)
        assert result["skipped_deleted"] >= 1
        conn = target_env.db.connect()
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (deleted.entry.entry_id,)).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM entry_revisions WHERE revision_id = ?", (deleted.entry.revision_id,)
            ).fetchone()
            is None
        )
        assert _identifier_rows(conn, entry_id=deleted.entry.entry_id) == []
        assert _identifier_rows(conn, revision_id=deleted.entry.revision_id) == []
        kept_rows = _identifier_rows(conn, revision_id=kept.entry.revision_id)
        assert any(row[0] == "f9b-keep-token" for row in kept_rows)

        reader = target_env.session(target_env.register(label="f9b-ledger-reader"))
        assert kept.entry.revision_id in _search_revision_ids(target_env.service, reader, "f9b-keep-token")
        assert deleted.entry.revision_id not in _search_revision_ids(
            target_env.service, reader, "f9b-forget-token"
        )

        target_env.service.index_rebuild()
        assert _identifier_rows(conn, revision_id=kept.entry.revision_id) == kept_rows
        assert _identifier_rows(conn, revision_id=deleted.entry.revision_id) == []
        assert deleted.entry.revision_id not in _search_revision_ids(
            target_env.service, reader, "f9b-forget-token"
        )
    finally:
        source_env.service.close()
        target_env.service.close()


def test_backup_restore_preserves_identifiers_and_deletion_ledger_safety(tmp_path: Path) -> None:
    env = build_env(tmp_path / "f9b-restore-live")
    restored_service: KnowledgeService | None = None
    try:
        kept = env.service.memory_add(
            kind="observation",
            namespace="shared",
            text="Restore keeps f9b-restore-keep",
            title="Restore keep f9b-restore-keep",
        )
        forgotten = env.service.memory_add(
            kind="observation",
            namespace="shared",
            text="Restore forgets f9b-restore-forget",
            title="Restore forget f9b-restore-forget",
        )
        snapshot = Path(env.service.backup_create()["path"])
        env.service.memory_forget(forgotten.entry.entry_id)
        destination = tmp_path / "f9b-restored"
        result = env.service.backup_restore(snapshot, destination)
        assert result["restored"] is True

        restored_service, restored_db = _restored_service(env, destination)
        registration = restored_service.register(mode="root", label="f9b-restored-reader", source="test")
        reader = restored_service.authenticate(registration.session_token)
        with pytest.raises(ServiceError) as excinfo:
            restored_service.get_entry(reader, forgotten.entry.entry_id)
        assert excinfo.value.code is ErrorCode.NOT_FOUND
        assert forgotten.entry.revision_id not in _search_revision_ids(
            restored_service, reader, "f9b-restore-forget"
        )
        assert kept.entry.revision_id in _search_revision_ids(restored_service, reader, "f9b-restore-keep")

        kept_rows = _identifier_rows(restored_db.connect(), revision_id=kept.entry.revision_id)
        assert any(row[0] == "f9b-restore-keep" for row in kept_rows)
        restored_service.index_rebuild()
        assert _identifier_rows(restored_db.connect(), revision_id=kept.entry.revision_id) == kept_rows
        assert _identifier_rows(restored_db.connect(), revision_id=forgotten.entry.revision_id) == []
        assert kept.entry.revision_id in _search_revision_ids(restored_service, reader, "f9b-restore-keep")
        assert forgotten.entry.revision_id not in _search_revision_ids(
            restored_service, reader, "f9b-restore-forget"
        )
        before = _identifier_rows(restored_db.connect())
        restored_service.index_rebuild()
        assert _identifier_rows(restored_db.connect()) == before
    finally:
        if restored_service is not None:
            restored_service.close()
        env.service.close()


def test_stats_forced_flush_failure_is_observable_without_secret_leak(
    env: ServiceEnv, caplog: pytest.LogCaptureFixture
) -> None:
    registration = env.register(label="f9b-stats-reader")
    session = env.session(registration)
    secret_query = "f9b-secret-query-token"
    env.service.search(
        session,
        SearchRequest(query=secret_query, filters=SearchFilters(namespace="shared")),
    )
    assert env.service._telemetry.pending_events >= 1

    blocker = sqlite3.connect(str(env.config.storage.database), timeout=0, isolation_level=None)
    try:
        blocker.execute("PRAGMA busy_timeout=0")
        blocker.execute("BEGIN IMMEDIATE")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="knowlage_mcp.service"):
            stats = env.service.memory_stats(days=30, namespaces=["shared"])
        assert isinstance(stats, dict) and "metrics" in stats
        messages = [record.getMessage() for record in caplog.records]
        assert any("telemetry flush before statistics failed" in message for message in messages)
        assert all(secret_query not in message for message in messages)
        assert env.service._telemetry.pending_events >= 1
        assert env.service._telemetry.flush_failures >= 1
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="knowlage_mcp.service"):
        env.service.memory_stats(days=30, namespaces=["shared"])
    assert env.service._telemetry.pending_events == 0
    assert not any(
        "telemetry flush before statistics failed" in record.getMessage() for record in caplog.records
    )
