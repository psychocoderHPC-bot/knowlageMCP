# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase F backup manifest v2, failure handling, ledger restore and invalidation."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env, publish_with_mentor
from knowlage_mcp import backup as backup_module
from knowlage_mcp.backup import BackupManager, create_pre_upgrade_backup, read_deletion_ledger
from knowlage_mcp.db import Database, iso, utcnow
from knowlage_mcp.knowledge import link_revision_topics
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    EvidenceRef,
    FeedbackCategory,
    Kind,
    RecordFeedbackRequest,
    Scope,
    ServiceError,
)
from knowlage_mcp.ops import rebuild_topic_summary


def _item(
    claim: str,
    *,
    title: str = "finding",
    evidence: tuple[EvidenceRef, ...] = (),
    topics: tuple[str, ...] = (),
) -> CheckpointItem:
    return CheckpointItem(
        entry=EntryPayload(
            kind=Kind.OBSERVATION,
            title=title,
            claim=claim,
            scope=Scope(repository="example/repo"),
            evidence=evidence,
        ),
        topics=topics,
    )


def _restored_service(env: ServiceEnv, destination: Path) -> tuple[Any, Any, Any]:
    from knowlage_mcp.evidence import EvidenceStore
    from knowlage_mcp.service import KnowledgeService

    restored_config = env.config.model_copy(deep=True)
    restored_config.storage.database = destination / "knowledge.sqlite3"
    restored_config.storage.evidence_dir = destination / "evidence"
    restored_config.storage.backup_dir = destination / "backups"
    from knowlage_mcp.config import resolve_paths

    restored_config = resolve_paths(restored_config)
    restored_db = Database(restored_config.storage.database)
    restored_evidence = EvidenceStore(
        restored_config.storage.evidence_dir,
        quota_bytes=restored_config.storage.evidence_quota_bytes,
        max_object_bytes=restored_config.limits.evidence_object_bytes,
    )
    restored_service = KnowledgeService(
        restored_config,
        restored_db,
        restored_evidence,
        clock=env.clock,
        monotonic=env.monotonic,
    )
    return restored_service, restored_db, restored_evidence


def test_backup_manifest_v2_roundtrip_and_corrupt_restore(env: ServiceEnv, tmp_path: Path) -> None:
    registration = env.register(label="writer")
    session = env.session(registration)
    evidence = env.evidence.put(b"backup evidence output token 42", "text/plain")
    captured = env.service.knowledge.capture_checkpoint(
        session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="backup-key-1",
            items=(
                _item(
                    "backup claim body token 42",
                    title="backup claim",
                    evidence=(
                        EvidenceRef(
                            evidence_id=evidence.evidence_id,
                            sha256=evidence.sha256,
                            size_bytes=evidence.size_bytes,
                            media_type=evidence.media_type,
                        ),
                    ),
                ),
            ),
        ),
    )
    assert captured.items
    result = env.service.backup_create()
    snapshot = Path(result["path"])
    assert snapshot.is_dir()
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 2
    assert manifest["schema_version"] == env.db.schema_version()
    assert manifest["protocol_version"]
    assert manifest["app_version"]
    assert manifest["db_epoch"]
    assert "grant_generation" in manifest
    assert manifest["database"]["sha256"] == manifest["database_sha256"]
    assert manifest["evidence"][0]["sha256"]
    assert manifest["deletion_ledger"] == []
    verified = env.service.backup_verify(snapshot)
    assert verified["ok"] is True
    assert verified["checks"]["manifest_valid"] is True
    assert verified["checks"]["database_sha256"] is True
    assert verified["checks"]["evidence"] is True
    assert verified["checks"]["ledger"] is True

    # Corrupt snapshot fails verification and restore without touching the running DB.
    (snapshot / "knowledge.sqlite3").write_bytes(b"truncated database")
    corrupt = env.service.backup_verify(snapshot)
    assert corrupt["ok"] is False
    assert corrupt["errors"]
    destination = tmp_path / "restore-corrupt"
    with pytest.raises(ServiceError) as excinfo:
        env.service.backup_restore(snapshot, destination)
    assert excinfo.value.code in {ErrorCode.INVALID_ARGUMENT, ErrorCode.CONFLICT}
    assert "backup claim body token 42" not in excinfo.value.message
    assert not destination.exists() or not any(destination.iterdir())
    assert env.db.integrity_check() == "ok"


def test_backup_failure_is_structured_and_cleans_temporary(
    env: ServiceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.evidence.put(b"failure evidence body", "text/plain")
    env.service.memory_add(kind="observation", namespace="shared", text="failure sentinel claim", title="f")

    def no_space(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(backup_module.shutil, "copy2", no_space)
        with pytest.raises(ServiceError) as excinfo:
            env.service.backup_create()
    assert excinfo.value.code in {ErrorCode.STORAGE_FULL, ErrorCode.BACKEND_UNAVAILABLE}
    assert "failure sentinel claim" not in excinfo.value.message
    backup_dir = Path(env.config.storage.backup_dir)
    assert not [path for path in backup_dir.iterdir() if path.name.startswith(".snapshot-")]


def test_restore_applies_merged_ledger_invalidates_state_and_preserves_kept(
    env: ServiceEnv, tmp_path: Path
) -> None:
    keep = env.service.memory_add(
        kind="observation", namespace="shared", text="RESTOREKEEP retained content", title="keep"
    )
    keep_entry_id = keep.entry.entry_id
    extra_deleted = env.service.memory_add(
        kind="observation",
        namespace="shared",
        text="EXTRADELETED should be removed by extra ledger",
        title="extra deleted",
    )
    extra_deleted_entry_id = extra_deleted.entry.entry_id
    writer = env.register(label="writer")
    reader = env.register(label="reader")
    writer_session = env.session(writer)
    reader_session = env.session(reader)
    evidence = env.evidence.put(b"FORGETTOKEN evidence body must disappear", "text/plain")
    forgotten_item = _item(
        "FORGETTOKEN forgotten content must stay deleted",
        title="forgotten",
        evidence=(
            EvidenceRef(
                evidence_id=evidence.evidence_id,
                sha256=evidence.sha256,
                size_bytes=evidence.size_bytes,
                media_type=evidence.media_type,
            ),
        ),
    )
    captured = env.service.knowledge.capture_checkpoint(
        writer_session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="restore-capture-key",
            items=(forgotten_item,),
        ),
    )
    forgotten_revision = captured.items[0].revision_id
    forgotten_entry = captured.items[0].entry_id
    publish_with_mentor(env, forgotten_entry, forgotten_revision)
    with env.db.transaction() as conn:
        link_revision_topics(
            conn,
            revision_id=forgotten_revision,
            namespace="shared",
            topics=["project/restore"],
            at=env.clock_datetime() if hasattr(env, "clock_datetime") else utcnow(),
        )
        topic_row = conn.execute(
            "SELECT topic_id FROM topics WHERE namespace = 'shared' AND slug = 'project/restore'"
        ).fetchone()
        assert topic_row is not None
        rebuild_topic_summary(
            conn,
            topic_id=str(topic_row["topic_id"]),
            namespace="shared",
            now=utcnow(),
        )
    voter = env.register(label="voter")
    voter_session = env.session(voter)
    env.service.knowledge.record_feedback(
        voter_session,
        RecordFeedbackRequest(
            revision_id=forgotten_revision,
            feedback=FeedbackCategory.HELPFUL,
            reason="useful",
        ),
    )
    baseline = env.service.knowledge.issue_watermark(reader_session)
    # A lease that must be released by restore.
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE review_jobs SET state = 'leased', lease_owner = ?, lease_id = 'l1', "
            "lease_expires_at = '2099-01-01T00:00:00.000000Z' WHERE revision_id = ?",
            (reader.session_id, forgotten_revision),
        )
    snapshot_result = env.service.backup_create()
    snapshot = Path(snapshot_result["path"])
    assert env.service.backup_verify(snapshot)["ok"] is True

    forgotten = env.service.memory_forget(forgotten_entry)
    assert forgotten["forgotten"] is True
    extra_ledger = tmp_path / "extra-ledger.jsonl"
    extra_ledger.write_text(
        json.dumps(
            {
                "object_type": "entry",
                "object_id": extra_deleted_entry_id,
                "deleted_at": iso(utcnow()),
                "reason": "forget",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    bad_ledger = tmp_path / "bad-ledger.jsonl"
    bad_ledger.write_text("not json\n", encoding="utf-8")
    with pytest.raises(ServiceError) as bad:
        env.service.backup.restore(snapshot, tmp_path / "bad-restore", extra_ledger=bad_ledger)
    assert bad.value.code is ErrorCode.INVALID_ARGUMENT
    assert not (tmp_path / "bad-restore").exists()

    destination = tmp_path / "restored"
    restored = env.service.backup.restore(snapshot, destination, extra_ledger=extra_ledger)
    assert restored["restored"] is True
    assert Path(restored["destination"]).is_dir()
    assert restored["ledger_reapplied"]["entries"] >= 2
    assert restored["ledger_reapplied"]["revisions"] >= 1
    assert restored["ledger_reapplied"]["evidence"] >= 1
    assert restored["sessions_revoked"] >= 1
    assert restored["cursors_cleared"] >= 1
    assert isinstance(restored["db_epoch"], str) and restored["db_epoch"]
    assert restored["grant_generation"] >= 1
    assert restored["manifest_version"] == 2

    restored_service, restored_db, _ = _restored_service(env, destination)
    try:
        assert restored_db.integrity_check() == "ok"
        assert restored_db.connect().execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(ServiceError) as old_session:
            restored_service.authenticate(reader.session_token)
        assert old_session.value.code in {ErrorCode.SESSION_EXPIRED, ErrorCode.AUTH_REQUIRED}
        with pytest.raises(ServiceError) as old_writer:
            restored_service.authenticate(writer.session_token)
        assert old_writer.value.code in {ErrorCode.SESSION_EXPIRED, ErrorCode.AUTH_REQUIRED}
        restored_conn = restored_db.connect()
        assert (
            restored_conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (forgotten_entry,)).fetchone()
            is None
        )
        assert (
            restored_conn.execute(
                "SELECT 1 FROM entry_revisions WHERE revision_id = ?", (forgotten_revision,)
            ).fetchone()
            is None
        )
        assert (
            restored_conn.execute(
                "SELECT 1 FROM entries WHERE entry_id = ?", (extra_deleted_entry_id,)
            ).fetchone()
            is None
        )
        assert (
            restored_conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (keep_entry_id,)).fetchone()
            is not None
        )
        assert (
            restored_conn.execute("SELECT COUNT(*) FROM review_jobs WHERE state = 'leased'").fetchone()[0]
            == 0
        )
        joined_chunks: list[str] = []
        for table in (
            "entries",
            "entry_revisions",
            "sources",
            "evidence_objects",
            "entry_fts",
            "discovery",
            "summary_lines",
            "summary_sources",
            "change_events",
            "feedback",
            "idempotency_records",
            "revision_policy",
            "outbox",
        ):
            try:
                rows = restored_conn.execute(f'SELECT * FROM "{table}"').fetchall()
            except sqlite3.DatabaseError:
                continue
            joined_chunks.append(json.dumps([dict(row) for row in rows], default=str))
        joined = "\n".join(joined_chunks)
        assert "FORGETTOKEN" not in joined
        assert "EXTRADELETED" not in joined
        ledger_blob = json.dumps(
            [dict(row) for row in restored_conn.execute("SELECT * FROM deletion_ledger").fetchall()],
            default=str,
        )
        assert forgotten_entry in ledger_blob
        assert extra_deleted_entry_id in ledger_blob
        assert "FORGETTOKEN" not in ledger_blob
        evidence_blob = "\n".join(
            path.read_bytes().decode("utf-8", "replace")
            for path in (destination / "evidence").rglob("*")
            if path.is_file()
        )
        assert "FORGETTOKEN" not in evidence_blob

        fresh = restored_service.register(label="restored-reader")
        fresh_session = restored_service.authenticate(fresh.session_token)
        with pytest.raises(ServiceError) as cursor_error:
            restored_service.knowledge.changes_since(fresh_session, baseline)
        assert cursor_error.value.code is ErrorCode.CURSOR_RESTART
    finally:
        restored_service.close()


def test_restore_refuses_symlink_nonempty_and_running_db(env: ServiceEnv, tmp_path: Path) -> None:
    result = env.service.backup_create()
    snapshot = Path(result["path"])
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "file").write_text("x", encoding="utf-8")
    with pytest.raises(ServiceError) as excinfo:
        env.service.backup_restore(snapshot, nonempty)
    assert excinfo.value.code is ErrorCode.CONFLICT
    symlink = tmp_path / "link"
    symlink.symlink_to(tmp_path / "target", target_is_directory=True)
    with pytest.raises(ServiceError) as excinfo:
        env.service.backup_restore(snapshot, symlink)
    assert excinfo.value.code is ErrorCode.CONFLICT
    with pytest.raises(ServiceError) as excinfo:
        env.service.backup_restore(snapshot, Path(env.db.path).parent)
    assert excinfo.value.code is ErrorCode.CONFLICT
    assert env.db.integrity_check() == "ok"


def test_read_deletion_ledger_formats_and_pre_upgrade_backup(tmp_path: Path) -> None:
    jsonl = tmp_path / "ledger.jsonl"
    rows = [
        {"object_type": "entry", "object_id": "ent_1", "deleted_at": "2026-01-01T00:00:00Z"},
        {"object_type": "revision", "object_id": "rev_1", "deleted_at": "2026-01-01T00:00:00Z"},
    ]
    jsonl.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    assert read_deletion_ledger(jsonl) == [
        {
            "object_type": "entry",
            "object_id": "ent_1",
            "deleted_at": "2026-01-01T00:00:00Z",
            "reason": "",
        },
        {
            "object_type": "revision",
            "object_id": "rev_1",
            "deleted_at": "2026-01-01T00:00:00Z",
            "reason": "",
        },
    ]
    array = tmp_path / "ledger.json"
    array.write_text(json.dumps(rows), encoding="utf-8")
    assert len(read_deletion_ledger(array)) == 2
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert read_deletion_ledger(empty) == []
    with pytest.raises(ServiceError):
        read_deletion_ledger(tmp_path / "missing.jsonl")

    # A fresh database needs no pre-upgrade backup.
    env = build_env(tmp_path / "pre-upgrade-env")
    try:
        assert create_pre_upgrade_backup(env.config, env.db, env.evidence) is None
    finally:
        env.service.close()
    # An older schema version creates a consistent snapshot before migration.
    old_data = tmp_path / "old"
    old_data.mkdir()
    old_db = Database(old_data / "knowledge.sqlite3")
    conn = old_db.connect()
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (3, ?)",
        ("2026-01-01T00:00:00.000000Z",),
    )
    conn.commit()
    from knowlage_mcp.config import Config, StorageConfig, resolve_paths
    from knowlage_mcp.evidence import EvidenceStore

    config = resolve_paths(
        Config(
            storage=StorageConfig(
                database=old_data / "knowledge.sqlite3",
                evidence_dir=old_data / "evidence",
                backup_dir=old_data / "backups",
            )
        )
    )
    evidence_store = EvidenceStore(old_data / "evidence", quota_bytes=1024, max_object_bytes=1024)
    try:
        created = create_pre_upgrade_backup(config, old_db, evidence_store)
    finally:
        old_db.close()
    assert created is not None
    assert created["manifest_version"] == 2
    assert created["schema_version"] == 3
    manager = BackupManager(
        config,
        Database(old_data / "knowledge.sqlite3"),
        evidence_store,
        clock=lambda: 1700000000.0,
    )
    try:
        assert manager.verify(created["path"])["ok"] is True
    finally:
        manager.db.close()
