# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for the final integration follow-up fixes."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import ManualClock, ServiceEnv, build_env
from knowlage_mcp.config import Config, StorageConfig, resolve_paths
from knowlage_mcp.db import Database, iso, set_metadata, utcnow
from knowlage_mcp.evidence import PENDING_EVIDENCE_UNLINKS_KEY, EvidenceStore
from knowlage_mcp.migrations import MIGRATIONS
from knowlage_mcp.models import (
    ErrorCode,
    SearchFilters,
    SearchRequest,
    ServiceError,
)
from knowlage_mcp.retrieval import RetrievalManager
from knowlage_mcp.service import KnowledgeService


def _identifier_rows(
    conn: sqlite3.Connection, *, revision_id: str | None = None
) -> set[tuple[str, str, str, str]]:
    if revision_id is None:
        rows = conn.execute("SELECT token, revision_id, entry_id, field FROM entry_identifiers").fetchall()
    else:
        rows = conn.execute(
            "SELECT token, revision_id, entry_id, field FROM entry_identifiers WHERE revision_id = ?",
            (revision_id,),
        ).fetchall()
    return {(str(row[0]), str(row[1]), str(row[2]), str(row[3])) for row in rows}


def _expected_rows(
    revisions: list[tuple[str, str, str, str, str | None]],
) -> set[tuple[str, str, str, str]]:
    expected: set[tuple[str, str, str, str]] = set()
    for entry_id, revision_id, title, claim, conditions in revisions:
        tokens = RetrievalManager._identifier_field_tokens(title, claim, conditions)
        for token, field_name in tokens.items():
            expected.add((token, revision_id, entry_id, field_name))
    return expected


def _build_v3_database(path: Path) -> None:
    database = Database(path)
    try:
        conn = database.connect()
        for version, _description, script in MIGRATIONS:
            if version >= 4:
                break
            conn.executescript(script)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, iso(utcnow())),
            )
        now = "2026-01-05T10:00:00.000000Z"
        conn.execute(
            "INSERT INTO namespaces (name, kind, created_at) VALUES ('shared', 'shared', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO agents (agent_id, root_agent_id, enrollment_mode, created_at) "
            "VALUES ('agt_fixture', 'agt_fixture', 'self', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO grants (grant_id, agent_id, namespace, role, created_at) "
            "VALUES ('gnt_fixture', 'agt_fixture', 'shared', 'contributor', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, "
            "current_revision_id) VALUES ('ent_upgrade', 'shared', ?, 'agt_fixture', 'rev_upgrade')",
            (now,),
        )

        def add_revision(
            revision_id: str,
            *,
            lifecycle: str,
            prev: str | None,
            title: str,
            claim: str,
            conditions: str | None,
        ) -> None:
            conn.execute(
                """
                INSERT INTO entry_revisions
                    (revision_id, entry_id, prev_revision_id, kind, title, claim, conditions,
                     scope, observed_at, author_agent_id, author_root_id, source_role,
                     evidence_class, sensitivity, lifecycle, content_hash, created_at)
                VALUES (?, 'ent_upgrade', ?, 'observation', ?, ?, ?, '{}', ?, 'agt_fixture',
                        'agt_fixture', 'agent_interpretation', 'source_checked', 'normal', ?, ?, ?)
                """,
                (
                    revision_id,
                    prev,
                    title,
                    claim,
                    conditions,
                    now,
                    lifecycle,
                    f"hash-{revision_id}",
                    now,
                ),
            )

        add_revision(
            "rev_upgrade",
            lifecycle="published",
            prev=None,
            title="Upgrade SimdPtr::shift for Alpaka2",
            claim="hipStreamLegacy and sy-42 activate SimdPtr::shift",
            conditions="sm_90 on hipStreamLegacy",
        )
        add_revision(
            "rev_upgrade_old",
            lifecycle="superseded",
            prev=None,
            title="Old SimdPtr::shift note",
            claim="legacy_old_token only",
            conditions=None,
        )
    finally:
        database.close()


def test_v3_to_v4_upgrade_backfills_identifiers_for_search_and_rebuild(tmp_path: Path) -> None:
    path = tmp_path / "data" / "knowledge.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    _build_v3_database(path)
    expected = _expected_rows(
        [
            (
                "ent_upgrade",
                "rev_upgrade",
                "Upgrade SimdPtr::shift for Alpaka2",
                "hipStreamLegacy and sy-42 activate SimdPtr::shift",
                "sm_90 on hipStreamLegacy",
            ),
            (
                "ent_upgrade",
                "rev_upgrade_old",
                "Old SimdPtr::shift note",
                "legacy_old_token only",
                None,
            ),
        ]
    )
    assert ("simdptr::shift", "rev_upgrade", "ent_upgrade", "title") in expected
    assert ("hipstreamlegacy", "rev_upgrade", "ent_upgrade", "claim") in expected
    assert ("sm_90", "rev_upgrade", "ent_upgrade", "conditions") in expected

    database = Database(path)
    service: KnowledgeService | None = None
    try:
        assert database.migrate() == 4
        assert database.schema_version() == 4
        conn = database.connect()
        rows = _identifier_rows(conn)
        assert rows == expected
        assert ("legacy_old_token", "rev_upgrade_old", "ent_upgrade", "claim") in rows

        # Re-running migrate/backfill is idempotent.
        assert database.migrate() == 4
        assert _identifier_rows(conn) == expected

        config = resolve_paths(
            Config(
                storage=StorageConfig(
                    database=path,
                    evidence_dir=tmp_path / "data" / "evidence",
                    backup_dir=tmp_path / "data" / "backups",
                )
            )
        )
        evidence = EvidenceStore(
            config.storage.evidence_dir,
            quota_bytes=8 * 1024 * 1024,
            max_object_bytes=1024 * 1024,
        )
        clock = ManualClock()
        service = KnowledgeService(config, database, evidence, clock=clock, monotonic=clock)
        service.bootstrap()
        registration = service.register(mode="root", label="upgrade-reader", source="test")
        session = service.authenticate(registration.session_token)
        response = service.search(
            session,
            SearchRequest(query="SimdPtr::shift", filters=SearchFilters(namespace="shared")),
        )
        assert "rev_upgrade" in {result.revision_id for result in response.results}

        rebuilt = service.index_rebuild()
        assert rebuilt is not None
        assert _identifier_rows(conn) == expected
        response = service.search(
            session,
            SearchRequest(query="SimdPtr::shift", filters=SearchFilters(namespace="shared")),
        )
        assert "rev_upgrade" in {result.revision_id for result in response.results}
    finally:
        if service is not None:
            service.close()
        else:
            database.close()


def test_v4_heal_repairs_missing_or_empty_identifier_rows(tmp_path: Path) -> None:
    env = build_env(tmp_path / "heal")
    try:
        added = env.service.memory_add(
            namespace="shared",
            kind="observation",
            text="Heal SimdPtr::shift identifier rows",
            title="Heal SimdPtr::shift",
        )
        entry_id = added.entry.entry_id
        revision_id = added.entry.revision_id
        conn = env.db.connect()
        expected = _identifier_rows(conn, revision_id=revision_id)
        assert ("simdptr::shift", revision_id, entry_id, "title") in expected

        # Existing schema-4 database with an empty identifier table.
        conn.execute("DELETE FROM entry_identifiers")
        assert _identifier_rows(conn) == set()
        assert env.db.migrate() == 4
        assert _identifier_rows(conn, revision_id=revision_id) == expected

        # Schema-4 database missing the table entirely (F8 heal path).
        conn.execute("DROP TABLE entry_identifiers")
        assert env.db.migrate() == 4
        assert _identifier_rows(conn, revision_id=revision_id) == expected
    finally:
        env.service.close()


def test_backup_restore_purges_forgotten_identifiers_by_entry_and_revision(tmp_path: Path) -> None:
    env = build_env(tmp_path / "restore")
    try:
        kept = env.service.memory_add(
            namespace="shared",
            kind="observation",
            text="Restore keeps tfinal-keep-token",
            title="Restore keep tfinal-keep-token",
        )
        corrected = env.service.memory_correct(
            kept.entry.entry_id,
            kept.entry.revision_id,
            "Restore keeps tfinal-keep-token corrected",
        )
        forgotten = env.service.memory_add(
            namespace="shared",
            kind="observation",
            text="Restore forgets tfinal-forget-token",
            title="Restore forget tfinal-forget-token",
        )
        snapshot = Path(env.service.backup_create()["path"])
        conn = env.db.connect()
        forgotten_rows = _identifier_rows(conn, revision_id=forgotten.entry.revision_id)
        assert forgotten_rows

        # The canonical forget path removes identifiers atomically with FTS rows.
        result = env.service.knowledge.memory_forget(forgotten.entry.entry_id)
        assert result["forgotten"] is True
        assert _identifier_rows(conn, revision_id=forgotten.entry.revision_id) == set()
        assert _identifier_rows(conn, revision_id=kept.entry.revision_id)

        destination = tmp_path / "restored-entry"
        restored = env.service.backup_restore(snapshot, destination)
        assert restored["restored"] is True
        restored_conn = sqlite3.connect(destination / "knowledge.sqlite3")
        restored_conn.row_factory = sqlite3.Row
        try:
            assert _identifier_rows(restored_conn, revision_id=forgotten.entry.revision_id) == set()
            assert _identifier_rows(restored_conn, revision_id=kept.entry.revision_id)
            assert _identifier_rows(restored_conn, revision_id=corrected.entry.revision_id)
            assert (
                restored_conn.execute(
                    "SELECT 1 FROM entry_revisions WHERE revision_id = ?",
                    (forgotten.entry.revision_id,),
                ).fetchone()
                is None
            )
        finally:
            restored_conn.close()

        # Revision-only deletion ledger purges only that revision's identifiers.
        ledger_path = tmp_path / "revision-ledger.jsonl"
        ledger_path.write_text(
            json.dumps(
                {
                    "object_type": "revision",
                    "object_id": kept.entry.revision_id,
                    "deleted_at": iso(utcnow()),
                    "reason": "forget",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        destination_revision = tmp_path / "restored-revision"
        restored_revision = env.service.backup_restore(
            snapshot,
            destination_revision,
            extra_ledger=ledger_path,
        )
        assert restored_revision["restored"] is True
        revision_conn = sqlite3.connect(destination_revision / "knowledge.sqlite3")
        revision_conn.row_factory = sqlite3.Row
        try:
            assert _identifier_rows(revision_conn, revision_id=kept.entry.revision_id) == set()
            assert _identifier_rows(revision_conn, revision_id=corrected.entry.revision_id)
        finally:
            revision_conn.close()
    finally:
        env.service.close()


def test_store_evidence_recreates_file_unlinked_between_put_and_insert(
    env: ServiceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = env.session(env.register(label="writer"))
    reader = env.session(env.register(label="reader"))
    payload = b"tfinal store evidence race bytes\n"
    original_put = env.evidence.put
    initial = original_put(payload, "text/plain")
    with env.db.transaction() as conn:
        set_metadata(
            conn,
            PENDING_EVIDENCE_UNLINKS_KEY,
            json.dumps([initial.storage_path]),
        )

    calls: list[int] = []

    def racing_put(
        data: bytes,
        media_type: str,
        name: str | None = None,
        revision_id: str | None = None,
    ) -> Any:
        record = original_put(data, media_type, name=name, revision_id=revision_id)
        calls.append(1)
        if len(calls) == 1:
            removed = env.service.knowledge.flush_pending_evidence_unlinks()
            assert removed == 1
            assert env.evidence.exists(record.evidence_id) is False
        return record

    monkeypatch.setattr(env.evidence, "put", racing_put)
    record = env.service.store_evidence(writer, payload, "text/plain", name="race.txt")

    assert len(calls) == 2
    assert env.evidence.exists(record.evidence_id) is True
    assert env.evidence.get(record.evidence_id) == payload
    row = (
        env.db.connect()
        .execute(
            "SELECT storage_path, name FROM evidence_objects WHERE evidence_id = ?",
            (record.evidence_id,),
        )
        .fetchone()
    )
    assert row is not None
    assert row["storage_path"] == record.storage_path
    assert row["name"] == "race.txt"
    assert env.service.authorize_evidence_download(writer, record.evidence_id) == "text/plain"
    with pytest.raises(ServiceError) as excinfo:
        env.service.authorize_evidence_download(reader, record.evidence_id)
    assert excinfo.value.code is ErrorCode.NOT_FOUND
