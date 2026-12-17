# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Regression tests for the F5 retrieval quality, packing, and DFS fixes."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from conftest import ServiceEnv, build_env
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    Kind,
    Lifecycle,
    ProvenanceRef,
    RecordRequest,
    Scope,
    SearchFilters,
    SearchRequest,
)
from knowlage_mcp.retrieval import (
    SearchCompactRequest,
    _identifier_tokens,
)

_COUNTER = 0


def _key(label: str) -> str:
    global _COUNTER
    _COUNTER += 1
    return f"fix-f5-{label}-{_COUNTER}"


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
    kind: Kind = Kind.OBSERVATION,
) -> Any:
    return env.service.record(
        operator,
        RecordRequest(
            namespace="shared",
            entry=EntryPayload(
                kind=kind,
                title=title or f"title {claim[:48]}",
                claim=claim,
                conditions=conditions,
                tags=tuple(tags),
                scope=scope or Scope(),
            ),
        ),
    )


def _capture_candidate(
    env: ServiceEnv,
    session: Any,
    claim: str,
    *,
    title: str | None = None,
    tags: Sequence[str] = (),
    scope: Scope | None = None,
    provenance: Sequence[ProvenanceRef] = (),
    entry_id: str | None = None,
    expected_revision: str | None = None,
) -> Any:
    item_kwargs: dict[str, Any] = {
        "entry": EntryPayload(
            kind=Kind.OBSERVATION,
            title=title or f"title {claim[:48]}",
            claim=claim,
            tags=tuple(tags),
            scope=scope or Scope(),
            provenance=tuple(provenance),
        )
    }
    if entry_id is not None:
        item_kwargs["entry_id"] = entry_id
    if expected_revision is not None:
        item_kwargs["expected_revision"] = expected_revision
    result = env.service.capture_checkpoint(
        session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="fix_f5",
            idempotency_key=_key("capture"),
            items=(CheckpointItem(**item_kwargs),),
        ),
    )
    return result.items[0]


def _reader(env: ServiceEnv) -> Any:
    return env.session(env.register(label="reader"))


def _compact(env: ServiceEnv, reader: Any, query: str, **kwargs: Any) -> Any:
    return env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query=query, **kwargs),
    )


def test_identifier_table_exists_and_lookup_uses_primary_key(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        conn = env.db.connect()
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert "entry_identifiers" in tables
        plan = [
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT revision_id FROM entry_identifiers WHERE token = ?",
                ("ident-00000010",),
            ).fetchall()
        ]
        assert any("entry_identifiers" in line and "PRIMARY KEY" in line for line in plan), plan
        assert not any("SCAN entry_identifiers" in line for line in plan), plan
    finally:
        env.db.close()


def test_distinctive_identifier_gating_rejects_common_tokens_and_promotes_rare(
    tmp_path: Path,
) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        # More than the rare limit (8 at this corpus size) share the component tag.
        for index in range(12):
            _publish(
                env,
                operator,
                f"atlas-build fft plan generic row {index}",
                title=f"Generic atlas-build row {index}",
                tags=("atlas-build",),
            )
        gold = _publish(
            env,
            operator,
            "atlas-build fft plan policy top00000190 exact row",
            title="atlas-build fft plan policy top00000190",
            tags=("atlas-build", "gold"),
        )
        reader = _reader(env)
        query = "atlas-build fft plan policy top00000190"
        identifiers = _identifier_tokens(query)
        assert "atlas-build" in identifiers and "top00000190" in identifiers
        distinctive = env.service.retrieval._distinctive_identifiers(env.db.connect(), identifiers)
        assert "top00000190" in distinctive
        assert "atlas-build" not in distinctive

        response = _compact(env, reader, query)
        assert [item.revision_id for item in response.results] == [gold.entry.revision_id]

        # A query anchored only on the common component token must not mark
        # every atlas-build row as an exact identifier match in the legacy path.
        legacy = env.service.search(
            reader,
            SearchRequest(query="atlas-build", max_results=5, max_bytes=4000),
        )
        assert legacy.results
        assert all("exact identifier match" not in result.selection_reasons for result in legacy.results)
    finally:
        env.db.close()


def test_exact_identifier_excludes_tag_only_rows_and_matches_full_token(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        exact = _publish(
            env,
            operator,
            "Identifier IDENT-00000010 records the C++ SimdPtr::shift failure",
            title="IDENT-00000010 SimdPtr::shift",
            tags=("simd",),
        )
        sibling = _publish(
            env,
            operator,
            "Unrelated row IDENT-00000011 mentions a different identifier",
            title="IDENT-00000011 other",
        )
        tag_only = _publish(
            env,
            operator,
            "Row without the identifier token in its content",
            title="Generic tag-only row",
            tags=("IDENT-00000010", "SimdPtr::shift"),
        )
        reader = _reader(env)

        exact_response = _compact(env, reader, "IDENT-00000010")
        ids = {item.revision_id for item in exact_response.results}
        assert ids == {exact.entry.revision_id}
        assert sibling.entry.revision_id not in ids
        assert tag_only.entry.revision_id not in ids

        symbol_response = _compact(env, reader, "SimdPtr::shift")
        symbol_ids = {item.revision_id for item in symbol_response.results}
        assert symbol_ids == {exact.entry.revision_id}

        legacy = env.service.search(
            reader,
            SearchRequest(query="SimdPtr::shift", max_results=5, max_bytes=4000),
        )
        assert [item.revision_id for item in legacy.results] == [exact.entry.revision_id]
        assert "exact identifier match" in legacy.results[0].selection_reasons
    finally:
        env.db.close()


def test_verified_excludes_pending_candidate_and_immediate_keeps_it(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        for index in range(10):
            _publish(
                env,
                operator,
                f"atlas-build fft plan pending finding generic row {index}",
                title=f"atlas-build fft plan generic {index}",
            )
        author = env.session(env.register(label="author"))
        candidate = _capture_candidate(
            env,
            author,
            "atlas-build fft plan pending finding pend00000190 candidate finding",
            title="atlas-build fft plan pending finding pend00000190",
            tags=("atlas-build",),
        )
        reader = _reader(env)
        query = "atlas-build fft plan pending finding pend00000190"

        verified = _compact(
            env,
            reader,
            query,
            filters=SearchFilters(lifecycle=(Lifecycle.PUBLISHED,)),
        )
        assert verified.results == ()
        assert verified.incomplete is False

        immediate = _compact(env, reader, query)
        assert [item.revision_id for item in immediate.results] == [candidate.revision_id]
        assert immediate.results[0].lifecycle is Lifecycle.CANDIDATE

        legacy_verified = env.service.search(
            reader,
            SearchRequest(
                query=query,
                filters=SearchFilters(lifecycle=(Lifecycle.PUBLISHED,)),
                max_results=5,
                max_bytes=4000,
            ),
        )
        assert legacy_verified.results == ()
    finally:
        env.db.close()


def test_pending_correction_base_survives_budget_with_marker(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        base = _publish(
            env,
            operator,
            "CORRF5 corrected workflow fix00000100 published baseline",
            title="CORRF5 corrected workflow fix00000100",
        )
        author = env.session(env.register(label="author"))
        candidate = _capture_candidate(
            env,
            author,
            "CORRF5 corrected workflow fix00000100 pending replacement",
            title="CORRF5 pending replacement fix00000100",
            provenance=(ProvenanceRef(to_revision_id=base.entry.revision_id, relation="supersedes"),),
            entry_id=base.entry.entry_id,
            expected_revision=base.entry.revision_id,
        )
        reader = _reader(env)
        query = "CORRF5 corrected workflow fix00000100"
        verified = _compact(
            env,
            reader,
            query,
            filters=SearchFilters(lifecycle=(Lifecycle.PUBLISHED,)),
            max_bytes=1400,
        )
        returned = {item.revision_id: item for item in verified.results}
        assert base.entry.revision_id in returned
        assert candidate.revision_id not in returned
        item = returned[base.entry.revision_id]
        assert item.pending_correction is True
        assert any("pending correction" in warning for warning in item.warnings)
        serialized = json.dumps(verified.model_dump(mode="json"), ensure_ascii=False).lower()
        assert "pending" in serialized and "correction" in serialized
    finally:
        env.db.close()


def test_packing_keeps_top_result_full_and_defers_lower_without_incomplete(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        claims: dict[str, str] = {}
        for index, length in enumerate((0, 300, 300)):
            padding = " paddingwords" * length
            claim = f"PACKF5 top result entry {index} full claim{padding}"
            written = _publish(
                env,
                operator,
                claim,
                title=f"PACKF5 top result {index}",
            )
            claims[written.entry.revision_id] = claim
        reader = _reader(env)
        budget = 900
        first = _compact(
            env,
            reader,
            "PACKF5 top result",
            max_results=5,
            max_bytes=budget,
        )
        assert first.results
        assert first.incomplete is False
        assert first.next_cursor is not None
        # The highest-ranked item keeps its full claim; lower items are deferred
        # to the snapshot cursor instead of shrinking it.
        top = first.results[0]
        assert top.claim == claims[top.revision_id]
        seen: set[str] = set(claims)
        page = first
        pages = 0
        while page.next_cursor is not None:
            pages += 1
            assert pages <= 10
            page = _compact(
                env,
                reader,
                "PACKF5 top result",
                max_results=5,
                max_bytes=budget,
                cursor=page.next_cursor,
            )
            assert page.incomplete is False
            seen.update(item.revision_id for item in page.results)
        assert seen == set(claims)
    finally:
        env.db.close()


def test_incomplete_is_set_for_pool_truncation_only(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        for index in range(60):
            _publish(
                env,
                operator,
                f"commonprobe shared result row {index}",
                title=f"commonprobe row {index}",
            )
        reader = _reader(env)
        response = _compact(env, reader, "commonprobe", max_results=5, max_bytes=2400)
        assert response.incomplete is True
        assert response.incomplete_reason == "candidate pool limit reached"
    finally:
        env.db.close()


def test_unindexed_rows_use_bounded_fts_df_fallback_and_index_rebuild_backfills(
    tmp_path: Path,
) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        for index in range(12):
            _publish(
                env,
                operator,
                f"atlas-build fft plan generic row {index}",
                title=f"Generic atlas-build row {index}",
                tags=("atlas-build",),
            )
        gold = _publish(
            env,
            operator,
            "atlas-build fft plan policy top00000190 exact row",
            title="atlas-build fft plan policy top00000190",
        )
        conn = env.db.connect()
        with env.db.transaction() as tx:
            tx.execute("DELETE FROM entry_identifiers")
        identifiers = {"atlas-build", "top00000190"}
        distinctive = env.service.retrieval._distinctive_identifiers(conn, identifiers)
        assert distinctive == {"top00000190"}

        reader = _reader(env)
        response = _compact(env, reader, "atlas-build fft plan policy top00000190")
        assert [item.revision_id for item in response.results] == [gold.entry.revision_id]

        rebuilt = env.service.index_rebuild()
        assert rebuilt is not None
        count = int(conn.execute("SELECT COUNT(*) AS n FROM entry_identifiers").fetchone()["n"])
        assert count > 0
        distinctive_after = env.service.retrieval._distinctive_identifiers(conn, identifiers)
        assert distinctive_after == {"top00000190"}
    finally:
        env.db.close()


def test_qualified_scope_warning_is_compact_and_keeps_condition(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        operator = _operator(env)
        entry = _publish(
            env,
            operator,
            "QUALF5 build result with compiler condition",
            title="QUALF5 build result",
            conditions="compiler gcc-15",
            scope=Scope(repository="alpaka", compiler="gcc-15"),
        )
        reader = _reader(env)
        response = _compact(env, reader, "QUALF5 build result", max_bytes=2400)
        returned = {item.revision_id: item for item in response.results}
        assert entry.entry.revision_id in returned
        item = returned[entry.entry.revision_id]
        assert any(warning.startswith("qualified scope (missing:") for warning in item.warnings)
        assert not any("qualified applicability:" in warning for warning in item.warnings)
        serialized = json.dumps(response.model_dump(mode="json"), ensure_ascii=False)
        assert "gcc-15" in serialized
        assert serialized
    finally:
        env.db.close()
