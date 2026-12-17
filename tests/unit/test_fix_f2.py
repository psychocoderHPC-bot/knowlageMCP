# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for retrieval, compact snapshot, cursor, and ACL fixes."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.db import Database, iso
from knowlage_mcp.integrations.base import VectorHit
from knowlage_mcp.models import (
    EntryPayload,
    ErrorCode,
    Kind,
    Lifecycle,
    ProvenanceRef,
    RecordRequest,
    Scope,
    SearchFilters,
    SearchRequest,
    ServiceError,
    SessionInfo,
)
from knowlage_mcp.retrieval import (
    FindRelatedRequest,
    RetrievalManager,
    RetrievalMode,
    SearchCompactRequest,
)


def _record(
    env: ServiceEnv,
    session: SessionInfo,
    claim: str,
    *,
    namespace: str = "shared",
    title: str | None = None,
    kind: Kind = Kind.OBSERVATION,
    scope: Scope | None = None,
    tags: Sequence[str] = (),
    conditions: str | None = None,
    expected_result: str | None = None,
    limitations: str | None = None,
    valid_from: datetime | None = None,
    valid_until: datetime | None = None,
    provenance: Sequence[ProvenanceRef] = (),
) -> Any:
    return env.service.record(
        session,
        RecordRequest(
            namespace=namespace,
            entry=EntryPayload(
                kind=kind,
                title=title or f"title {claim[:40]}",
                claim=claim,
                scope=scope or Scope(),
                tags=tuple(tags),
                conditions=conditions,
                expected_result=expected_result,
                limitations=limitations,
                valid_from=valid_from,
                valid_until=valid_until,
                provenance=tuple(provenance),
            ),
        ),
    )


class _Embedding:
    available = True
    model = "fix-f2"
    dimensions = 4

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


class _Vector:
    available = True
    generation_id = ""

    def __init__(self, hits: Sequence[VectorHit], on_search: Callable[[], None] | None = None) -> None:
        self._hits = list(hits)
        self._on_search = on_search

    def search(
        self,
        vector: Sequence[float],
        *,
        limit: int,
        namespaces: Sequence[str],
        allow_candidates: bool = False,
    ) -> list[VectorHit]:
        del vector, limit, namespaces, allow_candidates
        if self._on_search is not None:
            self._on_search()
        return list(self._hits)


class _Reranker:
    available = False


class _Registry:
    enabled = True

    def __init__(self, vector: _Vector) -> None:
        self.embedding = _Embedding()
        self.vector = vector
        self.reranker = _Reranker()


def _enable_fake_hybrid(env: ServiceEnv, vector: _Vector) -> None:
    env.service.config.integrations.enabled = True
    env.service.config.integrations.embedding.provider = "hash"
    env.service.config.integrations.embedding.dimensions = 4
    env.service.config.integrations.vector.backend = "qdrant"
    env.service.config.integrations.vector.vector_size = 4
    env.service.config.integrations.vector.hybrid = True
    env.service.retrieval.integrations = _Registry(vector)


def test_F2_contradiction_ids_are_filtered_by_readable_namespaces(env: ServiceEnv) -> None:
    writer = env.session(env.register(label="writer"))
    reader = env.session(env.register(label="reader"))
    env.service.namespace_create("f2secretns", kind="shared")
    env.service.grants_add(writer.agent_id, "f2secretns", "contributor")
    base = _record(
        env,
        writer,
        "F2ACL base claim makes the build green",
        title="F2ACL base",
    )
    secret = _record(
        env,
        writer,
        "F2ACL secret contradiction makes the build red",
        namespace="f2secretns",
        title="F2ACL secret",
        provenance=(ProvenanceRef(to_revision_id=base.entry.revision_id, relation="contradicts"),),
    )

    reader_detail = env.service.get_entry(reader, base.entry.entry_id, base.entry.revision_id)
    assert secret.entry.revision_id not in reader_detail.contradictions
    assert secret.entry.revision_id not in json.dumps(
        reader_detail.model_dump(mode="json"), ensure_ascii=False
    )
    assert not any(secret.entry.revision_id in warning for warning in reader_detail.warnings)

    writer_detail = env.service.get_entry(writer, base.entry.entry_id, base.entry.revision_id)
    assert secret.entry.revision_id in writer_detail.contradictions

    reader_search = env.service.search(
        reader,
        SearchRequest(query="F2ACL base claim", filters=SearchFilters(namespace="shared")),
    )
    assert reader_search.results
    reader_payload = json.dumps(reader_search.model_dump(mode="json"), ensure_ascii=False)
    assert secret.entry.revision_id not in reader_payload
    assert all(secret.entry.revision_id not in item.contradictions for item in reader_search.results)
    assert all(secret.entry.revision_id not in " ".join(item.warnings) for item in reader_search.results)

    writer_search = env.service.search(
        writer,
        SearchRequest(query="F2ACL base claim", filters=SearchFilters(namespace="shared")),
    )
    assert any(secret.entry.revision_id in item.contradictions for item in writer_search.results)

    related = env.service.retrieval.find_related(
        reader,
        FindRelatedRequest(namespace="shared", claim="F2ACL base claim altered wording"),
    )
    related_payload = json.dumps(related.model_dump(mode="json"), ensure_ascii=False)
    assert secret.entry.revision_id not in related_payload
    assert all(hint.kind != "conflict" for hint in related.hints)

    compact = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="F2ACL base claim", max_results=5, max_bytes=2400),
    )
    compact_payload = json.dumps(compact.model_dump(mode="json"), ensure_ascii=False)
    assert secret.entry.revision_id not in compact_payload
    assert all(secret.entry.revision_id not in " ".join(item.warnings) for item in compact.results)


def test_F2_search_compact_rechecks_acl_after_semantic_call(env: ServiceEnv) -> None:
    target = env.service.memory_add(
        namespace="shared",
        kind="observation",
        text="F2SNAP target claim must disappear after revocation",
        title="F2SNAP target",
    )
    reader = env.session(env.register(label="reader"))

    def revoke() -> None:
        with env.db.transaction() as conn:
            conn.execute(
                "UPDATE grants SET revoked_at = ? WHERE agent_id = ?",
                (iso(env.service._now()), reader.agent_id),
            )

    _enable_fake_hybrid(
        env,
        _Vector(
            [VectorHit(entry_id=target.entry.entry_id, revision_id=target.entry.revision_id, score=0.99)],
            on_search=revoke,
        ),
    )
    response = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="F2SNAP target claim", max_results=5, max_bytes=2400),
    )
    assert response.results == ()
    serialized = json.dumps(response.model_dump(mode="json"), ensure_ascii=False)
    assert "F2SNAP" not in serialized
    assert target.entry.entry_id not in serialized
    assert target.entry.revision_id not in serialized


def test_F2_get_context_rechecks_retraction_and_watermark_in_snapshot(env: ServiceEnv) -> None:
    target = env.service.memory_add(
        namespace="shared",
        kind="observation",
        text="F2CONTEXT target claim retracted during semantic call",
        title="F2CONTEXT target",
    )
    reader = env.session(env.register(label="reader"))
    retracted = {"done": False}

    def retract() -> None:
        if not retracted["done"]:
            env.service.memory_retract(target.entry.entry_id, "retracted during semantic call")
            retracted["done"] = True

    _enable_fake_hybrid(
        env,
        _Vector(
            [VectorHit(entry_id=target.entry.entry_id, revision_id=target.entry.revision_id, score=0.99)],
            on_search=retract,
        ),
    )
    bundle = env.service.retrieval.get_context(
        reader,
        "F2CONTEXT target claim",
        mode=RetrievalMode.IMMEDIATE,
        format="compact",
        max_bytes=2000,
    )
    assert retracted["done"] is True
    assert bundle.results == ()
    serialized = json.dumps(bundle.model_dump(mode="json"), ensure_ascii=False)
    assert "F2CONTEXT" not in serialized
    assert target.entry.revision_id not in serialized
    changes = env.service.knowledge.changes_since(reader, bundle.watermark)
    assert all(event.revision_id != target.entry.revision_id for event in changes.events)


def test_F2_get_context_rechecks_acl_after_semantic_call(env: ServiceEnv) -> None:
    target = env.service.memory_add(
        namespace="shared",
        kind="observation",
        text="F2CTXREVOKE target claim must disappear after revocation",
        title="F2CTXREVOKE target",
    )
    reader = env.session(env.register(label="reader"))

    def revoke() -> None:
        with env.db.transaction() as conn:
            conn.execute(
                "UPDATE grants SET revoked_at = ? WHERE agent_id = ?",
                (iso(env.service._now()), reader.agent_id),
            )

    _enable_fake_hybrid(
        env,
        _Vector(
            [
                VectorHit(
                    entry_id=target.entry.entry_id,
                    revision_id=target.entry.revision_id,
                    score=0.99,
                )
            ],
            on_search=revoke,
        ),
    )
    bundle = env.service.retrieval.get_context(
        reader,
        "F2CTXREVOKE target claim",
        mode=RetrievalMode.IMMEDIATE,
        format="compact",
        max_bytes=2000,
    )
    assert bundle.results == ()
    serialized = json.dumps(bundle.model_dump(mode="json"), ensure_ascii=False)
    assert "F2CTXREVOKE" not in serialized
    assert target.entry.revision_id not in serialized


def test_F2_legacy_sql_filters_before_limit(env: ServiceEnv) -> None:
    session = env.session(env.register(label="recorder"))
    for index in range(10):
        if index % 3 == 0:
            _record(
                env,
                session,
                f"F2FILTER loudly matching distractor {index} F2FILTER F2FILTER",
                title=f"F2FILTER F2FILTER distractor {index}",
                kind=Kind.INSTRUCTION,
                scope=Scope(repository="f2repo"),
                tags=("f2tag",),
            )
        elif index % 3 == 1:
            _record(
                env,
                session,
                f"F2FILTER loudly matching distractor {index} F2FILTER F2FILTER",
                title=f"F2FILTER F2FILTER distractor {index}",
                kind=Kind.OBSERVATION,
                scope=Scope(repository="otherrepo"),
                tags=("f2tag",),
            )
        else:
            _record(
                env,
                session,
                f"F2FILTER loudly matching distractor {index} F2FILTER F2FILTER",
                title=f"F2FILTER F2FILTER distractor {index}",
                kind=Kind.OBSERVATION,
                scope=Scope(repository="f2repo"),
                tags=("othertag",),
            )
    target = _record(
        env,
        session,
        "F2FILTER matching target",
        title="F2FILTER target",
        kind=Kind.OBSERVATION,
        scope=Scope(repository="f2repo"),
        tags=("f2tag",),
    )
    response = env.service.search(
        session,
        SearchRequest(
            query="F2FILTER matching",
            filters=SearchFilters(
                namespace="shared",
                kinds=(Kind.OBSERVATION,),
                lifecycle=(Lifecycle.CANDIDATE,),
                tags=("f2tag",),
                scope=Scope(repository="f2repo"),
            ),
            max_results=1,
            max_bytes=4000,
        ),
    )
    assert [item.revision_id for item in response.results] == [target.entry.revision_id]


def test_F2_legacy_dedupe_preserves_semantic_identity(env: ServiceEnv) -> None:
    session = env.session(env.register(label="recorder"))
    entries: list[Any] = []
    variants = [
        {"conditions": "gcc-15"},
        {"conditions": "clang-18"},
        {"expected_result": "build succeeds"},
        {"expected_result": "build fails"},
        {"limitations": "only sm_90"},
        {"limitations": "only sm_80"},
        {"valid_until": datetime.fromtimestamp(env.clock.now + 500.0, UTC)},
        {"valid_until": datetime.fromtimestamp(env.clock.now + 900.0, UTC)},
    ]
    for index, variant in enumerate(variants):
        entries.append(
            _record(
                env,
                session,
                "F2DEDUPE shared claim",
                title=f"F2DEDUPE title {index}",
                kind=Kind.OBSERVATION,
                scope=Scope(repository="f2repo"),
                **variant,
            )
        )
    response = env.service.search(
        session,
        SearchRequest(query="F2DEDUPE shared claim", max_results=10, max_bytes=8000),
    )
    returned = {item.revision_id for item in response.results}
    assert {entry.entry.revision_id for entry in entries} <= returned
    assert len(response.results) >= len(entries)


def test_F2_skipped_compact_results_are_deferred_into_cursor(env: ServiceEnv) -> None:
    for index in range(3):
        env.service.memory_add(
            namespace="shared",
            kind="observation",
            text=(f"F2PAGINGSKIP result {index} " + ("padding words " * 40)),
            title=f"F2PAGINGSKIP {index}",
        )
    reader = env.session(env.register(label="reader"))
    first = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="F2PAGINGSKIP result", max_results=5, max_bytes=750),
    )
    # The tight budget must skip at least one result, and skipped IDs must
    # remain reachable through the expiring snapshot cursor.
    assert len(first.results) < 3
    assert first.next_cursor is not None
    seen: set[str] = {item.revision_id for item in first.results}
    cursor = first.next_cursor
    pages = 0
    while cursor is not None:
        pages += 1
        assert pages <= 10
        page = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(
                query="F2PAGINGSKIP result",
                max_results=5,
                max_bytes=750,
                cursor=cursor,
            ),
        )
        seen.update(item.revision_id for item in page.results)
        cursor = page.next_cursor
    all_ids = {
        str(row["revision_id"])
        for row in env.db.connect()
        .execute(
            "SELECT r.revision_id FROM entry_revisions r "
            "JOIN discovery d ON d.revision_id = r.revision_id "
            "WHERE d.namespace = 'shared' AND r.claim LIKE 'F2PAGINGSKIP%'"
        )
        .fetchall()
    }
    assert len(all_ids) == 3
    assert seen == all_ids


def test_F2_page_snapshots_persist_restart_and_serialize_consumption(env: ServiceEnv) -> None:
    for index in range(3):
        env.service.memory_add(
            namespace="shared",
            kind="observation",
            text=f"F2PERSIST entry {index}",
            title=f"F2PERSIST {index}",
        )
    reader = env.session(env.register(label="reader"))
    first = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="F2PERSIST", max_results=1, max_bytes=1800),
    )
    assert first.next_cursor is not None
    conn = env.db.connect()
    row = conn.execute(
        "SELECT handle_id, agent_id, query_hash, revision_ids, offset, created_at, expires_at "
        "FROM page_snapshots WHERE handle_id = ?",
        (first.next_cursor,),
    ).fetchone()
    assert row is not None
    assert row["agent_id"] == reader.agent_id
    assert json.loads(str(row["revision_ids"]))
    assert int(row["offset"]) == 0

    # A fresh manager with no process-local state continues from SQLite.
    restarted = RetrievalManager(
        env.config,
        env.db,
        clock=env.clock,
        integrations=env.service.integrations,
    )
    second = restarted.search_compact(
        reader,
        SearchCompactRequest(
            query="F2PERSIST",
            max_results=1,
            max_bytes=1800,
            cursor=first.next_cursor,
        ),
    )
    assert second.results
    with pytest.raises(ServiceError) as excinfo:
        restarted.search_compact(
            reader,
            SearchCompactRequest(
                query="F2PERSIST",
                max_results=1,
                max_bytes=1800,
                cursor=first.next_cursor,
            ),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART

    # Concurrent consumption is serialized: exactly one caller may consume it.
    third = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="F2PERSIST", max_results=1, max_bytes=1800),
    )
    assert third.next_cursor is not None
    barrier = threading.Barrier(2)
    outcomes: list[Any] = []
    lock = threading.Lock()

    def consume() -> None:
        local_db = Database(env.config.storage.database)
        try:
            manager = RetrievalManager(env.config, local_db, clock=env.clock)
            barrier.wait(timeout=5)
            try:
                result = manager.search_compact(
                    reader,
                    SearchCompactRequest(
                        query="F2PERSIST",
                        max_results=1,
                        max_bytes=1800,
                        cursor=third.next_cursor,
                    ),
                )
                outcome: Any = result
            except ServiceError as exc:
                outcome = exc.code
            with lock:
                outcomes.append(outcome)
        finally:
            local_db.close()

    threads = [threading.Thread(target=consume) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(outcomes) == 2
    success = [item for item in outcomes if not isinstance(item, ErrorCode)]
    restarts = [item for item in outcomes if item is ErrorCode.CURSOR_RESTART]
    assert len(success) == 1
    assert len(restarts) == 1


def test_F2_page_snapshots_are_bounded_and_expire(tmp_path: Path) -> None:
    env = build_env(tmp_path, retrieval={"page_cursor_max": 1})
    try:
        for index in range(3):
            env.service.memory_add(
                namespace="shared",
                kind="observation",
                text=f"F2BOUND entry {index}",
                title=f"F2BOUND {index}",
            )
        reader = env.session(env.register(label="reader"))
        first = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="F2BOUND", max_results=1, max_bytes=1800),
        )
        assert first.next_cursor is not None
        second = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="F2BOUND", max_results=1, max_bytes=1800),
        )
        assert second.next_cursor is not None
        count = env.db.connect().execute("SELECT COUNT(*) AS n FROM page_snapshots").fetchone()["n"]
        assert count <= 1
        with pytest.raises(ServiceError) as excinfo:
            env.service.retrieval.search_compact(
                reader,
                SearchCompactRequest(
                    query="F2BOUND",
                    max_results=1,
                    max_bytes=1800,
                    cursor=first.next_cursor,
                ),
            )
        assert excinfo.value.code is ErrorCode.CURSOR_RESTART
        env.clock.advance(3 * 3600)
        with pytest.raises(ServiceError) as excinfo:
            env.service.retrieval.search_compact(
                reader,
                SearchCompactRequest(
                    query="F2BOUND",
                    max_results=1,
                    max_bytes=1800,
                    cursor=second.next_cursor,
                ),
            )
        assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    finally:
        env.db.close()
