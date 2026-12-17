# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase F JSONL schema v2 export/import, exclusions, rebuilds and safety."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env, publish_with_mentor
from knowlage_mcp.db import iso, utcnow
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    EvidenceRef,
    FeedbackCategory,
    Kind,
    RecordFeedbackRequest,
    SaveTaskNoteRequest,
    Scope,
    ScopeDimension,
    ServiceError,
    SourceRef,
)
from knowlage_mcp.ops import rebuild_topic_summary
from knowlage_mcp.stats import record_counter
from knowlage_mcp.transfer import (
    MAX_IMPORT_BYTES,
    SCHEMA_VERSION,
    export_jsonl_v2,
    import_jsonl_v2,
)


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_export_v2_excludes_private_and_derived_state_and_import_rebuilds(
    env: ServiceEnv, tmp_path: Path
) -> None:
    writer = env.register(label="writer")
    writer_session = env.session(writer)
    voter = env.register(label="voter")
    voter_session = env.session(voter)
    evidence = env.evidence.put(b"transfer evidence payload", "text/plain")
    captured = env.service.knowledge.capture_checkpoint(
        writer_session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="transfer-key",
            items=(
                CheckpointItem(
                    entry=EntryPayload(
                        kind=Kind.OBSERVATION,
                        title="Transfer policy title",
                        claim="Transfer policy claim body unique",
                        conditions="release build",
                        expected_result="expected value",
                        limitations="one host",
                        tags=("transfer",),
                        scope=Scope(repository="example/repo"),
                        sources=(SourceRef(kind="test", role="supporting", detail="transfer source detail"),),
                        evidence=(
                            EvidenceRef(
                                evidence_id=evidence.evidence_id,
                                sha256=evidence.sha256,
                                size_bytes=evidence.size_bytes,
                                media_type=evidence.media_type,
                            ),
                        ),
                    ),
                    importance=4,
                    applies_all=(ScopeDimension.BACKEND,),
                    topics=("project/transfer",),
                ),
            ),
        ),
    )
    entry_id = captured.items[0].entry_id
    revision_id = captured.items[0].revision_id
    publish_with_mentor(env, entry_id, revision_id)
    env.service.knowledge.record_feedback(
        voter_session,
        RecordFeedbackRequest(
            revision_id=revision_id,
            feedback=FeedbackCategory.HELPFUL,
            reason="useful",
        ),
    )
    env.service.knowledge.save_task_note(
        writer_session,
        SaveTaskNoteRequest(namespace="shared", text="TRANSNOTE private handoff text"),
    )
    with env.db.transaction() as conn:
        record_counter(
            conn,
            namespace="shared",
            operation="read",
            status="ok",
            task_label="TRANSCOUNTERTASK",
            bytes_len=1000,
            at=utcnow(),
        )
        rebuild_topic_summary(
            conn,
            topic_id=env.db.connect()
            .execute("SELECT topic_id FROM topics WHERE slug = 'project/transfer'")
            .fetchone()["topic_id"],
            namespace="shared",
            now=utcnow(),
        )
    archived_entry = env.service.memory_add(
        kind="observation", namespace="shared", text="ARCHIVEDTRANSFER archived claim", title="archived"
    )
    env.service.memory_retract(archived_entry.entry.entry_id, "superseded by policy")
    env.service.namespace_create("team", "shared")
    export_path = tmp_path / "export-v2.jsonl"
    exported = export_jsonl_v2(env.db, namespace=None, path=export_path)
    assert exported["schema_version"] == SCHEMA_VERSION == 2
    assert os.stat(export_path).st_mode & 0o777 == 0o600
    records = _records(export_path)
    assert records[0]["type"] == "header"
    assert records[0]["schema_version"] == 2
    text = export_path.read_text(encoding="utf-8")
    assert "TRANSNOTE" not in text
    assert "TRANSCOUNTERTASK" not in text
    assert "task_notes" in exported["excluded"]
    assert "counters" in exported["excluded"]
    assert "change_events" in exported["excluded"]
    entry_records = {record["entry_id"]: record for record in records if record["type"] == "entry"}
    assert entry_id in entry_records
    transfer_revision = next(
        revision
        for revision in entry_records[entry_id]["revisions"]
        if revision["revision_id"] == revision_id
    )
    assert transfer_revision["lifecycle"] == "published"
    assert transfer_revision["evidence_class"] == "source_checked"
    assert transfer_revision["policy"]["importance"] == 4
    assert transfer_revision["policy"]["scope_mode"] == "explicit"
    assert transfer_revision["policy"]["semantic_hash"]
    assert transfer_revision["topics"] == ["project/transfer"]
    assert transfer_revision["evidence"][0]["sha256"] == evidence.sha256
    assert transfer_revision["feedback"][0]["category"] == "helpful"
    assert "task_binding" not in transfer_revision["feedback"][0]
    archived_revision = next(
        revision
        for revision in entry_records[archived_entry.entry.entry_id]["revisions"]
        if revision["revision_id"] == archived_entry.entry.revision_id
    )
    assert archived_revision["lifecycle"] == "archived"

    # Dry run does not modify the destination.
    dry_env = build_env(tmp_path / "dry")
    try:
        dry = import_jsonl_v2(dry_env.db, export_path, dry_run=True, config=dry_env.config)
        assert dry["dry_run"] is True
        assert dry["created_revisions"] >= 2
        assert dry_env.db.connect().execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 0
    finally:
        dry_env.service.close()

    # Import into a fresh database with the evidence tree copied across.
    restored_env = build_env(tmp_path / "imported")
    try:
        if Path(env.evidence.root).exists():
            shutil.copytree(env.evidence.root, restored_env.evidence.root, dirs_exist_ok=True)
        imported = import_jsonl_v2(
            restored_env.db,
            export_path,
            config=restored_env.config,
            evidence_root=restored_env.evidence.root,
        )
        assert imported["created_entries"] == 2
        assert imported["created_revisions"] == 2
        assert imported["namespaces_created"] >= 1
        assert imported["topics"] >= 1
        assert imported["summaries_rebuilt"] >= 1
        assert imported["feedback"] == 1
        assert imported["evidence"] == 1
        conn = restored_env.db.connect()
        restored_policy = conn.execute(
            "SELECT applicability, importance, scope_mode, semantic_hash FROM revision_policy "
            "WHERE revision_id = ?",
            (revision_id,),
        ).fetchone()
        assert restored_policy["importance"] == 4
        assert restored_policy["scope_mode"] == "explicit"
        assert restored_policy["semantic_hash"] == transfer_revision["policy"]["semantic_hash"]
        assert json.loads(restored_policy["applicability"])["applies_all"] == ["backend"]
        restored_revision = conn.execute(
            "SELECT lifecycle, evidence_class, last_verified_at, content_hash, author_root_id "
            "FROM entry_revisions WHERE revision_id = ?",
            (revision_id,),
        ).fetchone()
        assert restored_revision["lifecycle"] == "published"
        assert restored_revision["evidence_class"] == "source_checked"
        assert restored_revision["last_verified_at"] is not None
        assert restored_revision["content_hash"] == transfer_revision["content_hash"]
        assert (
            conn.execute("SELECT COUNT(*) FROM entry_fts WHERE revision_id = ?", (revision_id,)).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM entry_fts WHERE revision_id = ?",
                (archived_entry.entry.revision_id,),
            ).fetchone()[0]
            == 0
        )
        restored_archived = conn.execute(
            "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?",
            (archived_entry.entry.revision_id,),
        ).fetchone()
        assert restored_archived["lifecycle"] == "archived"
        assert (
            conn.execute(
                "SELECT current_revision_id FROM entries WHERE entry_id = ?",
                (archived_entry.entry.entry_id,),
            ).fetchone()[0]
            is None
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM discovery WHERE revision_id = ?",
                (archived_entry.entry.revision_id,),
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)
            ).fetchone()[0]
            == revision_id
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM topics WHERE namespace = 'shared' AND slug = 'project/transfer'"
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM summary_lines WHERE status = 'current' AND statement LIKE "
                "'Transfer policy claim body%'"
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM sources WHERE revision_id = ?", (revision_id,)).fetchone()[0]
            >= 1
        )
        assert conn.execute("SELECT COUNT(*) FROM task_notes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM counters").fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM feedback WHERE revision_id = ?", (revision_id,)).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT storage_path FROM evidence_objects WHERE revision_id = ?", (revision_id,)
            ).fetchone()
            is not None
        )
        assert (
            conn.execute(
                "SELECT task_binding FROM feedback WHERE revision_id = ?", (revision_id,)
            ).fetchone()["task_binding"]
            != "o06-voter-task"
        )
        # Idempotent repeat import.
        again = import_jsonl_v2(
            restored_env.db,
            export_path,
            config=restored_env.config,
            evidence_root=restored_env.evidence.root,
        )
        assert again["created_entries"] == 0
        assert again["created_revisions"] == 0
        assert again["skipped"] >= 2
        assert (
            conn.execute("SELECT COUNT(*) FROM entry_fts WHERE revision_id = ?", (revision_id,)).fetchone()[0]
            == 1
        )
    finally:
        restored_env.service.close()


def test_import_respects_ledger_bounds_and_legacy_v1(
    env: ServiceEnv, repo_root: Path, tmp_path: Path
) -> None:
    kept = env.service.memory_add(
        kind="observation", namespace="shared", text="LEDGERIMPORT keep claim", title="keep"
    )
    deleted = env.service.memory_add(
        kind="observation", namespace="shared", text="LEDGERDELETE claim", title="delete"
    )
    export_path = tmp_path / "ledger-export.jsonl"
    export_jsonl_v2(env.db, namespace="shared", path=export_path)
    ledger_path = tmp_path / "ledger.jsonl"
    ledger_path.write_text(
        json.dumps(
            {
                "object_type": "entry",
                "object_id": deleted.entry.entry_id,
                "deleted_at": iso(utcnow()),
                "reason": "forget",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    imported_env = build_env(tmp_path / "ledger-import")
    try:
        result = import_jsonl_v2(
            imported_env.db,
            export_path,
            config=imported_env.config,
            extra_ledger=ledger_path,
        )
        assert result["skipped_deleted"] >= 1
        conn = imported_env.db.connect()
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (kept.entry.entry_id,)).fetchone()
            is not None
        )
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (deleted.entry.entry_id,)).fetchone()
            is None
        )
    finally:
        imported_env.service.close()

    oversized = tmp_path / "oversized.jsonl"
    oversized.touch()
    os.truncate(oversized, MAX_IMPORT_BYTES + 1)
    with pytest.raises(ServiceError) as excinfo:
        import_jsonl_v2(env.db, oversized)
    assert excinfo.value.code is ErrorCode.BUDGET_EXCEEDED

    bad = tmp_path / "bad.jsonl"
    bad.write_text("not json\n", encoding="utf-8")
    with pytest.raises(ServiceError) as excinfo:
        import_jsonl_v2(env.db, bad)
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    wrong_header = tmp_path / "wrong-header.jsonl"
    wrong_header.write_text(json.dumps({"type": "header", "schema_version": 99}) + "\n", encoding="utf-8")
    with pytest.raises(ServiceError) as excinfo:
        import_jsonl_v2(env.db, wrong_header)
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT

    legacy_env = build_env(tmp_path / "legacy-import")
    try:
        legacy = import_jsonl_v2(
            legacy_env.db,
            repo_root / "tests" / "fixtures" / "export_v1.jsonl",
            config=legacy_env.config,
        )
        assert legacy["schema_version"] == 1
        assert legacy["created_revisions"] == 1
        conn = legacy_env.db.connect()
        row = conn.execute(
            "SELECT lifecycle, evidence_class FROM entry_revisions WHERE revision_id = ?",
            ("rev_fixture0000000000000001",),
        ).fetchone()
        assert row["lifecycle"] == "candidate"
        assert row["evidence_class"] == "unverified"
        assert (
            conn.execute(
                "SELECT current_revision_id FROM entries WHERE entry_id = ?",
                ("ent_fixture0000000000000001",),
            ).fetchone()[0]
            == "rev_fixture0000000000000001"
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM entry_fts WHERE revision_id = ?",
                ("rev_fixture0000000000000001",),
            ).fetchone()[0]
            == 1
        )
    finally:
        legacy_env.service.close()
