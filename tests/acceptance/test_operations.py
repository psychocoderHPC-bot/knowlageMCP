# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Acceptance O01-O06: migrations, recovery, restoration, skills, identity, stats."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from acceptance_support import (
    AcceptanceEnv,
    assert_error,
    assert_no_tokens,
    build_acceptance_env,
    checkpoint_item,
    create_legacy_v3_database,
    entry_payload,
    free_port,
    live_gateway,
    sha256_bytes,
    sha256_file,
    unwrap,
)

from knowlage_mcp import migrations as migrations_module
from knowlage_mcp.config import (
    Config,
    ServerConfig,
    StorageConfig,
    resolve_paths,
)
from knowlage_mcp.db import Database, MigrationError
from knowlage_mcp.models import ErrorCode, ServiceError


def _legacy_state(db_path: Path) -> dict[str, Any]:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    try:

        def rows(sql: str) -> list[dict[str, Any]]:
            return [dict(row) for row in connection.execute(sql).fetchall()]

        return {
            "entries": rows(
                "SELECT entry_id, namespace, created_at, created_by_agent_id, current_revision_id "
                "FROM entries ORDER BY entry_id"
            ),
            "revisions": rows(
                "SELECT revision_id, entry_id, prev_revision_id, lifecycle, evidence_class, "
                "content_hash, title, claim, created_at FROM entry_revisions ORDER BY revision_id"
            ),
            "sources": rows(
                "SELECT source_id, revision_id, kind, identity, snapshot_hash FROM sources ORDER BY source_id"
            ),
            "evidence": rows(
                "SELECT evidence_id, sha256, size_bytes, storage_path, revision_id, name "
                "FROM evidence_objects ORDER BY evidence_id"
            ),
            "grants": rows(
                "SELECT grant_id, agent_id, namespace, role, expires_at FROM grants ORDER BY grant_id"
            ),
            "reviews": rows(
                "SELECT review_id, entry_id, revision_id, result, method FROM reviews ORDER BY review_id"
            ),
            "jobs": rows(
                "SELECT job_id, entry_id, revision_id, state, attempts FROM review_jobs ORDER BY job_id"
            ),
        }
    finally:
        connection.close()


def _table_counts(db_path: Path) -> dict[str, int]:
    connection = sqlite3.connect(str(db_path))
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'entry_fts%'"
            ).fetchall()
        ]
        return {
            table: int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            for table in tables
        }
    finally:
        connection.close()


def test_O01_historical_upgrade_twice_preserves_identity_and_pending_history(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    fixture = create_legacy_v3_database(data / "knowledge.sqlite3", data / "evidence")
    legacy = _legacy_state(data / "knowledge.sqlite3")
    evidence_file = data / "evidence" / fixture["evidence_storage_path"]
    evidence_hash = sha256_file(evidence_file)

    env = build_acceptance_env(tmp_path, lane="lexical")
    try:
        assert env.db.schema_version() == max(
            version for version, _description, _script in migrations_module.MIGRATIONS
        )
        assert env.db.schema_version() >= 4
        assert env.db.integrity_check() == "ok"
        assert env.rows("PRAGMA foreign_key_check") == []
        assert env.count("migration_quarantine") == 0
        verify = env.db.verify_migrations()
        assert isinstance(verify, dict)
        assert verify

        after = _legacy_state(env.config.storage.database)
        assert after["entries"] == legacy["entries"]
        assert after["revisions"] == legacy["revisions"]
        assert after["sources"] == legacy["sources"]
        assert after["evidence"] == legacy["evidence"]
        assert after["grants"] == legacy["grants"]
        assert after["reviews"] == legacy["reviews"]
        assert after["jobs"] == legacy["jobs"]
        assert sha256_file(evidence_file) == evidence_hash
        assert sha256_file(evidence_file) == fixture["evidence_sha256"]

        policies = env.rows(
            "SELECT revision_id, applicability, importance, scope_mode, semantic_hash, schema_version "
            "FROM revision_policy ORDER BY revision_id"
        )
        assert {str(row["revision_id"]) for row in policies} >= {
            "rev_legacy_0000",
            "rev_legacy_0001",
            "rev_legacy_0002",
            "rev_legacy_0003",
            "rev_legacy_0004",
        }
        for row in policies:
            applicability = json.loads(str(row["applicability"]))
            assert applicability.get("constraints", {}) == {}
            assert applicability.get("applies_all", []) == []
            assert 1 <= int(row["importance"]) <= 5
            assert row["scope_mode"] in {"exact", "broad"}
            assert str(row["semantic_hash"])
            assert int(row["schema_version"]) >= 1

        discovery_rows = env.rows("SELECT revision_id, entry_id, slot FROM discovery ORDER BY revision_id")
        discovery_by_rev = {str(row["revision_id"]): str(row["slot"]) for row in discovery_rows}
        assert discovery_by_rev.get("rev_legacy_0001") == "base"
        assert discovery_by_rev.get("rev_legacy_0002") == "base"
        assert discovery_by_rev.get("rev_legacy_0003") == "pending"
        assert env.scalar("SELECT COUNT(*) FROM entry_fts WHERE revision_id = ?", ("rev_legacy_0003",)) >= 1

        rebuilt = env.service.index_rebuild()
        assert rebuilt is not None
        assert _legacy_state(env.config.storage.database) == after
        assert env.count("discovery") == len(discovery_rows)

        reader = env.client(label="post-upgrade-reader")
        pending = env.ok(
            reader,
            "search_compact",
            query="LEGACY0003 pending replacement",
            mode="applicable",
            max_results=5,
            max_bytes=2400,
        )
        pending_hit = next(
            (item for item in pending["results"] if item["revision_id"] == "rev_legacy_0003"),
            None,
        )
        assert pending_hit is not None, pending
        assert pending_hit["lifecycle"] == "candidate"
        assert pending_hit["evidence_class"] == "unverified"
        published = env.ok(
            reader,
            "search_compact",
            query="LEGACY0001 current published warning",
            mode="applicable",
            max_results=5,
            max_bytes=2400,
        )
        assert "rev_legacy_0001" in {item["revision_id"] for item in published["results"]}
        archived = env.ok(
            reader,
            "search_compact",
            query="archive_sentinel",
            mode="exploratory",
            max_results=5,
            max_bytes=2400,
        )
        assert "rev_legacy_0004" not in {item["revision_id"] for item in archived["results"]}

        assert (
            env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = 'ent_legacy_0002'")
            == "rev_legacy_0002"
        )
        assert (
            env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = 'rev_legacy_0004'")
            == "archived"
        )

        counts_before_repeat = _table_counts(env.config.storage.database)
        state_before_repeat = _legacy_state(env.config.storage.database)
        env.db.migrate()
        env.db.migrate()
        assert env.db.schema_version() == max(
            version for version, _description, _script in migrations_module.MIGRATIONS
        )
        assert _table_counts(env.config.storage.database) == counts_before_repeat
        assert _legacy_state(env.config.storage.database) == state_before_repeat
        env.service.bootstrap()
        assert _table_counts(env.config.storage.database) == counts_before_repeat
        assert _legacy_state(env.config.storage.database) == state_before_repeat
    finally:
        env.close()


def test_O02_interrupted_migration_and_fault_recovery_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Interrupted migration: the failing migration transaction rolls back fully.
    data = tmp_path / "interrupted" / "data"
    create_legacy_v3_database(data / "knowledge.sqlite3", data / "evidence")
    legacy = _legacy_state(data / "knowledge.sqlite3")
    real_migrations = list(migrations_module.MIGRATIONS)
    real_max = max(version for version, _description, _script in real_migrations)
    failing = (
        real_max + 1,
        "interrupted acceptance migration",
        "CREATE TABLE partial_probe (id TEXT);\nSELECT * FROM definitely_missing_table;",
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", [*real_migrations, failing])
    database = Database(data / "knowledge.sqlite3")
    try:
        with pytest.raises(MigrationError) as excinfo:
            database.migrate()
        assert database.schema_version() == real_max
        assert (
            database.connect()
            .execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='partial_probe'")
            .fetchone()
            is None
        )
        assert database.integrity_check() == "ok"
        assert _legacy_state(data / "knowledge.sqlite3") == legacy
        message = str(excinfo.value)
        assert "migration" in message.lower()
        assert "LEGACY0001" not in message
    finally:
        database.close()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real_migrations)
    recover = Database(data / "knowledge.sqlite3")
    try:
        assert recover.migrate() == real_max
        assert recover.integrity_check() == "ok"
        assert _legacy_state(data / "knowledge.sqlite3") == legacy
    finally:
        recover.close()

    # Disk-full and read-only writes fail in a structured way without partial rows.
    env = build_acceptance_env(tmp_path / "faults", lane="lexical")
    try:
        writer = env.client(label="writer")
        env.published_entry("O02 seed published entry", title="O02 seed")
        entries_before = env.count("entries")
        evidence_before = env.count("evidence_objects")
        import knowlage_mcp.evidence as evidence_module

        def no_space(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(28, "No space left on device")

        with monkeypatch.context() as patch:
            patch.setattr(evidence_module.os, "replace", no_space)
            disk_full = env.call(writer, "upload_evidence", text="O02 disk full body")
            error = assert_error(disk_full, "STORAGE_FULL")
            assert "O02 disk full body" not in error["message"]
        assert env.count("evidence_objects") == evidence_before
        assert not list(Path(env.config.storage.evidence_dir).rglob("*.part"))

        env.db.connect().execute("PRAGMA query_only=ON")
        read_only = env.call(
            writer,
            "capture_checkpoint",
            namespace="shared",
            event="checkpoint",
            items=[
                checkpoint_item(
                    entry_payload(
                        "O02READONLYTOKEN must not persist",
                        title="O02 read only",
                    )
                )
            ],
        )
        assert_error(read_only, "STORAGE_FULL", "BACKEND_UNAVAILABLE")
        assert "O02READONLYTOKEN" not in json.dumps(read_only, ensure_ascii=False)
        assert env.count("entries") == entries_before
        env.db.connect().execute("PRAGMA query_only=OFF")
        recovered = env.capture(
            writer,
            event="checkpoint",
            items=[checkpoint_item(entry_payload("O02 recovered write", title="O02 recovered"))],
        )
        assert recovered["items"][0]["action"] == "created"
        assert env.count("entries") == entries_before + 1

        # Failed backup leaves no partial snapshot and no false success.
        env.ok(writer, "upload_evidence", text="O02 backup evidence output")
        backup_dir = Path(env.config.storage.backup_dir)
        import knowlage_mcp.backup as backup_module

        def failed_copy(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(28, "No space left on device")

        with monkeypatch.context() as patch:
            patch.setattr(backup_module.shutil, "copy2", failed_copy)
            try:
                env.service.backup_create()
            except ServiceError as exc:
                assert exc.code in {ErrorCode.STORAGE_FULL, ErrorCode.BACKEND_UNAVAILABLE}
                assert "O02 recovered write" not in exc.message
            except OSError as exc:
                pytest.fail(f"failed backup leaked an unstructured error: {exc}")
            else:
                pytest.fail("failed backup reported success")
        assert not [path for path in backup_dir.iterdir() if path.name.startswith(".snapshot-")]
        assert env.db.integrity_check() == "ok"
        assert env.count("entries") == entries_before + 1
    finally:
        env.close()

    # Locked writer is structured and recoverable.
    locked = build_acceptance_env(tmp_path / "locked", lane="lexical", busy_timeout_ms=100)
    try:
        writer = locked.client(label="writer")
        entries_before = locked.count("entries")
        blocker = sqlite3.connect(str(locked.config.storage.database), timeout=0, isolation_level=None)
        try:
            blocker.execute("PRAGMA busy_timeout=0")
            blocker.execute("BEGIN IMMEDIATE")
            blocked = locked.call(
                writer,
                "capture_checkpoint",
                namespace="shared",
                event="checkpoint",
                items=[checkpoint_item(entry_payload("O02LOCKEDTOKEN blocked claim", title="O02 locked"))],
            )
            assert_error(blocked, "BACKEND_UNAVAILABLE", "STORAGE_FULL")
            assert "O02LOCKEDTOKEN" not in json.dumps(blocked, ensure_ascii=False)
            assert locked.count("entries") == entries_before
            blocker.execute("ROLLBACK")
        finally:
            blocker.close()
        retry = locked.capture(
            writer,
            event="checkpoint",
            items=[checkpoint_item(entry_payload("O02LOCKEDTOKEN retried claim", title="O02 locked retry"))],
        )
        assert retry["items"][0]["action"] == "created"
        assert locked.count("entries") == entries_before + 1

        # Corrupt snapshot fails verification and restore without touching the running DB.
        good = locked.service.backup_create()
        snapshot = Path(good["path"])
        (snapshot / "knowledge.sqlite3").write_bytes(b"truncated database")
        verified = locked.service.backup_verify(snapshot)
        assert verified["ok"] is False
        destination = tmp_path / "restore-corrupt"
        try:
            locked.service.backup_restore(snapshot, destination)
        except ServiceError as exc:
            assert exc.code in {ErrorCode.INVALID_ARGUMENT, ErrorCode.CONFLICT}
            assert "retried claim" not in exc.message
        else:
            pytest.fail("corrupt restore succeeded")
        assert not destination.exists() or not any(destination.iterdir())
        assert locked.count("entries") == entries_before + 1
    finally:
        locked.close()


def test_O03_restore_applies_deletion_ledger_and_invalidates_sessions(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / "deletion-ledger.jsonl"
    env = build_acceptance_env(
        tmp_path,
        lane="lexical",
        storage={"deletion_ledger_path": ledger_path},
    )
    try:
        writer = env.client(label="writer")
        reader = env.client(label="reader")
        keep = env.published_entry(
            "O03KEEP retained content remains after restore",
            title="O03KEEP retained",
        )
        evidence = env.ok(
            writer,
            "upload_evidence",
            text="O03FORGET evidence output with sensitive reused token",
        )
        forgotten_candidate = env.capture(
            writer,
            event="checkpoint",
            items=[
                checkpoint_item(
                    entry_payload(
                        "O03FORGET forgotten content must stay deleted O03FORGETTOKEN",
                        title="O03FORGET forgotten",
                        evidence=[{"evidence_id": evidence["evidence_id"]}],
                    )
                )
            ],
        )["items"][0]
        env.publish(
            forgotten_candidate["entry_id"],
            forgotten_candidate["revision_id"],
            evidence_class="source_checked",
        )
        forgotten_entry = forgotten_candidate["entry_id"]
        forgotten_revision = forgotten_candidate["revision_id"]
        baseline = env.ok(
            reader,
            "get_context",
            task="O03KEEP O03FORGET",
            mode="immediate",
            format="compact",
            max_bytes=2000,
        )
        old_watermark = baseline["watermark"]
        cached_request = {
            "namespace": "shared",
            "event": "checkpoint",
            "idempotency_key": "O03-CACHED-KEY",
            "items": [
                checkpoint_item(entry_payload("O03CACHED shared pre-restore write", title="O03 cached"))
            ],
        }
        env.ok(reader, "capture_checkpoint", **cached_request)

        backup = env.service.backup_create()
        snapshot = Path(backup["path"])
        assert env.service.backup_verify(snapshot)["ok"] is True

        forgotten = env.service.memory_forget(forgotten_entry)
        assert forgotten["forgotten"] is True
        ledger_rows = env.rows("SELECT * FROM deletion_ledger")
        ledger_blob = json.dumps([dict(row) for row in ledger_rows], default=str, ensure_ascii=False)
        assert forgotten_entry in ledger_blob
        assert "O03FORGETTOKEN" not in ledger_blob
        if ledger_path.exists():
            assert "O03FORGETTOKEN" not in ledger_path.read_text(encoding="utf-8")

        destination = tmp_path / "restored"
        restored = env.service.backup_restore(snapshot, destination)
        assert restored["restored"] is True
        assert Path(restored["destination"]).is_dir()

        restored_config = env.config.model_copy(deep=True)
        restored_config.storage.database = destination / "knowledge.sqlite3"
        restored_config.storage.evidence_dir = destination / "evidence"
        restored_config.storage.backup_dir = destination / "backups"
        restored_config = resolve_paths(restored_config)
        restored_db = Database(restored_config.storage.database)
        from knowlage_mcp.evidence import EvidenceStore
        from knowlage_mcp.service import KnowledgeService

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
        try:
            assert restored_db.integrity_check() == "ok"
            assert restored_db.connect().execute("PRAGMA foreign_key_check").fetchall() == []
            with pytest.raises(ServiceError) as old_session:
                restored_service.authenticate(reader.token)
            assert old_session.value.code in {
                ErrorCode.SESSION_EXPIRED,
                ErrorCode.AUTH_REQUIRED,
            }
            with pytest.raises(ServiceError) as old_writer:
                restored_service.authenticate(writer.token)
            assert old_writer.value.code in {
                ErrorCode.SESSION_EXPIRED,
                ErrorCode.AUTH_REQUIRED,
            }

            restored_conn = restored_db.connect()
            assert (
                restored_conn.execute(
                    "SELECT 1 FROM entries WHERE entry_id = ?", (forgotten_entry,)
                ).fetchone()
                is None
            )
            assert (
                restored_conn.execute(
                    "SELECT 1 FROM entry_revisions WHERE revision_id = ?",
                    (forgotten_revision,),
                ).fetchone()
                is None
            )
            restored_blob = []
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
            ):
                try:
                    rows = restored_conn.execute(f'SELECT * FROM "{table}"').fetchall()
                except sqlite3.DatabaseError:
                    continue
                restored_blob.append(json.dumps([dict(row) for row in rows], default=str))
            joined = "\n".join(restored_blob)
            assert "O03FORGETTOKEN" not in joined
            assert "O03FORGET forgotten content" not in joined
            restored_ledger = [
                dict(row) for row in restored_conn.execute("SELECT * FROM deletion_ledger").fetchall()
            ]
            assert any(str(row.get("object_id")) == forgotten_entry for row in restored_ledger)
            assert "O03FORGETTOKEN" not in json.dumps(restored_ledger, default=str)
            evidence_root = Path(restored_config.storage.evidence_dir)
            evidence_blob = "\n".join(
                path.read_bytes().decode("utf-8", "replace")
                for path in evidence_root.rglob("*")
                if path.is_file()
            )
            assert "O03FORGETTOKEN" not in evidence_blob
            assert (
                restored_conn.execute(
                    "SELECT 1 FROM entries WHERE entry_id = ?", (keep["entry_id"],)
                ).fetchone()
                is not None
            )

            fresh_registration = restored_service.register(label="restored-reader")
            fresh_token = fresh_registration.session_token
            fresh_envelope = restored_service_call(
                restored_service,
                fresh_token,
                "search_compact",
                {"query": "O03KEEP", "mode": "applicable", "max_results": 5, "max_bytes": 2400},
            )
            fresh_data = unwrap(fresh_envelope)
            assert keep["revision_id"] in {item["revision_id"] for item in fresh_data["results"]}
            forgotten_envelope = restored_service_call(
                restored_service,
                fresh_token,
                "search_compact",
                {"query": "O03FORGET", "mode": "exploratory", "max_results": 5, "max_bytes": 2400},
            )
            forgotten_data = unwrap(forgotten_envelope)
            assert forgotten_data["results"] == []
            assert_no_tokens(
                json.dumps(forgotten_envelope, ensure_ascii=False),
                "O03FORGETTOKEN",
                forgotten_entry,
                forgotten_revision,
            )
            cursor_envelope = restored_service_call(
                restored_service,
                fresh_token,
                "changes_since",
                {"watermark": old_watermark},
            )
            assert_error(cursor_envelope, "CURSOR_RESTART")
        finally:
            restored_service.close()
    finally:
        env.close()


def restored_service_call(service: Any, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call the public wire tool mapping against the restored service."""
    import asyncio

    from knowlage_mcp.mcp_server import call_tool

    return asyncio.run(call_tool(service, tool, arguments, token))


def _required_protocol_features() -> set[str]:
    return {
        "fts5",
        "exact_phrase",
        "delegation",
        "mentor_enrollment",
        "lease_reviews",
        "deletion_ledger",
        "sqlite_online_backup",
        "jsonl_transfer",
        "immediate_context",
        "compact_context",
        "changes_feed",
        "capture_checkpoint",
        "task_notes",
        "find_related",
        "record_feedback",
        "topics",
        "topic_summaries",
        "review_consolidation",
        "memory_stats",
        "hardened_identity",
    }


def _new_tool_names() -> set[str]:
    return {
        "search_compact",
        "changes_since",
        "capture_checkpoint",
        "save_task_note",
        "get_task_notes",
        "find_related",
        "record_feedback",
        "get_topic",
        "review_consolidate",
        "get_memory_stats",
    }


def test_O04_skill_hashes_wheel_capabilities_and_legacy_fallback(repo_root: Path, tmp_path: Path) -> None:
    resources = repo_root / "src" / "knowlage_mcp" / "resources"
    worker_source = resources / "SKILL.md"
    worker_copy = repo_root / "skills" / "knowlageMCP" / "SKILL.md"
    mentor_copy = repo_root / "skills" / "knowlageMCP" / "mentor.md"
    assert worker_source.is_file() and worker_copy.is_file() and mentor_copy.is_file()
    source_bytes = worker_source.read_bytes()
    assert source_bytes.endswith(b"\n")
    assert b"SPDX-FileCopyrightText" in source_bytes
    assert worker_copy.read_bytes() == source_bytes
    mentor_bytes = mentor_copy.read_bytes()
    assert mentor_bytes.endswith(b"\n")
    assert b"SPDX-FileCopyrightText" in mentor_bytes
    packaged_mentors = sorted(
        path for path in resources.iterdir() if path.is_file() and "mentor" in path.name.lower()
    )
    assert packaged_mentors, "no packaged mentor resource found"
    packaged_mentor = packaged_mentors[0]
    assert packaged_mentor.read_bytes() == mentor_bytes
    worker_sha = sha256_bytes(source_bytes)
    mentor_sha = sha256_bytes(mentor_bytes)

    outdir = tmp_path / "wheel"
    build = subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(outdir)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    wheels = sorted(outdir.glob("*.whl"))
    assert wheels, "wheel build produced no wheel"
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
        worker_name = next((name for name in names if name.endswith("knowlage_mcp/resources/SKILL.md")), None)
        assert worker_name is not None, sorted(names)
        assert archive.read(worker_name) == source_bytes
        mentor_name = next(
            (
                name
                for name in names
                if name.startswith("knowlage_mcp/resources/") and "mentor" in name.rsplit("/", 1)[-1].lower()
            ),
            None,
        )
        assert mentor_name is not None, sorted(names)
        assert archive.read(mentor_name) == mentor_bytes

    sync_scripts = [
        path
        for path in (repo_root / "scripts").iterdir()
        if path.is_file()
        and path.name != "check.sh"
        and ("sync" in path.name.lower() or "skill" in path.name.lower())
    ]
    assert sync_scripts, "deterministic skill sync script is missing"
    script = sync_scripts[0]
    command = [sys.executable, str(script)] if script.suffix == ".py" else [str(script)]
    checked = subprocess.run(
        [*command, "--check"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr

    env = build_acceptance_env(tmp_path, lane="lexical")
    try:
        skill_envelope = env.call(None, "get_usage_skill")
        skill = unwrap(skill_envelope)
        assert skill["truncated"] is False
        skill_bytes = skill["text"].encode("utf-8")
        assert skill_bytes == source_bytes
        assert sha256_bytes(skill_bytes) == worker_sha

        protocol = unwrap(env.call(None, "get_protocol_info"))
        assert "memory_v2" in protocol.get("capabilities", ())
        features = set(protocol.get("features", ()))
        assert _required_protocol_features() <= features, features
        limits = protocol.get("limits", {})
        for key in (
            "max_bytes",
            "max_results",
            "compact_results",
            "checkpoint_items",
            "task_note_bytes",
            "task_note_ttl_s",
            "find_related_max_results",
            "change_retention_s",
        ):
            assert key in limits, (key, limits)
        limit_values = set(limits.values())
        assert 2000 in limit_values and 2400 in limit_values, limits
        assert 8000 in limit_values, limits
        assert protocol.get("skill_digest") == worker_sha
        assert protocol.get("mentor_uri") == "knowlageMCP://mentor"
        assert protocol.get("mentor_digest") == mentor_sha
        tools = set(protocol.get("tool_names", ()))
        assert {
            "get_protocol_info",
            "register_agent",
            "delegate_child",
            "request_mentor",
            "enrollment_status",
            "get_context",
            "search",
            "get_entry",
            "record",
            "propose_revision",
            "record_outcome",
            "review_next",
            "submit_review",
            "session_close",
            "get_usage_skill",
        } <= tools
        assert _new_tool_names() <= tools, tools

        published = env.published_entry(
            "O04 legacy published context visible",
            title="O04 legacy published",
        )
        writer = env.client(label="legacy-writer")
        candidate = env.capture(
            writer,
            event="checkpoint",
            items=[
                checkpoint_item(entry_payload("O04 legacy candidate hidden", title="O04 legacy candidate"))
            ],
        )["items"][0]
        reader = env.client(label="legacy-reader")
        legacy_context = env.ok(reader, "get_context", task="O04 legacy published context")
        assert "results" in legacy_context
        assert "namespaces" in legacy_context
        legacy_ids = {item["revision_id"] for item in legacy_context["results"]}
        assert published["revision_id"] in legacy_ids
        assert candidate["revision_id"] not in legacy_ids
        legacy_search = env.ok(reader, "search", query="O04 legacy")
        assert legacy_search["results"]
    finally:
        env.close()


async def test_O04_stdio_bridge_skill_output_and_protocol(repo_root: Path, tmp_path: Path) -> None:

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    data = tmp_path / "data"
    config = resolve_paths(
        Config(
            server=ServerConfig(
                host="127.0.0.1",
                port=free_port(),
                allowed_hosts=["127.0.0.1", "localhost"],
                max_request_bytes=131072,
            ),
            storage=StorageConfig(
                database=data / "knowledge.sqlite3",
                evidence_dir=data / "evidence",
                backup_dir=data / "backups",
                runtime_socket=tmp_path / "run" / "admin.sock",
            ),
        )
    )
    source_bytes = (repo_root / "src" / "knowlage_mcp" / "resources" / "SKILL.md").read_bytes()
    worker_sha = sha256_bytes(source_bytes)
    with live_gateway(config) as base_url:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "knowlage_mcp.bridge", "--url", base_url],
            env={**os.environ, "PYTHONPATH": str(repo_root / "src")},
            cwd=str(repo_root),
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            protocol_result = await session.call_tool("get_protocol_info", {})
            protocol = unwrap(json.loads(protocol_result.content[0].text))
            assert set(_required_protocol_features()) <= set(protocol["features"])
            assert set(_new_tool_names()) <= set(protocol["tool_names"])
            assert protocol["skill_digest"] == worker_sha
            assert protocol["mentor_digest"] == sha256_file(
                repo_root / "skills" / "knowlageMCP" / "mentor.md"
            )
            skill_result = await session.call_tool("get_usage_skill", {})
            skill = unwrap(json.loads(skill_result.content[0].text))
            assert skill["truncated"] is False
            assert sha256_bytes(skill["text"].encode("utf-8")) == worker_sha
            registration = unwrap(
                json.loads(
                    (await session.call_tool("register_agent", {"label": "stdio-o04"})).content[0].text
                )
            )
            handle = registration["actor_handle"]
            context = unwrap(
                json.loads(
                    (
                        await session.call_tool(
                            "get_context",
                            {"task": "O04 legacy stdio", "actor_handle": handle},
                        )
                    )
                    .content[0]
                    .text
                )
            )
            assert "results" in context


def test_O05_hardened_identity_fails_closed_and_enforces_expiry_revocation(
    tmp_path: Path,
) -> None:
    from knowlage_mcp.config import IdentityConfig

    identity_fields = set(IdentityConfig.model_fields)
    assert {"hardened", "auth_provider", "allow_anonymous_enrollment"} <= identity_fields

    # Hardened mode with no configured provider must fail startup, not run open.
    with pytest.raises(ServiceError) as none_error:
        build_acceptance_env(
            tmp_path / "none",
            lane="lexical",
            identity={
                "hardened": True,
                "auth_provider": "none",
                "allow_anonymous_enrollment": True,
                "session_idle_timeout": 60,
                "session_absolute_lifetime": 120,
            },
        )
    assert none_error.value.code is ErrorCode.BACKEND_UNAVAILABLE
    assert str(none_error.value)
    assert "token=" not in str(none_error.value).lower()

    # trusted_transport must construct and continue to deny anonymous enrollment
    # even when allow_anonymous_enrollment was configured true.
    hardened = build_acceptance_env(
        tmp_path / "trusted_transport",
        lane="lexical",
        identity={
            "hardened": True,
            "auth_provider": "trusted_transport",
            "allow_anonymous_enrollment": True,
            "session_idle_timeout": 60,
            "session_absolute_lifetime": 120,
        },
    )
    try:
        assert hardened.count("agents") == 0
        assert hardened.count("sessions") == 0
        with pytest.raises(ServiceError) as direct:
            hardened.service.register(mode="root", label="anonymous")
        assert direct.value.code in {
            ErrorCode.FORBIDDEN,
            ErrorCode.AUTH_REQUIRED,
            ErrorCode.BACKEND_UNAVAILABLE,
        }
        envelope = hardened.call(None, "register_agent", mode="root", label="anonymous")
        assert_error(envelope, "FORBIDDEN", "AUTH_REQUIRED", "BACKEND_UNAVAILABLE")
        assert envelope.get("data") is None
        assert hardened.count("agents") == 0
        assert hardened.count("sessions") == 0

        verified = hardened.service.register(
            mode="root",
            label="verified-alice",
            verified_principal="alice",
            auth_provider_available=True,
        )
        assert [(grant.namespace, grant.role.value) for grant in verified.grants] == [("shared", "reader")]
        session = hardened.service.authenticate(verified.session_token)
        assert session.agent_id == verified.agent_id
        assert hardened.count("agents") == 1
        assert hardened.count("sessions") == 1
    finally:
        hardened.close()

    # Existing session expiry and revocation rules remain enforced under hardening.
    env = build_acceptance_env(
        tmp_path / "lifecycle",
        lane="lexical",
        identity={
            "session_idle_timeout": 60,
            "session_absolute_lifetime": 120,
        },
    )
    try:
        first = env.client(label="trusted-existing")
        second = env.client(label="trusted-revoked")
        # A previously trusted principal exists before the hardening profile is applied.
        env.config.identity.auth_provider = "trusted_transport"
        env.config.identity.hardened = True
        active = env.service.authenticate(first.token)
        assert active.agent_id == first.agent_id
        env.clock.advance(61)
        with pytest.raises(ServiceError) as expired:
            env.service.authenticate(first.token)
        assert expired.value.code is ErrorCode.SESSION_EXPIRED
        env.service.revoke_session(second.session_id)
        with pytest.raises(ServiceError) as revoked:
            env.service.authenticate(second.token)
        assert revoked.value.code is ErrorCode.SESSION_EXPIRED
    finally:
        env.close()


def _flatten_numbers(value: Any) -> list[float]:
    found: list[float] = []

    def walk(item: Any) -> None:
        if isinstance(item, bool):
            return
        if isinstance(item, (int, float)):
            found.append(float(item))
        elif isinstance(item, dict):
            for child in item.values():
                walk(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)

    walk(value)
    return found


def _values_for_keys(value: Any, predicate: Any) -> list[Any]:
    found: list[Any] = []

    def walk(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if predicate(str(key)):
                    found.append(child)
                walk(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)

    walk(value)
    return found


def test_O06_memory_stats_denominators_dedupe_and_cli(
    lexical_env: AcceptanceEnv, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    env = lexical_env
    task_one = env.client(label="task-one-agent", task="o06-task-one")
    task_two = env.client(label="task-two-agent", task="o06-task-two")
    voter = env.client(label="voter", task="o06-voter-task")

    capture_request = {
        "namespace": "shared",
        "event": "checkpoint",
        "idempotency_key": "o06-capture-1",
        "items": [
            checkpoint_item(
                entry_payload(
                    "O06CLAIMTOKEN unique observation for task one",
                    title="O06 task one observation",
                )
            )
        ],
    }
    first_capture = env.ok(task_one, "capture_checkpoint", **capture_request)
    replay_capture = env.ok(task_one, "capture_checkpoint", **capture_request)
    assert replay_capture["items"][0]["revision_id"] == first_capture["items"][0]["revision_id"]
    revision_id = first_capture["items"][0]["revision_id"]
    env.publish(
        first_capture["items"][0]["entry_id"],
        revision_id,
        evidence_class="source_checked",
    )

    outcome_one = env.ok(
        task_one,
        "record_outcome",
        outcome="success",
        task_label="o06-task-one",
        revision_ids=[revision_id],
        idempotency_key="o06-outcome-1",
    )
    outcome_one_replay = env.ok(
        task_one,
        "record_outcome",
        outcome="success",
        task_label="o06-task-one",
        revision_ids=[revision_id],
        idempotency_key="o06-outcome-1",
    )
    assert outcome_one_replay["outcome_id"] == outcome_one["outcome_id"]
    outcome_two = env.ok(
        task_two,
        "record_outcome",
        outcome="success",
        task_label="o06-task-two",
        revision_ids=[],
        idempotency_key="o06-outcome-2",
    )
    assert outcome_two["outcome"] == "success"

    feedback = env.ok(
        voter,
        "record_feedback",
        revision_id=revision_id,
        feedback="helpful",
        reason="avoided_reinvestigation",
        idempotency_key="o06-feedback-1",
    )
    feedback_replay = env.ok(
        voter,
        "record_feedback",
        revision_id=revision_id,
        feedback="helpful",
        reason="avoided_reinvestigation",
        idempotency_key="o06-feedback-1",
    )
    assert feedback_replay["feedback_id"] == feedback["feedback_id"]
    env.ok(voter, "search_compact", query="O06QUERYTOKEN no result")

    normal = env.client(label="normal-agent")
    assert_error(
        env.call(normal, "get_memory_stats", days=30, namespaces=["shared"]),
        "FORBIDDEN",
    )
    operator = env.make_operator()
    stats_envelope = env.call(operator, "get_memory_stats", days=30, namespaces=["shared"])
    stats = unwrap(stats_envelope)
    assert stats["window_days"] == 30
    assert "shared" in stats["namespaces"]
    assert isinstance(stats["suppressed_groups"], int)
    metrics = stats["metrics"]
    for key in (
        "capture_coverage",
        "write_distribution",
        "review_health",
        "retrieval_funnel",
        "cost",
        "repeated_investigation",
        "capture_recall",
    ):
        assert key in metrics, metrics

    coverage_numbers = _flatten_numbers(metrics["capture_coverage"])
    assert 2.0 in coverage_numbers, metrics["capture_coverage"]
    assert any(abs(value - 0.5) < 1e-9 for value in coverage_numbers) or 1.0 in coverage_numbers, metrics[
        "capture_coverage"
    ]
    assert "unfinished" in json.dumps(metrics["capture_coverage"]).lower()
    helpful_values = _values_for_keys(metrics["retrieval_funnel"], lambda key: "helpful" in key.lower())
    assert helpful_values, metrics["retrieval_funnel"]
    assert any(
        value == 1 or (isinstance(value, dict) and 1 in _flatten_numbers(value)) for value in helpful_values
    ), helpful_values
    assert not any(
        value == 2 or (isinstance(value, dict) and 2 in _flatten_numbers(value)) for value in helpful_values
    ), helpful_values

    for key in ("repeated_investigation", "capture_recall"):
        value = metrics[key]
        assert "unknown" in json.dumps(value).lower(), (key, value)

    stats_json = json.dumps(stats, ensure_ascii=False)
    assert "O06CLAIMTOKEN" not in stats_json
    assert "O06QUERYTOKEN" not in stats_json
    counters_rows = env.rows("SELECT * FROM counters")
    counters_blob = json.dumps([dict(row) for row in counters_rows], default=str, ensure_ascii=False)
    assert "O06CLAIMTOKEN" not in counters_blob
    assert "O06QUERYTOKEN" not in counters_blob
    for row in counters_rows:
        pseudonym = str(row["task_pseudonym"])
        assert pseudonym not in {"o06-task-one", "o06-task-two", "o06-voter-task"}
        assert "O06CLAIMTOKEN" not in pseudonym

    again = unwrap(env.call(operator, "get_memory_stats", days=30, namespaces=["shared"]))
    assert again["metrics"] == stats["metrics"]

    admin_stats = env.service.admin_dispatch("knowledge.stats", {"days": 30, "namespaces": ["shared"]})
    assert "metrics" in admin_stats

    from knowlage_mcp import gatewayctl

    calls: list[tuple[str, dict[str, Any] | None]] = []
    monkeypatch.setattr(gatewayctl, "load_config", lambda path=None: env.config)

    def fake_admin_call(self: Any, command: str, arguments: dict[str, Any] | None = None) -> Any:
        del self
        calls.append((command, arguments))
        return stats

    monkeypatch.setattr(gatewayctl.AdminClient, "call", fake_admin_call)
    assert (
        gatewayctl.main(["knowledge-stats", "--days", "30", "--format", "json", "--namespace", "shared"]) == 0
    )
    assert calls[-1][0] == "knowledge.stats"
    assert calls[-1][1]["days"] == 30
    assert calls[-1][1]["namespaces"] == ["shared"]
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert (
        payload == stats
        or payload.get("metrics") == stats["metrics"]
        or (isinstance(payload.get("data"), dict) and payload["data"].get("metrics") == stats["metrics"])
    ), payload

    assert gatewayctl.main(["knowledge-stats", "--days", "30"]) == 0
    human = capsys.readouterr()
    assert human.out.strip()
    assert "capture" in human.out.lower() or "knowledge" in human.out.lower()
