# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for schema-4 healing of migration-4 objects."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from conftest import build_env
from knowlage_mcp.db import Database
from knowlage_mcp.migrations import (
    MAX_VERSION,
    V4_COLUMNS,
    V4_INDEXES,
    V4_TABLES,
    V4_VIEWS,
)


def _schema_objects(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    objects: dict[str, dict[str, str]] = {"table": {}, "view": {}, "index": {}}
    for row in conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view', 'index')"
    ).fetchall():
        kind = str(row["type"])
        if kind in objects:
            sql = row["sql"]
            objects[kind][str(row["name"])] = "" if sql is None else str(sql)
    return objects


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_fresh_migration_4_contains_all_supplemental_objects(tmp_path: Path) -> None:
    database = Database(tmp_path / "fresh.sqlite3")
    try:
        assert database.migrate() == MAX_VERSION == 4
        conn = database.connect()
        objects = _schema_objects(conn)
        for name, _statement in V4_TABLES:
            assert name in objects["table"]
        for name, _statement in V4_VIEWS:
            assert name in objects["view"]
        for name, _statement in V4_INDEXES:
            assert name in objects["index"]
        for table, column, _statement in V4_COLUMNS:
            assert column in _columns(conn, table)
    finally:
        database.close()


def test_v4_heal_restores_missing_objects_before_index_rebuild(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        conn = env.db.connect()
        fresh = _schema_objects(conn)
        env.service.memory_add(
            namespace="shared",
            kind="observation",
            text="F8HEAL SimdPtr::shift identifier probe",
            title="F8HEAL SimdPtr::shift",
        )

        # Simulate an existing schema-4 database created before the
        # page_snapshots, performance-index, and identifier-table additions.
        for name, _statement in V4_INDEXES:
            conn.execute(f"DROP INDEX {name}")
        for name, _statement in V4_TABLES:
            conn.execute(f"DROP TABLE {name}")
        for name, _statement in V4_VIEWS:
            conn.execute(f"DROP VIEW {name}")

        damaged = _schema_objects(conn)
        for name, _statement in V4_TABLES:
            assert name not in damaged["table"]
        for name, _statement in V4_VIEWS:
            assert name not in damaged["view"]
        for name, _statement in V4_INDEXES:
            assert name not in damaged["index"]
        assert env.db.schema_version() == 4

        assert env.db.migrate() == MAX_VERSION == 4
        assert env.db.schema_version() == 4
        healed = _schema_objects(conn)
        for name, _statement in V4_TABLES:
            assert name in healed["table"]
            assert healed["table"][name] == fresh["table"][name]
        for name, _statement in V4_VIEWS:
            assert name in healed["view"]
            assert healed["view"][name] == fresh["view"][name]
        for name, _statement in V4_INDEXES:
            assert name in healed["index"]
            assert healed["index"][name] == fresh["index"][name]

        rebuilt = env.service.retrieval.index_rebuild()
        assert int(rebuilt["indexed"]) >= 1
        identifier_count = int(conn.execute("SELECT COUNT(*) AS n FROM entry_identifiers").fetchone()["n"])
        assert identifier_count >= 1

        # Heal is idempotent and preserves derived-index rows; a single missing
        # index is also recreated without touching the table contents.
        assert env.db.migrate() == MAX_VERSION == 4
        assert (
            int(conn.execute("SELECT COUNT(*) AS n FROM entry_identifiers").fetchone()["n"])
            == identifier_count
        )
        conn.execute("DROP INDEX idx_entry_identifiers_entry")
        assert env.db.migrate() == MAX_VERSION == 4
        assert "idx_entry_identifiers_entry" in _schema_objects(conn)["index"]
        assert (
            int(conn.execute("SELECT COUNT(*) AS n FROM entry_identifiers").fetchone()["n"])
            == identifier_count
        )
    finally:
        env.db.close()


def test_v4_heal_adds_missing_claim_norm_column(tmp_path: Path) -> None:
    database = Database(tmp_path / "legacy-column.sqlite3")
    try:
        assert database.migrate() == MAX_VERSION == 4
        conn = database.connect()
        # The discovery trigger references claim_norm, so remove it before
        # dropping the column to model a pre-reconcile schema-4 database.
        conn.execute("DROP TRIGGER entry_revisions_discovery_insert")
        conn.execute("ALTER TABLE discovery DROP COLUMN claim_norm")
        assert "claim_norm" not in _columns(conn, "discovery")

        assert database.migrate() == MAX_VERSION == 4
        assert "claim_norm" in _columns(conn, "discovery")
        assert database.integrity_check() == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        database.close()
