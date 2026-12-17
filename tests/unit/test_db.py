# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Unit tests for connection pragmas, migrations, transactions, and locking."""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from knowlage_mcp.db import (
    Database,
    DatabaseLockedError,
    SchemaTooNewError,
    iso,
    lock_file,
    parse_iso,
    utcnow,
)
from knowlage_mcp.migrations import MAX_VERSION, MIGRATIONS


def test_pragmas_and_row_factory(db: Database) -> None:
    conn = db.connect()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    row = conn.execute("SELECT 1 AS value").fetchone()
    assert row["value"] == 1


def test_migrations_idempotent_and_schema_version(db: Database) -> None:
    assert db.schema_version() == MAX_VERSION
    assert db.migrate() == MAX_VERSION
    assert db.schema_version() == MAX_VERSION
    assert [version for version, _, _ in MIGRATIONS] == sorted(version for version, _, _ in MIGRATIONS)


def test_migrations_1_to_3_are_append_only_golden() -> None:
    """Applied migrations 1-3 are immutable; only migration 4 remains mutable."""
    expected = {
        1: (
            "initial schema: identity, knowledge, evidence, review, audit, FTS5",
            "257977e19195362d7ec21cc2666b0645081b464eb8804cc0b16fb834ae029eb9",
        ),
        2: (
            "optional vector generations, derived index state, extraction proposals",
            "d93949cfe1a582577a90fd16a647c07e32ea7bf9221787b3d95401d55cf57937",
        ),
        3: (
            "persist the caller-supplied name of an attached evidence object",
            "b417c24af60f05bf2d6f5810fd1a50cd98177f3d13563b479280c7522bd883d1",
        ),
    }
    by_version = {version: (description, script) for version, description, script in MIGRATIONS}
    for version, (description, digest) in expected.items():
        assert version in by_version
        actual_description, script = by_version[version]
        assert actual_description == description
        assert hashlib.sha256(script.encode("utf-8")).hexdigest() == digest
    assert any(version > 3 for version in by_version)


def test_expected_tables_and_indices_exist(db: Database) -> None:
    conn = db.connect()
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "schema_migrations",
        "namespaces",
        "agents",
        "sessions",
        "grants",
        "delegation_tickets",
        "mentor_requests",
        "entries",
        "entry_revisions",
        "sources",
        "evidence_objects",
        "provenance_edges",
        "reviews",
        "review_jobs",
        "task_outcomes",
        "audit_events",
        "idempotency_records",
        "deletion_ledger",
        "entry_fts",
        "index_generations",
        "entry_index_state",
        "extraction_proposals",
    } <= tables
    indices = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {
        "idx_entries_namespace_current",
        "idx_sessions_token_hash",
        "idx_grants_agent_namespace",
        "idx_review_jobs_state_priority",
        "idx_sources_revision",
        "idx_provenance_from",
        "idx_evidence_revision",
        "idx_index_generations_backend_state",
        "idx_entry_index_state_revision",
        "idx_extraction_proposals_entry_state",
    } <= indices


def test_fts5_present_and_searchable(db: Database) -> None:
    conn = db.connect()
    conn.execute(
        "INSERT INTO entry_fts (entry_id, revision_id, title, claim, conditions, tags) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("e1", "r1", "Naïve compiler note", "The naïve build failed with a missing include", None, "[]"),
    )
    rows = conn.execute("SELECT entry_id FROM entry_fts WHERE entry_fts MATCH ?", ("naive",)).fetchall()
    assert [row["entry_id"] for row in rows] == ["e1"]
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("SELECT * FROM entry_fts WHERE entry_fts MATCH ?", ("unbalanced(",)).fetchall()


def test_newer_schema_fails_safely(tmp_path: Path) -> None:
    database = Database(tmp_path / "future.sqlite3")
    conn = database.connect()
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (999, iso(utcnow())))
    with pytest.raises(SchemaTooNewError):
        database.migrate()
    database.close()


def test_transaction_rolls_back_on_error(db: Database) -> None:
    with pytest.raises(RuntimeError), db.transaction() as conn:
        conn.execute(
            "INSERT INTO namespaces (name, kind, created_at) VALUES (?, ?, ?)",
            ("rolled-back", "shared", iso(utcnow())),
        )
        raise RuntimeError("abort")
    count = db.connect().execute("SELECT COUNT(*) AS n FROM namespaces").fetchone()["n"]
    assert count == 0


def test_transaction_commits(db: Database) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO namespaces (name, kind, created_at) VALUES (?, ?, ?)",
            ("shared", "shared", iso(utcnow())),
        )
    count = db.connect().execute("SELECT COUNT(*) AS n FROM namespaces").fetchone()["n"]
    assert count == 1


def test_lock_file_rejected_in_same_process(tmp_path: Path) -> None:
    path = tmp_path / "writer.lock"
    with lock_file(path), pytest.raises(DatabaseLockedError), lock_file(path):
        pytest.fail("second lock must not be acquired")


def test_lock_file_rejected_in_second_process(tmp_path: Path) -> None:
    path = tmp_path / "writer.lock"
    script = (
        "import sys\n"
        "from knowlage_mcp.db import DatabaseLockedError, lock_file\n"
        "try:\n"
        f"    with lock_file({str(path)!r}):\n"
        "        pass\n"
        "except DatabaseLockedError:\n"
        "    print('locked')\n"
        "    sys.exit(0)\n"
        "sys.exit(3)\n"
    )
    with lock_file(path):
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert completed.returncode == 0, completed.stderr
    assert "locked" in completed.stdout


def test_backup_and_integrity(db: Database, tmp_path: Path) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO namespaces (name, kind, created_at) VALUES (?, ?, ?)",
            ("shared", "shared", iso(utcnow())),
        )
    backup_path = db.backup_to(tmp_path / "snapshot.sqlite3")
    assert backup_path.is_file()
    backup = sqlite3.connect(backup_path)
    try:
        assert backup.execute("SELECT COUNT(*) FROM namespaces").fetchone()[0] == 1
    finally:
        backup.close()
    assert db.integrity_check() == "ok"


def test_utc_helpers_roundtrip() -> None:
    now = utcnow()
    later = now + timedelta(seconds=1)
    assert parse_iso(iso(now)) == now
    assert parse_iso(iso(later)) > parse_iso(iso(now))
    assert iso(now).endswith("Z")


def test_upgrade_v1_database_to_current_version(tmp_path: Path) -> None:
    path = tmp_path / "v1.sqlite3"
    database = Database(path)
    conn = database.connect()
    conn.executescript(MIGRATIONS[0][2])
    conn.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
        (1, iso(utcnow())),
    )
    assert database.schema_version() == 1
    assert database.migrate() == MAX_VERSION
    assert database.schema_version() == MAX_VERSION
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"index_generations", "entry_index_state", "extraction_proposals"} <= tables
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    database.close()


def _evidence_name_column(conn: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in conn.execute("PRAGMA table_info(evidence_objects)")}


def test_migration_3_adds_evidence_name_to_an_existing_database(tmp_path: Path) -> None:
    """A database created before the change upgrades in place without data loss."""
    path = tmp_path / "v2.sqlite3"
    legacy = Database(path)
    conn = legacy.connect()
    legacy_scripts = [(version, script) for version, _, script in MIGRATIONS if version < 3]
    for version, script in legacy_scripts:
        conn.executescript(script)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, iso(utcnow())),
        )
    assert "name" not in _evidence_name_column(conn)
    conn.execute(
        "INSERT INTO evidence_objects "
        "(evidence_id, sha256, size_bytes, media_type, storage_path, redacted, created_at, revision_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
        ("ev_legacy", "legacy", 12, "text/plain", "le/ga/legacy", 0, iso(utcnow())),
    )
    assert legacy.schema_version() == legacy_scripts[-1][0]
    legacy.close()

    upgraded = Database(path)
    assert upgraded.migrate() == MAX_VERSION
    conn = upgraded.connect()
    assert "name" in _evidence_name_column(conn)
    row = conn.execute("SELECT evidence_id, name FROM evidence_objects").fetchone()
    assert row is not None
    assert row["evidence_id"] == "ev_legacy"
    assert row["name"] is None
    conn.execute("UPDATE evidence_objects SET name = ? WHERE evidence_id = ?", ("named", "ev_legacy"))
    assert conn.execute("SELECT name FROM evidence_objects").fetchone()["name"] == "named"
    upgraded.close()


def test_migration_3_adds_evidence_name_to_a_fresh_database(db: Database) -> None:
    assert "name" in _evidence_name_column(db.connect())


def test_migration_v2_enforces_foreign_keys_and_cascades(db: Database) -> None:
    now = iso(utcnow())
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO namespaces (name, kind, created_at) VALUES (?, ?, ?)",
            ("shared", "shared", now),
        )
        conn.execute(
            "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id) VALUES (?, ?, ?, ?)",
            ("entry-1", "shared", now, "agent-1"),
        )
        conn.execute(
            "INSERT INTO entry_revisions ("
            "revision_id, entry_id, kind, title, claim, observed_at, author_agent_id, "
            "author_root_id, source_role, evidence_class, lifecycle, content_hash, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "rev-1",
                "entry-1",
                "note",
                "title",
                "claim",
                now,
                "agent-1",
                "agent-1",
                "agent",
                "unverified",
                "candidate",
                "hash",
                now,
            ),
        )
        conn.execute(
            "INSERT INTO index_generations "
            "(generation_id, backend, model, dimensions, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("gen-1", "qdrant", "m", 8, "ready", now, now),
        )
        conn.execute(
            "INSERT INTO entry_index_state (generation_id, revision_id, backend, content_hash, indexed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("gen-1", "rev-1", "qdrant", "hash", now),
        )
        conn.execute(
            "INSERT INTO extraction_proposals "
            "(proposal_id, entry_id, revision_id, extractor, relation, subject, object, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("proposal-1", "entry-1", "rev-1", "graphiti", "causes", "a", "b", "detail", now),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO entry_index_state (generation_id, revision_id, backend, content_hash, indexed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("missing", "rev-1", "qdrant", "hash", now),
        )
    with db.transaction() as conn:
        conn.execute("DELETE FROM entry_revisions WHERE revision_id = ?", ("rev-1",))
    assert conn.execute("SELECT COUNT(*) FROM entry_index_state").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM extraction_proposals").fetchone()[0] == 0
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_v2_generation_states_are_constrained(db: Database) -> None:
    conn = db.connect()
    now = iso(utcnow())
    values = ("gen", "qdrant", "model", 8, "bogus", now, now)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO index_generations "
            "(generation_id, backend, model, dimensions, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            values,
        )
