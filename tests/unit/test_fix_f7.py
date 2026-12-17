# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""F7 release-gap regressions: migration safety, summaries, gating, semantics."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.db import Database, MigrationError, iso, utcnow
from knowlage_mcp.migrations import MAX_VERSION, MIGRATIONS
from knowlage_mcp.models import (
    EntryPayload,
    ErrorCode,
    Kind,
    RecordRequest,
    Scope,
    SearchRequest,
    ServiceError,
)
from knowlage_mcp.retrieval import SearchCompactRequest
from knowlage_mcp.topics import GetTopicRequest, TopicManager

REPO_ROOT = Path(__file__).resolve().parents[2]
COUNTER = 0


def _load_runner() -> Any:
    benchmarks = REPO_ROOT / "benchmarks"
    inserted = False
    if str(benchmarks) not in sys.path:
        sys.path.insert(0, str(benchmarks))
        inserted = True
    try:
        spec = importlib.util.spec_from_file_location(
            "f7_run_memory_acceptance", benchmarks / "run_memory_acceptance.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if inserted:
            sys.path.remove(str(benchmarks))


def _key(label: str) -> str:
    global COUNTER
    COUNTER += 1
    return f"fix-f7-{label}-{COUNTER}"


def _operator(env: ServiceEnv) -> Any:
    registration = env.register(label="operator")
    session = env.service.authenticate(registration.session_token)
    request = env.service.request_mentor(session, "shared", ["operator"])
    env.service.approve(request.request_id, role="operator", namespace="shared")
    return env.service.authenticate(registration.session_token)


def _publish(
    env: ServiceEnv,
    operator: Any,
    claim: str,
    *,
    title: str | None = None,
    conditions: str | None = None,
    tags: Sequence[str] = (),
    scope: Scope | None = None,
    valid_until: datetime | None = None,
) -> Any:
    return env.service.record(
        operator,
        RecordRequest(
            namespace="shared",
            entry=EntryPayload(
                kind=Kind.OBSERVATION,
                title=title or f"title {claim[:48]}",
                claim=claim,
                conditions=conditions,
                tags=tuple(tags),
                scope=scope or Scope(),
                valid_until=valid_until,
            ),
        ),
    )


def _reader(env: ServiceEnv) -> Any:
    return env.session(env.register(label="reader"))


def _compact(env: ServiceEnv, reader: Any, query: str, **kwargs: Any) -> Any:
    return env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query=query, **kwargs),
    )


# -- F5b related-entry precision semantics --------------------------------


class _StubSurface:
    def __init__(self, results_by_query: dict[str, list[dict[str, Any]]]) -> None:
        self.results_by_query = results_by_query
        self.calls = 0

    def call_envelope(self, tool: str, args: dict[str, Any], token: str | None) -> dict[str, Any]:
        assert tool == "search_compact"
        assert token == "reader-token"
        self.calls += 1
        query = str(args["query"])
        return {
            "ok": True,
            "data": {
                "results": self.results_by_query.get(query, []),
                "incomplete": False,
                "next_cursor": None,
            },
        }


def _seeded_row(row_id: str, role: int = 0) -> dict[str, Any]:
    return {
        "row_id": row_id,
        "entry_id": f"ent_{row_id}",
        "revision_id": f"rev_{row_id}",
        "lifecycle": "published",
        "evidence_class": "operator_confirmed",
        "namespace": "shared",
        "tier_role": role,
        "target_split": "held-out",
    }


def _result(row_id: str, *, include_revision: bool = True, entry_id: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "entry_id": entry_id or f"ent_{row_id}",
        "lifecycle": "published",
        "evidence_class": "operator_confirmed",
        "namespace": "shared",
        "warnings": [],
    }
    if include_revision:
        result["revision_id"] = f"rev_{row_id}"
    return result


def _f5b_query(
    query_id: str,
    text: str,
    *,
    expected: Sequence[str],
    related: Sequence[str],
) -> dict[str, Any]:
    return {
        "id": query_id,
        "split": "held-out",
        "family": "heldout.near_duplicate",
        "category": "near_duplicate",
        "query": text,
        "mode": "verified",
        "filters": {},
        "answerable": True,
        "expected_entry_ids": list(expected),
        "expected_roles": {entry_id: "published" for entry_id in expected},
        "forbidden_entry_ids": [],
        "related_entry_ids": list(related),
        "expects_pending_warning": False,
    }


def test_f5b_related_entry_ids_count_for_precision_not_recall() -> None:
    runner = _load_runner()
    seeded = {row_id: _seeded_row(row_id) for row_id in ("gold", "related", "unrelated", "extra")}
    # Row "extra" is intentionally absent from seeded for the missing-related check.
    del seeded["extra"]
    revision_map = runner._resolve_revision_map(seeded)
    queries = [
        _f5b_query(
            "q1",
            "gold-related-unrelated",
            expected=["gold"],
            related=["related"],
        ),
        _f5b_query(
            "q2",
            "related-only",
            expected=["gold"],
            related=["related"],
        ),
        _f5b_query(
            "q3",
            "unrelated-only",
            expected=["gold"],
            related=["related"],
        ),
        _f5b_query(
            "q4",
            "id-fallback-and-missing-related",
            expected=["gold"],
            related=["related", "extra"],
        ),
    ]
    surface = _StubSurface(
        {
            "gold-related-unrelated": [
                _result("gold"),
                _result("related"),
                _result("unrelated"),
            ],
            "related-only": [_result("related")],
            "unrelated-only": [_result("unrelated")],
            # Identity resolution falls back to entry_id when revision_id is absent.
            "id-fallback-and-missing-related": [
                _result("gold", include_revision=False, entry_id="gold"),
                _result("related", include_revision=False, entry_id="related"),
            ],
        }
    )
    state = runner._evaluate_split(
        surface,
        "reader-token",
        queries,
        seeded,
        revision_map,
        {"shared"},
    )
    summary = runner._summarize_eval(state)
    assert surface.calls == 4
    assert summary["answerable_queries"] == 4
    assert summary["recall_at_5"] == round((1.0 + 0.0 + 0.0 + 1.0) / 4, 4)
    # Precision: q1 2/3, q2 1/1 (related is judged relevant), q3 0/1, q4 2/2.
    expected_precision = (2 / 3 + 1.0 + 0.0 + 1.0) / 4
    assert summary["precision_at_5"] == round(expected_precision, 4)
    assert summary["precision_at_5_micro"] == round(5 / 7, 4)
    assert summary["related_entry_hits"] == 3
    assert summary["missed_queries_by_category"] == {"near_duplicate": 2}
    assert summary["failure_counts"].get("missing_related_entry") == 1
    assert summary["failure_samples"]["missing_related_entry"] == ["q4:['extra']"]


# -- F5 identifier gating edge cases --------------------------------------


def test_f5_identifier_df_boundary_and_conditions_only_exact_match(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        common = "PROJF7-00000001"
        published = [
            _publish(
                env,
                operator,
                f"{common} shared component finding row {index}",
                title=f"{common} row {index}",
            )
            for index in range(8)
        ]
        assert published and all(item.entry.revision_id for item in published)
        conn = env.db.connect()
        token = common.casefold()
        assert env.service.retrieval._distinctive_identifiers(conn, {token}) == {token}

        _publish(
            env,
            operator,
            f"{common} shared component finding row 9",
            title=f"{common} row 9",
        )
        assert env.service.retrieval._distinctive_identifiers(conn, {token}) == set()

        # A common identifier-only query must not be marked as an exact anchor.
        reader = _reader(env)
        common_legacy = env.service.search(
            reader,
            SearchRequest(query=common, max_results=5, max_bytes=4000),
        )
        assert all(
            "exact identifier match" not in reason
            for item in common_legacy.results
            for reason in item.selection_reasons
        )

        gold = _publish(
            env,
            operator,
            "Conditions field carries the unique symbol",
            title="F7 conditions only gold",
            conditions="requires SimdPtr::shift.",
        )
        # Lowercase query with trailing prose punctuation still resolves the
        # identifier token and matches only the conditions-backed gold row.
        exact = _compact(env, reader, "simdptr::shift,")
        assert [item.revision_id for item in exact.results] == [gold.entry.revision_id]
        legacy = env.service.search(
            reader,
            SearchRequest(query="simdptr::shift,", max_results=5, max_bytes=4000),
        )
        assert [item.revision_id for item in legacy.results] == [gold.entry.revision_id]
        assert "exact identifier match" in legacy.results[0].selection_reasons

        near_common = _compact(env, reader, common)
        assert all(item.revision_id != gold.entry.revision_id for item in near_common.results)
    finally:
        env.db.close()


# -- Summary invalidation: hard expiry and reader grant expiry ------------


def test_topic_summary_hard_expiry_and_reader_grant_expiry(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        now = env.service._now()
        expiry = now + timedelta(seconds=3600)
        write = _publish(
            env,
            operator,
            "TOPICF7EXPIRY complete claim for summary",
            title="TOPICF7EXPIRY title",
            valid_until=expiry,
        )
        revision_id = write.entry.revision_id
        topics = TopicManager(env.config, env.db, env.service.knowledge, env.clock)
        with env.db.transaction() as conn:
            topics.link_revision(conn, "shared", revision_id, ["project/f7-expiry"], now)
        topic_id = str(
            env.db.connect()
            .execute("SELECT topic_id FROM topics WHERE namespace = 'shared' AND slug = 'project/f7-expiry'")
            .fetchone()["topic_id"]
        )
        rebuilt = topics.rebuild_topic(topic_id, "shared", worker_owner="worker-f7")
        assert rebuilt["generation"] >= 1
        generation = rebuilt["generation"]

        expiring_registration = env.register(label="expiring-reader")
        expiring_reader = env.session(expiring_registration)
        reader_registration = env.register(label="steady-reader")
        reader = env.session(reader_registration)
        view = topics.get_topic(
            reader, GetTopicRequest(namespace="shared", slug="project/f7-expiry", max_bytes=2400)
        )
        assert any("TOPICF7EXPIRY" in statement.statement for statement in view.statements)

        # Expire the reader grant; the summary and its sources must not leak.
        grant_expiry = now + timedelta(seconds=60)
        with env.db.transaction() as conn:
            updated = conn.execute(
                "UPDATE grants SET expires_at = ? WHERE agent_id = ? AND namespace = 'shared'",
                (iso(grant_expiry), expiring_registration.agent_id),
            ).rowcount
        assert updated >= 1
        env.clock.advance(61)
        with pytest.raises(ServiceError) as denied:
            topics.get_topic(
                expiring_reader,
                GetTopicRequest(namespace="shared", slug="project/f7-expiry", max_bytes=2400),
            )
        assert denied.value.code is ErrorCode.FORBIDDEN
        assert "TOPICF7EXPIRY" not in str(denied.value)

        # Advance past the source's hard expiry. get_topic drops the line at
        # read time without serving it and surfaces stale warnings without
        # mutating the generation on a read.
        env.clock.advance(3600)
        expired = topics.get_topic(
            reader, GetTopicRequest(namespace="shared", slug="project/f7-expiry", max_bytes=2400)
        )
        assert expired.statements == ()
        assert expired.generation == generation
        assert any("stale" in warning for warning in expired.warnings)
        assert "TOPICF7EXPIRY" not in json.dumps(expired.model_dump(mode="json"))

        # A rebuild after expiry omits the expired source and advances generation.
        rebuild_after = topics.rebuild_topic(
            topic_id,
            "shared",
            worker_owner="worker-f7",
            expected_generation=generation,
        )
        assert rebuild_after["generation"] == generation + 1
        assert rebuild_after["lines"] == 0
        after_rebuild = topics.get_topic(
            reader, GetTopicRequest(namespace="shared", slug="project/f7-expiry", max_bytes=2400)
        )
        assert after_rebuild.statements == ()
        assert after_rebuild.generation == generation + 1
        assert any("stale" in warning for warning in after_rebuild.warnings)
        assert "TOPICF7EXPIRY" not in json.dumps(after_rebuild.model_dump(mode="json"))
    finally:
        env.db.close()


# -- Migration 4 fault injection and WAL crash recovery -------------------


def _build_v3_database(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    database = Database(path)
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
        "VALUES ('agt_f7', 'agt_f7', 'self', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO grants (grant_id, agent_id, namespace, role, created_at) "
        "VALUES ('gnt_f7', 'agt_f7', 'shared', 'contributor', ?)",
        (now,),
    )

    def entry(entry_id: str, current: str | None) -> None:
        conn.execute(
            "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, "
            "current_revision_id) VALUES (?, 'shared', ?, 'agt_f7', ?)",
            (entry_id, now, current),
        )

    def revision(
        revision_id: str,
        entry_id: str,
        *,
        lifecycle: str,
        prev: str | None = None,
        claim: str = "F7 fixture claim",
    ) -> None:
        conn.execute(
            """
            INSERT INTO entry_revisions
                (revision_id, entry_id, prev_revision_id, kind, title, claim, observed_at,
                 author_agent_id, author_root_id, source_role, evidence_class, lifecycle,
                 content_hash, created_at)
            VALUES (?, ?, ?, 'observation', ?, ?, ?, 'agt_f7', 'agt_f7',
                    'agent_interpretation', 'unverified', ?, ?, ?)
            """,
            (
                revision_id,
                entry_id,
                prev,
                f"title {revision_id}",
                claim,
                now,
                lifecycle,
                f"hash-{revision_id}",
                now,
            ),
        )

    entry("ent_base", "rev_base")
    revision("rev_base", "ent_base", lifecycle="published", claim="base claim")
    revision("rev_pending", "ent_base", lifecycle="candidate", prev="rev_base")
    conn.execute(
        "INSERT INTO review_jobs (job_id, entry_id, revision_id, state, priority, created_at) "
        "VALUES ('job_f7_pending', 'ent_base', 'rev_pending', 'queued', 0.0, ?)",
        (now,),
    )
    # Invalid current pointer quarantines the entry during backfill.
    entry("ent_bad", "rev_missing")
    revision("rev_bad", "ent_bad", lifecycle="candidate", claim="orphan current")
    database.close()
    return path


def _assert_v3_tables_absent(conn: sqlite3.Connection) -> None:
    tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not ({"revision_policy", "discovery", "quarantine_records", "entry_identifiers"} & tables)


def test_migration_4_disk_full_during_backfill_rolls_back_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _build_v3_database(tmp_path / "disk-full" / "v3.sqlite3")
    legacy = Database(path)
    try:
        assert legacy.schema_version() == 3
        legacy_conn = legacy.connect()
        before_counts = {
            table: int(legacy_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("entries", "entry_revisions", "review_jobs")
        }
    finally:
        legacy.close()

    import knowlage_mcp.knowledge as knowledge_module

    real_backfill = knowledge_module.backfill_persistence_v2

    def disk_full_after_writes(conn: sqlite3.Connection, at: datetime | None = None) -> None:
        real_backfill(conn, at)
        assert int(conn.execute("SELECT COUNT(*) FROM revision_policy").fetchone()[0]) > 0
        assert int(conn.execute("SELECT COUNT(*) FROM discovery").fetchone()[0]) > 0
        assert int(conn.execute("SELECT COUNT(*) FROM quarantine_records").fetchone()[0]) > 0
        raise sqlite3.OperationalError("database or disk is full secret-ghp_" + "a1" * 12)

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_module, "backfill_persistence_v2", disk_full_after_writes)
        failed = Database(path)
        try:
            with pytest.raises(MigrationError) as excinfo:
                failed.migrate()
            message = str(excinfo.value)
            assert "migration 4" in message.lower()
            assert "database or disk is full" in message.lower()
            assert "ghp_" not in message
            assert failed.schema_version() == 3
            conn = failed.connect()
            _assert_v3_tables_absent(conn)
            assert {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in before_counts
            } == before_counts
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert failed.integrity_check() == "ok"
        finally:
            failed.close()

    # Clean rerun succeeds and populates the backfilled tables completely.
    recovered = Database(path)
    try:
        assert recovered.migrate() == MAX_VERSION == 4
        conn = recovered.connect()
        assert recovered.schema_version() == 4
        revisions = int(conn.execute("SELECT COUNT(*) FROM entry_revisions").fetchone()[0])
        assert int(conn.execute("SELECT COUNT(*) FROM revision_policy").fetchone()[0]) == revisions
        assert int(conn.execute("SELECT COUNT(*) FROM discovery").fetchone()[0]) > 0
        assert int(conn.execute("SELECT COUNT(*) FROM quarantine_records").fetchone()[0]) > 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert recovered.integrity_check() == "ok"
        counts = {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("revision_policy", "discovery", "quarantine_records")
        }
        assert recovered.migrate() == MAX_VERSION
        assert {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in counts
        } == counts
    finally:
        recovered.close()


def test_interrupted_migration_process_recovers_wal_and_retries(tmp_path: Path) -> None:
    path = _build_v3_database(tmp_path / "interrupted" / "v3.sqlite3")
    script = textwrap.dedent(
        f"""
        import os
        from knowlage_mcp.db import Database
        import knowlage_mcp.knowledge as knowledge_module

        real_backfill = knowledge_module.backfill_persistence_v2

        def crash_after_writes(conn, at=None):
            real_backfill(conn, at)
            os._exit(23)

        knowledge_module.backfill_persistence_v2 = crash_after_writes
        database = Database({str(path)!r})
        database.migrate()
        os._exit(24)
        """
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")) if part
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 23, completed.stdout + completed.stderr

    # The crashed process left an uncommitted migration-4 transaction in WAL;
    # SQLite recovery discards it and the database remains a clean v3.
    recovered = Database(path)
    try:
        assert recovered.schema_version() == 3
        conn = recovered.connect()
        _assert_v3_tables_absent(conn)
        assert recovered.integrity_check() == "ok"
        assert recovered.migrate() == MAX_VERSION == 4
        revisions = int(conn.execute("SELECT COUNT(*) FROM entry_revisions").fetchone()[0])
        assert int(conn.execute("SELECT COUNT(*) FROM revision_policy").fetchone()[0]) == revisions
        assert int(conn.execute("SELECT COUNT(*) FROM discovery").fetchone()[0]) > 0
        assert int(conn.execute("SELECT COUNT(*) FROM quarantine_records").fetchone()[0]) > 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert recovered.integrity_check() == "ok"
    finally:
        recovered.close()
