# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""F10 regression tests: v1 ledger imports, verified removals, filters, workers."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from datetime import timedelta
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
    Kind,
    ServiceError,
)
from knowlage_mcp.transfer import sync_revision_identifiers
from knowlage_mcp.workers import manual_tick


def _write_ledger(path: Path, rows: list[tuple[str, str]]) -> None:
    deleted_at = iso(utcnow())
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "object_type": object_type,
                    "object_id": object_id,
                    "deleted_at": deleted_at,
                    "reason": "forget",
                }
            )
            for object_type, object_id in rows
        )
        + "\n",
        encoding="utf-8",
    )


def _identifier_count(env: ServiceEnv, *, entry_id: str | None = None, revision_id: str | None = None) -> int:
    conn = env.db.connect()
    if entry_id is not None:
        return int(
            conn.execute("SELECT COUNT(*) FROM entry_identifiers WHERE entry_id = ?", (entry_id,)).fetchone()[
                0
            ]
        )
    assert revision_id is not None
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM entry_identifiers WHERE revision_id = ?", (revision_id,)
        ).fetchone()[0]
    )


def test_legacy_v1_import_after_forget_does_not_resurrect_or_index(env: ServiceEnv, tmp_path: Path) -> None:
    entry = env.service.memory_add(
        kind="observation",
        namespace="shared",
        text="F10V1FORGET token claim",
        title="F10V1FORGET token claim",
    )
    entry_id = entry.entry.entry_id
    revision_id = entry.entry.revision_id
    export_path = tmp_path / "f10-v1-forget.jsonl"
    env.service.export_jsonl("shared", export_path)
    env.service.memory_forget(entry_id)

    result = env.service.import_jsonl(export_path)
    assert result["created_entries"] == 0
    assert result["created_revisions"] == 0
    assert result["skipped_deleted"] >= 1
    conn = env.db.connect()
    assert conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (entry_id,)).fetchone() is None
    assert (
        conn.execute("SELECT 1 FROM entry_revisions WHERE revision_id = ?", (revision_id,)).fetchone() is None
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM sources WHERE revision_id = ?", (revision_id,)).fetchone()[0] == 0
    )
    assert conn.execute("SELECT COUNT(*) FROM entry_fts WHERE entry_id = ?", (entry_id,)).fetchone()[0] == 0
    assert _identifier_count(env, entry_id=entry_id) == 0
    assert _identifier_count(env, revision_id=revision_id) == 0


def test_legacy_v1_import_with_supplied_ledger_skips_deleted_objects(tmp_path: Path) -> None:
    source = build_env(tmp_path / "f10-v1-ledger-source")
    try:
        kept = source.service.memory_add(
            kind="observation", namespace="shared", text="F10V1KEEP retained claim", title="keep"
        )
        deleted = source.service.memory_add(
            kind="observation", namespace="shared", text="F10V1DELETE removed claim", title="delete"
        )
        export_path = tmp_path / "f10-v1-ledger.jsonl"
        source.service.export_jsonl("shared", export_path)
        ledger_path = tmp_path / "f10-v1-ledger-ledger.jsonl"
        _write_ledger(
            ledger_path,
            [
                ("entry", deleted.entry.entry_id),
                ("revision", deleted.entry.revision_id),
            ],
        )
    finally:
        source.service.close()

    target = build_env(tmp_path / "f10-v1-ledger-target")
    try:
        result = target.service.import_jsonl(export_path, extra_ledger=ledger_path)
        assert result["created_entries"] == 1
        assert result["created_revisions"] == 1
        assert result["skipped_deleted"] >= 1
        conn = target.db.connect()
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (kept.entry.entry_id,)).fetchone()
            is not None
        )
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
        assert _identifier_count(target, entry_id=deleted.entry.entry_id) == 0
        assert _identifier_count(target, revision_id=deleted.entry.revision_id) == 0
        assert _identifier_count(target, revision_id=kept.entry.revision_id) > 0
    finally:
        target.service.close()


def test_admin_dispatch_schema_version_1_applies_supplied_ledger(tmp_path: Path) -> None:
    source = build_env(tmp_path / "f10-admin-v1-source")
    try:
        kept = source.service.memory_add(
            kind="observation", namespace="shared", text="F10ADMINV1 keep claim", title="keep"
        )
        deleted = source.service.memory_add(
            kind="observation", namespace="shared", text="F10ADMINV1 delete claim", title="delete"
        )
        export_path = tmp_path / "f10-admin-v1.jsonl"
        source.service.export_jsonl("shared", export_path)
        ledger_path = tmp_path / "f10-admin-v1-ledger.jsonl"
        _write_ledger(ledger_path, [("entry", deleted.entry.entry_id)])
    finally:
        source.service.close()

    target = build_env(tmp_path / "f10-admin-v1-target")
    try:
        result = target.service.admin_dispatch(
            "import",
            {
                "path": str(export_path),
                "schema_version": 1,
                "ledger": str(ledger_path),
            },
        )
        assert result["created_entries"] == 1
        assert result["created_revisions"] == 1
        assert result["skipped_deleted"] >= 1
        conn = target.db.connect()
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (kept.entry.entry_id,)).fetchone()
            is not None
        )
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (deleted.entry.entry_id,)).fetchone()
            is None
        )
        assert _identifier_count(target, entry_id=deleted.entry.entry_id) == 0
        assert _identifier_count(target, revision_id=deleted.entry.revision_id) == 0
    finally:
        target.service.close()


def _capture_candidate(env: ServiceEnv, *, claim: str, key: str) -> tuple[str, str]:
    writer = env.session(env.register(label=f"writer-{key}"))
    result = env.service.knowledge.capture_checkpoint(
        writer,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key=key,
            items=(CheckpointItem(entry=EntryPayload(kind=Kind.OBSERVATION, title=claim[:64], claim=claim)),),
        ),
    )
    item = result.items[0]
    return item.entry_id, item.revision_id


def test_changes_since_verified_removal_excludes_never_published_candidate(tmp_path: Path) -> None:
    source = build_env(tmp_path / "f10-candidate-source")
    try:
        entry = source.service.memory_add(
            kind="observation",
            namespace="shared",
            text="F10CANDIDATE source_checked claim",
            title="F10CANDIDATE source_checked claim",
        )
        entry_id = entry.entry.entry_id
        revision_id = entry.entry.revision_id
        export_path = tmp_path / "f10-candidate-export.jsonl"
        source.service.export_jsonl_v2("shared", export_path)
    finally:
        source.service.close()

    records = [
        json.loads(line) for line in export_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    for record in records:
        if record.get("type") != "entry":
            continue
        for revision in record.get("revisions", []):
            if revision.get("revision_id") == revision_id:
                revision["lifecycle"] = "candidate"
                revision["evidence_class"] = "source_checked"
    modified = tmp_path / "f10-candidate-modified.jsonl"
    modified.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")

    target = build_env(tmp_path / "f10-candidate-target")
    try:
        target.service.import_jsonl_v2(modified)
        conn = target.db.connect()
        row = conn.execute(
            "SELECT lifecycle, evidence_class FROM entry_revisions WHERE revision_id = ?",
            (revision_id,),
        ).fetchone()
        assert row is not None
        assert row["lifecycle"] == "candidate"
        assert row["evidence_class"] == "source_checked"

        reader = target.session(target.register(label="f10-candidate-reader"))
        verified_watermark = target.service.knowledge.issue_watermark(
            reader,
            namespaces=["shared"],
            filter_spec={"kind": "context", "mode": "verified", "scope": {}},
        )
        plain_watermark = target.service.knowledge.issue_watermark(reader, namespaces=["shared"])
        target.service.memory_retract(entry_id, "never published")

        verified = target.service.knowledge.changes_since(reader, verified_watermark)
        serialized = json.dumps(verified.model_dump(mode="json"), ensure_ascii=False)
        assert all(event.revision_id != revision_id for event in verified.events)
        assert all(event.entry_id != entry_id for event in verified.events)
        assert revision_id not in serialized
        assert entry_id not in serialized

        plain = target.service.knowledge.changes_since(reader, plain_watermark)
        assert any(
            event.revision_id == revision_id and event.entry_id == entry_id and event.action == "removed"
            for event in plain.events
        )
    finally:
        target.service.close()


def test_changes_since_verified_removal_keeps_published_then_removed(env: ServiceEnv) -> None:
    direct = env.service.memory_add(
        kind="observation", namespace="shared", text="F10VERIFIED direct published", title="direct"
    )
    reviewed_entry_id, reviewed_revision_id = _capture_candidate(
        env, claim="F10VERIFIED reviewed published", key="f10-reviewed"
    )
    publish_with_mentor(env, reviewed_entry_id, reviewed_revision_id)

    reader = env.session(env.register(label="f10-published-reader"))
    watermark = env.service.knowledge.issue_watermark(
        reader,
        namespaces=["shared"],
        filter_spec={"kind": "context", "mode": "verified", "scope": {}},
    )
    env.service.memory_retract(direct.entry.entry_id, "retracted")
    env.service.memory_retract(reviewed_entry_id, "retracted")

    page = env.service.knowledge.changes_since(reader, watermark)
    removed = {
        event.revision_id
        for event in page.events
        if event.action == "removed" and event.entry_id in {direct.entry.entry_id, reviewed_entry_id}
    }
    assert removed == {direct.entry.revision_id, reviewed_revision_id}


@pytest.mark.parametrize(
    "filter_json",
    [
        "{not-json",
        "[]",
        '"text"',
        json.dumps({"namespaces": ["shared"], "filter": "not-a-dict"}),
        json.dumps({"namespaces": ["shared"], "filter": []}),
        json.dumps({"namespaces": "shared", "filter": {}}),
    ],
)
def test_changes_since_rejects_corrupt_or_nondict_filter_json(env: ServiceEnv, filter_json: str) -> None:
    reader = env.session(env.register(label="f10-filter-reader"))
    knowledge = env.service.knowledge
    watermark = knowledge.issue_watermark(reader, namespaces=["shared"])
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE change_cursors SET filter_json = ? WHERE cursor_hash = ?",
            (
                filter_json,
                hashlib.sha256(watermark.encode("utf-8")).hexdigest(),
            ),
        )
    with pytest.raises(ServiceError) as excinfo:
        knowledge.changes_since(reader, watermark)
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART


def test_worker_tick_survives_finalize_orphan_upload_lock_error(
    env: ServiceEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    evidence_root = Path(env.evidence.root)
    orphan_dir = evidence_root / "aa" / "bb"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan = orphan_dir / ("dd" * 32)
    orphan.write_text("orphan body", encoding="utf-8")
    old_time = time.time() - 7200
    os.utime(orphan, (old_time, old_time))

    original = env.service.evidence.finalize_orphaned_uploads
    calls = {"count": 0}

    def flaky_finalize(plan: Any, now: Any, *, grace_seconds: int = 3600) -> int:
        calls["count"] += 1
        if calls["count"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(plan, now, grace_seconds=grace_seconds)

    monkeypatch.setattr(env.service.evidence, "finalize_orphaned_uploads", flaky_finalize)
    later = utcnow() + timedelta(seconds=60)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="knowlage_mcp.workers"):
        first = manual_tick(env.config, env.service, now=later)
    assert first["errors"] >= 1
    assert orphan.exists()
    assert any("orphan evidence cleanup deferred" in record.getMessage() for record in caplog.records)

    second = manual_tick(env.config, env.service, now=later)
    assert second["errors"] == 0
    assert second["orphan_evidence_deleted"] >= 1
    assert not orphan.exists()


def test_sync_revision_identifiers_propagates_non_missing_table_errors() -> None:
    class _LockedConnection:
        def executemany(self, _sql: str, _rows: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

    class _MissingTableConnection:
        def executemany(self, _sql: str, _rows: Any) -> None:
            raise sqlite3.OperationalError("no such table: entry_identifiers")

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        sync_revision_identifiers(
            _LockedConnection(),  # type: ignore[arg-type]
            entry_id="ent_f10",
            revision_id="rev_f10",
            title="SimdPtr::shift",
            claim="SimdPtr::shift",
            conditions=None,
        )
    sync_revision_identifiers(
        _MissingTableConnection(),  # type: ignore[arg-type]
        entry_id="ent_f10",
        revision_id="rev_f10",
        title="SimdPtr::shift",
        claim="SimdPtr::shift",
        conditions=None,
    )
