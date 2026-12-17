# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase C retrieval v2: visibility, applicability, ranking, budgets, paging."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.budget import envelope_bytes
from knowlage_mcp.config import (
    Config,
    EmbeddingIntegrationConfig,
    IntegrationsConfig,
    RerankerIntegrationConfig,
    RetrievalConfig,
    StorageConfig,
    VectorIntegrationConfig,
    resolve_paths,
)
from knowlage_mcp.db import Database, iso
from knowlage_mcp.evidence import EvidenceStore
from knowlage_mcp.integrations.registry import IntegrationRegistry
from knowlage_mcp.models import (
    Applicability,
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    ErrorCode,
    EvidenceClass,
    Kind,
    Lifecycle,
    ProvenanceRef,
    RecordRequest,
    Scope,
    ScopeMatch,
    SearchFilters,
    SearchRequest,
    ServiceError,
    SessionInfo,
)
from knowlage_mcp.policy import (
    can_broaden,
    match_applicability,
    normalize_dimension,
)
from knowlage_mcp.retrieval import (
    CompactResult,
    FindRelatedRequest,
    RetrievalMode,
    SearchCompactRequest,
)
from knowlage_mcp.service import KnowledgeService

DIMENSIONS = 16
_COUNTER = 0


def _key(label: str) -> str:
    global _COUNTER
    _COUNTER += 1
    return f"{label}-{_COUNTER}"


def _operator(env: ServiceEnv, namespace: str = "shared") -> SessionInfo:
    registration = env.register(label="operator")
    session = env.service.authenticate(registration.session_token)
    request = env.service.request_mentor(session, namespace, ["operator"])
    env.service.approve(request.request_id, role="operator", namespace=namespace)
    return env.service.authenticate(registration.session_token)


def _capture(
    env: ServiceEnv,
    session: SessionInfo,
    *,
    namespace: str = "shared",
    claim: str,
    title: str | None = None,
    kind: Kind = Kind.OBSERVATION,
    scope: Scope | None = None,
    conditions: str | None = None,
    limitations: str | None = None,
    tags: Sequence[str] = (),
    applies_all: Sequence[str] = (),
    importance: int | None = None,
    review_after: datetime | None = None,
    entry_id: str | None = None,
    expected_revision: str | None = None,
    provenance: Sequence[ProvenanceRef] = (),
    topics: Sequence[str] = (),
) -> Any:
    item_kwargs: dict[str, Any] = {
        "entry": EntryPayload(
            kind=kind,
            title=title or f"title {claim[:40]}",
            claim=claim,
            scope=scope or Scope(),
            conditions=conditions,
            limitations=limitations,
            tags=tuple(tags),
            provenance=tuple(provenance),
        ),
        "applies_all": tuple(applies_all),
        "topics": tuple(topics),
    }
    if importance is not None:
        item_kwargs["importance"] = importance
    if review_after is not None:
        item_kwargs["review_after"] = review_after
    if entry_id is not None:
        item_kwargs["entry_id"] = entry_id
    if expected_revision is not None:
        item_kwargs["expected_revision"] = expected_revision
    result = env.service.knowledge.capture_checkpoint(
        session,
        CaptureCheckpointRequest(
            namespace=namespace,
            event="checkpoint",
            idempotency_key=_key("capture"),
            items=(CheckpointItem(**item_kwargs),),
        ),
    )
    return result.items[0]


def _published(
    env: ServiceEnv,
    operator: SessionInfo,
    claim: str,
    *,
    title: str | None = None,
    namespace: str = "shared",
    scope: Scope | None = None,
    conditions: str | None = None,
    limitations: str | None = None,
    tags: Sequence[str] = (),
    kind: Kind = Kind.OBSERVATION,
    **extra: Any,
) -> Any:
    return _capture(
        env,
        operator,
        namespace=namespace,
        claim=claim,
        title=title,
        scope=scope,
        conditions=conditions,
        limitations=limitations,
        tags=tags,
        kind=kind,
        **extra,
    )


def _env_bytes(model: Any) -> int:
    return envelope_bytes(model.model_dump(mode="json"))


def _check_tokens(response: Any) -> None:
    payload = response.model_dump(mode="json")
    data_bytes = len(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    assert response.estimated_tokens > 0
    assert abs(response.estimated_tokens - math.ceil(data_bytes / 4)) <= 2
    assert "estimate" in response.token_estimate_method


@pytest.fixture
def reader(env: ServiceEnv) -> SessionInfo:
    return env.session(env.register(label="reader"))


# ---------------------------------------------------------------------------
# R01 - eligibility before top-K and verified lane separation
# ---------------------------------------------------------------------------


def test_R01_verified_search_finds_publication_after_25_candidates(tmp_path: Path) -> None:
    env = build_env(tmp_path, limits={"candidate_writes_per_hour": 100})
    try:
        writer = env.session(env.register(label="writer"))
        operator = _operator(env)
        candidate_revisions: list[str] = []
        for index in range(25):
            scope = Scope(repository="example/r01", backend="cuda")
            item = _capture(
                env,
                writer,
                claim=f"R01UNIQUE high scoring candidate {index}",
                title=f"R01UNIQUE candidate {index}",
                scope=scope,
                tags=("R01UNIQUE", f"candidate-{index}"),
            )
            candidate_revisions.append(item.revision_id)
        published = _published(
            env,
            operator,
            "R01UNIQUE relevant published answer",
            title="R01UNIQUE published answer",
            scope=Scope(repository="example/r01", backend="cuda"),
            tags=("R01UNIQUE", "published"),
        )
        reader = env.session(env.register(label="reader"))
        verified = env.service.retrieval.get_context(
            reader,
            "R01UNIQUE published answer",
            Scope(repository="example/r01", backend="cuda"),
            mode=RetrievalMode.VERIFIED,
            format="compact",
            max_bytes=2000,
        )
        ids = [item.revision_id for item in verified.results]
        assert published.revision_id in ids
        assert all(item.lifecycle is Lifecycle.PUBLISHED for item in verified.results)
        assert not (set(candidate_revisions) & set(ids))
        filtered = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(
                query="R01UNIQUE",
                filters=SearchFilters(
                    scope=Scope(repository="example/r01", backend="cuda"),
                    lifecycle=(Lifecycle.PUBLISHED,),
                ),
                mode=ScopeMatch.APPLICABLE,
                max_results=5,
                max_bytes=2400,
            ),
        )
        assert published.revision_id in {item.revision_id for item in filtered.results}
    finally:
        env.db.close()


# ---------------------------------------------------------------------------
# R02 - oversized first item does not hide a short result
# ---------------------------------------------------------------------------


def test_R02_oversized_first_result_does_not_hide_short_result(env: ServiceEnv, reader: SessionInfo) -> None:
    operator = _operator(env)
    long_claim = "R02PROBE R02LONGID::primary " + ("lorem ipsum " * 300)
    long_entry = _published(
        env,
        operator,
        long_claim,
        title="R02PROBE R02LONGID::primary long result",
        tags=("R02PROBE", "R02LONGID::primary"),
        conditions="long diagnostic output",
    )
    short_entry = _published(
        env,
        operator,
        "R02PROBE concise result",
        title="R02PROBE short answer",
        tags=("R02PROBE",),
    )
    budget = 1200
    response = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R02PROBE R02LONGID::primary",
            mode=ScopeMatch.APPLICABLE,
            max_results=5,
            max_bytes=budget,
        ),
    )
    assert _env_bytes(response) <= budget
    ids = [item.revision_id for item in response.results]
    assert short_entry.revision_id in ids
    if long_entry.revision_id in ids:
        long_item = next(item for item in response.results if item.revision_id == long_entry.revision_id)
        assert long_item.claim != long_claim or long_item.warnings
        detail = env.service.get_entry(reader, long_entry.entry_id, long_entry.revision_id)
        assert detail.claim == long_claim
    else:
        assert response.next_cursor or response.warnings or response.incomplete
    cursor = response.next_cursor
    seen: set[str] = set()
    pages = 0
    while cursor:
        assert cursor not in seen
        seen.add(cursor)
        pages += 1
        assert pages <= 10
        page = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(
                query="R02PROBE R02LONGID::primary",
                mode=ScopeMatch.APPLICABLE,
                max_results=5,
                max_bytes=budget,
                cursor=cursor,
            ),
        )
        assert _env_bytes(page) <= budget
        cursor = page.next_cursor


# ---------------------------------------------------------------------------
# R03 - half-open validity boundaries, soft review warning
# ---------------------------------------------------------------------------


def test_R03_half_open_validity_boundaries_across_search_paths(env: ServiceEnv, reader: SessionInfo) -> None:
    operator = _operator(env)
    base = env.clock.now
    t0 = base + 3600.0
    t1 = t0 + 100.0
    windows: dict[str, tuple[float | None, float | None]] = {
        "A": (t0, t1),
        "B": (None, t0),
        "C": (t0, None),
        "D": (None, t1),
    }
    revisions: dict[str, str] = {}
    for label, (valid_from, valid_until) in windows.items():
        payload = EntryPayload(
            kind=Kind.OBSERVATION,
            title=f"R03WINDOW {label}",
            claim=f"R03WINDOW entry {label}",
            tags=("R03WINDOW", label),
            valid_from=datetime.fromtimestamp(valid_from, UTC) if valid_from else None,
            valid_until=datetime.fromtimestamp(valid_until, UTC) if valid_until else None,
        )
        item = env.service.knowledge.capture_checkpoint(
            operator,
            CaptureCheckpointRequest(
                namespace="shared",
                event="checkpoint",
                idempotency_key=_key("r03"),
                items=(CheckpointItem(entry=payload),),
            ),
        ).items[0]
        revisions[label] = item.revision_id
    for at in (t0 - 1.0, t0, t0 + 50.0, t1 - 1.0, t1, t1 + 1.0):
        env.clock.now = at
        wanted = {
            revisions[label]
            for label, (valid_from, valid_until) in windows.items()
            if (valid_from is None or valid_from <= at) and (valid_until is None or at < valid_until)
        }
        compact = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="R03WINDOW", max_results=10, max_bytes=4000),
        )
        assert {item.revision_id for item in compact.results} == wanted
        legacy = env.service.search(reader, SearchRequest(query="R03WINDOW", max_results=10, max_bytes=4000))
        assert {item.revision_id for item in legacy.results} == wanted
        for mode in (RetrievalMode.IMMEDIATE, RetrievalMode.VERIFIED):
            bundle = env.service.retrieval.get_context(
                reader,
                "R03WINDOW",
                mode=mode,
                format="compact",
                max_bytes=2000,
            )
            assert {item.revision_id for item in bundle.results} == wanted


def test_R03_soft_review_after_warns_without_hiding(env: ServiceEnv, reader: SessionInfo) -> None:
    operator = _operator(env)
    item = _capture(
        env,
        operator,
        claim="R03SOFT stale review date probe",
        title="R03SOFT finding",
        review_after=datetime.fromtimestamp(env.clock.now - 86400.0, UTC),
    )
    response = env.service.retrieval.search_compact(
        reader, SearchCompactRequest(query="R03SOFT", max_bytes=2400)
    )
    by_revision = {item.revision_id: item for item in response.results}
    assert item.revision_id in by_revision
    text = json.dumps(response.model_dump(mode="json"), ensure_ascii=False).lower()
    assert any(term in text for term in ("review_after", "review date", "stale", "revalidate"))


# ---------------------------------------------------------------------------
# R04 - three-state applicability and casing
# ---------------------------------------------------------------------------


def test_R04_applicability_matrix_direct() -> None:
    broad = Applicability(
        constraints=Scope(repository="alpaka"),
        applies_all=("backend", "compiler"),
    )
    query = Scope(repository="alpaka", backend="cuda", compiler="clang")
    matched = match_applicability(broad, query, mode=ScopeMatch.APPLICABLE)
    assert matched.included is True
    assert matched.applicability == 0.9
    assert matched.mismatch_dimensions == ()

    unknown = Applicability(constraints=Scope(repository="alpaka"))
    query_with_backend = Scope(repository="alpaka", backend="cuda")
    assert match_applicability(unknown, query_with_backend, mode=ScopeMatch.APPLICABLE).included is False
    assert match_applicability(unknown, query_with_backend, mode=ScopeMatch.STRICT).included is False
    lead = match_applicability(unknown, query_with_backend, mode=ScopeMatch.EXPLORATORY)
    assert lead.included is True
    assert lead.qualified is True
    assert lead.applicability == 0.6

    host = Applicability(constraints=Scope(host="hal"))
    for mode in ScopeMatch:
        mismatch = match_applicability(host, Scope(host="Frontier"), mode=mode)
        assert mismatch.included is False
        assert mismatch.applicability == 0.0

    # Stored concrete extra dimension becomes a qualified 0.6 result, not a hidden one.
    compiler = Applicability(constraints=Scope(compiler="gcc-15"))
    qualified = match_applicability(compiler, Scope(repository="alpaka"), mode=ScopeMatch.EXPLORATORY)
    assert qualified.included is True
    assert qualified.qualified is True
    assert qualified.applicability == 0.6

    commit = Applicability(constraints=Scope(commit="abc123"))
    for mode in ScopeMatch:
        mismatch = match_applicability(commit, Scope(commit="def456"), mode=mode)
        assert mismatch.included is False
        assert mismatch.applicability == 0.0

    global_rule = Applicability(
        constraints=Scope(repository="alpaka"),
        applies_all=("project", "commit", "version", "compiler", "backend", "host"),
    )
    detailed = Scope(
        repository="alpaka",
        project="computeMCP",
        commit="deadbeef",
        version="2.1",
        compiler="gcc-15",
        backend="cuda",
        host="hal",
    )
    global_match = match_applicability(global_rule, detailed, mode=ScopeMatch.APPLICABLE)
    assert global_match.included is True
    assert global_match.applicability == 0.9


def test_R04_casing_and_contradictory_encoding() -> None:
    assert normalize_dimension("repository", "AlPaKa") == normalize_dimension("repository", "alpaka")
    assert normalize_dimension("compiler", "GCC-15") == normalize_dimension("compiler", "gcc-15")
    assert normalize_dimension("host", "HAL") == normalize_dimension("host", "hal")
    assert normalize_dimension("backend", "CUDA") == normalize_dimension("backend", "cuda")
    assert normalize_dimension("commit", "AbC123") != normalize_dimension("commit", "abc123")
    for dimension in ("repository", "project", "version", "compiler", "backend", "host"):
        stored = Applicability(constraints=Scope.model_validate({dimension: "MixedCase"}))
        query = Scope.model_validate({dimension: "mixedcase"})
        assert match_applicability(stored, query, mode=ScopeMatch.APPLICABLE).included is True
    commit_stored = Applicability(constraints=Scope(commit="AbC123"))
    commit_query = Scope(commit="abc123")
    for mode in ScopeMatch:
        assert match_applicability(commit_stored, commit_query, mode=mode).included is False
    contradictory = Applicability(
        constraints=Scope(repository="alpaka"),
        applies_all=("repository",),
    )
    for mode in ScopeMatch:
        result = match_applicability(contradictory, Scope(repository="alpaka"), mode=mode)
        assert result.included is False
        assert result.applicability == 0.0
        assert result.reason


def test_R04_service_applicability_rows_and_casing(env: ServiceEnv, reader: SessionInfo) -> None:
    operator = _operator(env)

    def publish(
        claim: str,
        title: str,
        *,
        scope: dict[str, Any],
        applies_all: Sequence[str] = (),
        tags: Sequence[str] = (),
        **extra: Any,
    ) -> Any:
        return _published(
            env,
            operator,
            claim,
            title=title,
            scope=Scope.model_validate(scope),
            applies_all=applies_all,
            tags=tags,
            **extra,
        )

    rule = publish(
        "R04MATCH applicable repository rule RULEDIM",
        "R04MATCH repository rule",
        scope={"repository": "AlPaKa"},
        applies_all=("backend", "compiler"),
        tags=("r04-rule",),
    )
    unknown = publish(
        "R04MATCH repo only unknown backend UNKNOWNLEAD",
        "R04MATCH repository only lead",
        scope={"repository": "alpaka"},
        tags=("r04-unknown",),
    )
    host_rule = publish(
        "R04MATCH host hal result HALRULE",
        "R04MATCH host hal rule",
        scope={"host": "HAL"},
        tags=("r04-host",),
    )
    compiler_rule = publish(
        "R04MATCH compiler gcc-15 result GCCRULE",
        "R04MATCH compiler rule",
        scope={"compiler": "GCC-15"},
        conditions="compiler gcc-15",
        tags=("r04-compiler",),
    )
    commit_rule = publish(
        "R04MATCH commit abc123 result COMMITRULE",
        "R04MATCH commit rule",
        scope={"commit": "abc123"},
        tags=("r04-commit",),
    )
    global_rule = publish(
        "R04MATCH global preference anywhere PREFGLOBAL",
        "R04MATCH global preference",
        scope={"repository": "alpaka"},
        applies_all=("project", "commit", "version", "compiler", "backend", "host"),
        tags=("r04-global",),
    )
    applicable = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R04MATCH",
            filters=SearchFilters(scope=Scope(repository="alpaka", backend="cuda", compiler="clang")),
            mode=ScopeMatch.APPLICABLE,
            max_results=10,
            max_bytes=8000,
        ),
    )
    applicable_ids = {item.revision_id for item in applicable.results}
    assert rule.revision_id in applicable_ids
    assert global_rule.revision_id in applicable_ids
    assert unknown.revision_id not in applicable_ids
    assert host_rule.revision_id not in applicable_ids
    assert commit_rule.revision_id not in applicable_ids

    host_mismatch = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R04MATCH host hal result",
            filters=SearchFilters(scope=Scope(host="Frontier")),
            mode=ScopeMatch.EXPLORATORY,
            max_results=10,
            max_bytes=8000,
        ),
    )
    assert host_rule.revision_id not in {item.revision_id for item in host_mismatch.results}
    commit_mismatch = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R04MATCH commit abc123 result",
            filters=SearchFilters(scope=Scope(commit="def456")),
            mode=ScopeMatch.EXPLORATORY,
            max_results=10,
            max_bytes=8000,
        ),
    )
    assert commit_rule.revision_id not in {item.revision_id for item in commit_mismatch.results}

    exploratory = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R04MATCH compiler gcc-15",
            filters=SearchFilters(scope=Scope(repository="alpaka", backend="cuda")),
            mode=ScopeMatch.EXPLORATORY,
            max_results=10,
            max_bytes=8000,
        ),
    )
    by_revision = {item.revision_id: item for item in exploratory.results}
    assert unknown.revision_id in by_revision
    qualified = by_revision.get(compiler_rule.revision_id)
    assert qualified is not None
    assert "gcc-15" in json.dumps(qualified.model_dump(mode="json"), ensure_ascii=False)
    assert qualified.warnings or qualified.conditions

    broad_casing = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R04MATCH applicable repository rule",
            filters=SearchFilters(scope=Scope(repository="ALPAKA", backend="CUDA", compiler="CLANG")),
            mode=ScopeMatch.APPLICABLE,
            max_results=10,
            max_bytes=8000,
        ),
    )
    assert rule.revision_id in {item.revision_id for item in broad_casing.results}


# ---------------------------------------------------------------------------
# R05 - special characters, unicode, identifiers, scope loss, safe binding
# ---------------------------------------------------------------------------


def test_R05_special_characters_unicode_identifiers_and_scope_loss(
    env: ServiceEnv, reader: SessionInfo
) -> None:
    operator = _operator(env)
    identifier = _published(
        env,
        operator,
        "C++ identifier SimdPtr::shift fails with template<typename T>",
        title="SimdPtr::shift failure",
        scope=Scope(repository="alpaka"),
        tags=("c++", "simd"),
    )
    phrase = _published(
        env,
        operator,
        'error: "missing include" in std::vector<int> Größe naïve',
        title='quotes "missing include"',
        scope=Scope(repository="alpaka"),
    )
    umlaut = _published(env, operator, "Größe größer naïve compiler warning 🚀", title="Größe warning")
    scope_target = _published(
        env,
        operator,
        "R05SCOPE probe target right scope",
        title="R05SCOPE target",
        scope=Scope(repository="alpaka"),
    )
    for index in range(8):
        _published(
            env,
            operator,
            f"R05SCOPE probe distractor {index}",
            title=f"R05SCOPE distractor {index}",
            scope=Scope(repository="picongpu"),
        )
    hip = _published(
        env,
        operator,
        "hipStreamLegacy returned nullptr",
        title="hipStreamLegacy issue",
        scope=Scope(repository="picongpu"),
    )
    for query in ("SimdPtr::shift", "SimdPtr::shift template<typename T>"):
        result = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(
                query=query,
                filters=SearchFilters(scope=Scope(repository="alpaka")),
                mode=ScopeMatch.APPLICABLE,
                max_bytes=4000,
            ),
        )
        assert identifier.revision_id in {item.revision_id for item in result.results}

    quoted = env.service.retrieval.search_compact(
        reader, SearchCompactRequest(query='"missing include"', max_bytes=4000)
    )
    assert phrase.revision_id in {item.revision_id for item in quoted.results}

    unicode_response = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="Größe größer naïve", max_results=5, max_bytes=2400),
    )
    assert umlaut.revision_id in {item.revision_id for item in unicode_response.results}
    encoded = json.dumps(unicode_response.model_dump(mode="json"), ensure_ascii=False)
    assert "Größe" in encoded
    encoded.encode("utf-8").decode("utf-8")
    json.loads(encoded)

    scoped = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R05SCOPE probe",
            filters=SearchFilters(scope=Scope(repository="alpaka")),
            mode=ScopeMatch.APPLICABLE,
            max_results=1,
            max_bytes=4000,
        ),
    )
    assert [item.revision_id for item in scoped.results] == [scope_target.revision_id]
    hip_result = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="hipStreamLegacy",
            filters=SearchFilters(scope=Scope(repository="alpaka")),
            mode=ScopeMatch.APPLICABLE,
        ),
    )
    assert hip.revision_id not in {item.revision_id for item in hip_result.results}

    for injection in ("'; DROP TABLE entries; --", '" OR 1=1 --', "NEAR(alpha beta, 5)"):
        response = env.service.retrieval.search_compact(
            reader, SearchCompactRequest(query=injection, max_results=5, max_bytes=2400)
        )
        json.dumps(response.model_dump(mode="json"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# R06 - conflict marker under tiny budget
# ---------------------------------------------------------------------------


def test_R06_conflicting_candidate_under_tiny_budget_is_marked(env: ServiceEnv, reader: SessionInfo) -> None:
    operator = _operator(env)
    author = env.session(env.register(label="author"))
    published = _published(
        env,
        operator,
        "R06CONFLICT flag A makes the build succeed",
        title="R06CONFLICT build result",
        conditions="flag A",
        scope=Scope(repository="alpaka", backend="cuda"),
    )
    proposal = _capture(
        env,
        author,
        claim="R06CONFLICT flag A makes the build fail",
        title="R06CONFLICT build result",
        conditions="flag A",
        scope=Scope(repository="alpaka", backend="cuda"),
        provenance=(ProvenanceRef(to_revision_id=published.revision_id, relation="contradicts"),),
        entry_id=published.entry_id,
        expected_revision=published.revision_id,
    )
    budget = 1100
    response = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="R06CONFLICT flag A build",
            filters=SearchFilters(scope=Scope(repository="alpaka", backend="cuda")),
            mode=ScopeMatch.APPLICABLE,
            max_results=5,
            max_bytes=budget,
        ),
    )
    assert _env_bytes(response) <= budget
    returned = {item.revision_id for item in response.results}
    combined = json.dumps(response.model_dump(mode="json"), ensure_ascii=False).lower()
    conflict_words = ("conflict", "disput", "pending", "correction", "contradict")
    assert returned <= {published.revision_id, proposal.revision_id}
    if returned:
        assert any(word in combined for word in conflict_words), response
        assert any(
            item.disputed or item.pending_correction or item.lifecycle is Lifecycle.CANDIDATE
            for item in response.results
        )
    else:
        assert response.warnings
        assert any(word in combined for word in conflict_words)


# ---------------------------------------------------------------------------
# R07 - serialized envelope budget, token estimate, UTF-8, pagination
# ---------------------------------------------------------------------------


def test_R07_serialized_envelope_budget_tokens_utf8_and_pagination(
    env: ServiceEnv, reader: SessionInfo
) -> None:
    operator = _operator(env)
    long_tags = [f"tag-{index}-" + ("x" * 40) for index in range(32)]
    for index in range(12):
        _published(
            env,
            operator,
            f'R07BUDGET entry {index} "quoted" \\ backslash Größe 🚀 ' + ("padding " * 30),
            title=f"R07BUDGET entry {index}",
            tags=long_tags,
            conditions="escaped condition Größe",
        )
    utf8_entry = _published(
        env,
        operator,
        "R07UTF8 " + ("Größe 🚀 " * 120),
        title="R07UTF8 multibyte entry",
    )
    startup = env.service.retrieval.get_context(
        reader,
        "R07BUDGET",
        mode=RetrievalMode.IMMEDIATE,
        format="compact",
    )
    assert _env_bytes(startup) <= 2000
    assert len(startup.results) <= 5
    _check_tokens(startup)

    compact = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="R07BUDGET", max_results=10, max_bytes=2400),
    )
    assert _env_bytes(compact) <= 2400
    assert len(compact.results) <= 10
    _check_tokens(compact)
    json.loads(json.dumps(compact.model_dump(mode="json"), ensure_ascii=False))

    utf8 = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="R07UTF8", max_results=5, max_bytes=1200),
    )
    assert _env_bytes(utf8) <= 1200
    _check_tokens(utf8)
    data_text = json.dumps(
        utf8.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert len(data_text.encode("utf-8")) > len(data_text)
    assert any(item.revision_id == utf8_entry.revision_id for item in utf8.results)
    assert utf8.estimated_tokens >= math.ceil(len(data_text.encode("utf-8")) / 4) - 2

    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader, SearchCompactRequest(query="R07BUDGET", max_results=5, max_bytes=1)
        )
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    assert isinstance(excinfo.value.details.get("min_bytes"), int)

    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    while True:
        pages += 1
        assert pages <= 20
        page = env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(
                query="R07BUDGET",
                max_results=2,
                max_bytes=1800,
                cursor=cursor,
            ),
        )
        assert _env_bytes(page) <= 1800
        _check_tokens(page)
        if page.next_cursor is None:
            break
        assert page.next_cursor not in seen_cursors
        seen_cursors.add(page.next_cursor)
        cursor = page.next_cursor


# ---------------------------------------------------------------------------
# R08 - stale vector filtering and lexical fallback
# ---------------------------------------------------------------------------


class FakeQdrant:
    def __init__(self, *, fail_all: bool = False) -> None:
        self.collections: dict[str, dict[str, Any]] = {}
        self.stale: list[dict[str, Any]] = []
        self.fail_all = fail_all

    def add_stale(
        self,
        entry_id: str,
        revision_id: str,
        *,
        namespace: str = "shared",
        claim: str = "stale vector claim",
    ) -> None:
        self.stale.append(
            {
                "id": f"stale-{revision_id}",
                "score": 1.0,
                "vector": [1.0] * DIMENSIONS,
                "payload": {
                    "entry_id": entry_id,
                    "revision_id": revision_id,
                    "namespace": namespace,
                    "lifecycle": "published",
                    "evidence_class": "operator_confirmed",
                    "claim": claim,
                    "scope": {},
                },
            }
        )

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail_all:
            return httpx2.Response(503, json={"status": {"error": "unavailable"}})
        parts = [part for part in request.url.path.split("/") if part]
        body = json.loads(request.content) if request.content else {}
        if request.method == "PUT" and len(parts) == 2 and parts[0] == "collections":
            vectors = body.get("vectors") if isinstance(body, dict) else {}
            self.collections.setdefault(
                parts[1],
                {
                    "size": int((vectors or {}).get("size", DIMENSIONS)),
                    "distance": (vectors or {}).get("distance", "Cosine"),
                    "points": {},
                },
            )
            return httpx2.Response(200, json={"result": True})
        if request.method == "GET" and len(parts) == 2 and parts[0] == "collections":
            collection = self.collections.get(parts[1])
            if collection is None:
                return httpx2.Response(404, json={"status": {"error": "not found"}})
            return httpx2.Response(
                200,
                json={
                    "result": {
                        "status": "green",
                        "config": {
                            "params": {
                                "vectors": {"size": collection["size"], "distance": collection["distance"]}
                            }
                        },
                    }
                },
            )
        if len(parts) < 3 or parts[0] != "collections" or parts[2] != "points":
            return httpx2.Response(404, json={"status": {"error": "unknown"}})
        collection = self.collections.get(parts[1])
        if collection is None:
            return httpx2.Response(404, json={"status": {"error": "not found"}})
        points = collection["points"]
        if request.method == "PUT" and len(parts) == 3:
            for point in body.get("points", []) if isinstance(body, dict) else []:
                points[str(point["id"])] = {
                    "vector": [float(value) for value in point["vector"]],
                    "payload": dict(point.get("payload") or {}),
                }
            return httpx2.Response(200, json={"result": {"status": "completed"}})
        if len(parts) == 4 and parts[3] == "search":
            scored = [
                {"id": str(point["payload"].get("revision_id")), "score": 0.9, "payload": point["payload"]}
                for point in points.values()
            ]
            scored = [*self.stale, *scored]
            limit = int(body.get("limit", 10)) if isinstance(body, dict) else 10
            return httpx2.Response(200, json={"result": scored[:limit]})
        if len(parts) == 4 and parts[3] == "delete":
            wanted_revision: set[str] = set()
            wanted_entry: set[str] = set()
            for condition in (body.get("filter", {}) if isinstance(body, dict) else {}).get("must", []):
                values = {str(value) for value in (condition.get("match") or {}).get("any", [])}
                if condition.get("key") == "revision_id":
                    wanted_revision |= values
                elif condition.get("key") == "entry_id":
                    wanted_entry |= values
            for point_id, point in list(points.items()):
                payload = point["payload"]
                if (
                    str(payload.get("entry_id")) in wanted_entry
                    or str(payload.get("revision_id")) in wanted_revision
                ):
                    del points[point_id]
            return httpx2.Response(200, json={"result": {"status": "completed"}})
        return httpx2.Response(404, json={"status": {"error": "unknown"}})


class StaleFirstReranker:
    name = "stale-first"
    available = True

    def __init__(self, stale_entry_ids: Sequence[str]) -> None:
        self.stale_entry_ids = list(stale_entry_ids)

    def rerank(self, query: str, candidates: Any, top_n: int) -> list[str]:
        del query, top_n
        return [*self.stale_entry_ids, *[candidate.entry_id for candidate in candidates]]

    def health(self) -> dict[str, Any]:
        return {"name": self.name, "available": True}


def _hybrid_service(
    tmp_path: Path, *, fail_all: bool = False
) -> tuple[KnowledgeService, Database, FakeQdrant | None, Any]:
    config = Config(
        storage=StorageConfig(
            database=tmp_path / "data" / "knowledge.sqlite3",
            evidence_dir=tmp_path / "data" / "evidence",
            backup_dir=tmp_path / "data" / "backups",
        ),
        retrieval=RetrievalConfig(),
        integrations=IntegrationsConfig(
            enabled=True,
            embedding=EmbeddingIntegrationConfig(provider="hash", dimensions=DIMENSIONS),
            vector=VectorIntegrationConfig(
                backend="qdrant",
                url="https://qdrant.example.invalid",
                vector_size=DIMENSIONS,
                top_k=10,
                hybrid=True,
            ),
            reranker=RerankerIntegrationConfig(provider="none", top_n=20),
        ),
    )
    config = resolve_paths(config)
    database = Database(config.storage.database)
    database.migrate()
    evidence = EvidenceStore(
        config.storage.evidence_dir, quota_bytes=8 * 1024 * 1024, max_object_bytes=1024 * 1024
    )
    fake = FakeQdrant(fail_all=fail_all)
    registry = IntegrationRegistry(config, http_transport=httpx2.MockTransport(fake.handler))

    def clock() -> float:
        return 1_700_000_000.0

    service = KnowledgeService(
        config, database, evidence, clock=clock, monotonic=clock, integrations=registry
    )
    service.bootstrap()
    return service, database, (None if fail_all else fake), clock


@pytest.mark.parametrize("lane", ["hybrid_fake", "hybrid_unavailable"])
def test_R08_stale_vector_hits_rejected_and_unavailable_falls_back(tmp_path: Path, lane: str) -> None:
    service, database, fake, _clock = _hybrid_service(tmp_path / lane, fail_all=lane == "hybrid_unavailable")
    try:
        operator_reg = service.register(label="operator", source="test")
        operator_session = service.authenticate(operator_reg.session_token)
        request = service.request_mentor(operator_session, "shared", ["operator"])
        service.approve(request.request_id, role="operator", namespace="shared")
        operator_session = service.authenticate(operator_reg.session_token)

        def record(claim: str, title: str, scope: Scope | None = None):
            payload = EntryPayload(
                kind=Kind.OBSERVATION,
                title=title,
                claim=claim,
                scope=scope or Scope(),
            )
            return service.record(
                operator_session,
                RecordRequest(namespace="shared", entry=payload),
            ).entry

        live = record("R08VECTOR live lexical publication", "R08VECTOR live")
        superseded_base = record("R08VECTOR superseded older evidence", "R08VECTOR superseded")
        corrected = service.memory_correct(
            superseded_base.entry_id,
            superseded_base.revision_id,
            "R08VECTOR superseded current replacement",
        )
        assert corrected.created is True
        personal = service.memory_add(
            kind="observation",
            namespace="personal",
            text="R08VECTOR UNSECRETPERSONAL personal content",
            title="R08VECTOR personal",
        )
        forgotten = record("R08VECTOR FORGOTTENCONTENT forgotten evidence", "R08VECTOR forgotten")
        if fake is not None:
            service.index_rebuild()
        service.memory_forget(forgotten.entry_id)
        if fake is not None:
            fake.add_stale(
                superseded_base.entry_id,
                superseded_base.revision_id,
                claim="R08VECTOR superseded older evidence",
            )
            fake.add_stale(
                personal.entry.entry_id,
                personal.entry.revision_id,
                claim="R08VECTOR UNSECRETPERSONAL personal content",
            )
            fake.add_stale(
                forgotten.entry_id,
                forgotten.revision_id,
                claim="R08VECTOR FORGOTTENCONTENT forgotten evidence",
            )
            service.integrations.reranker = StaleFirstReranker(
                [
                    superseded_base.entry_id,
                    personal.entry.entry_id,
                    forgotten.entry_id,
                ]
            )
        reader_reg = service.register(label="reader", source="test")
        reader = service.authenticate(reader_reg.session_token)
        response = service.retrieval.search_compact(
            reader,
            SearchCompactRequest(
                query="R08VECTOR live lexical",
                mode=ScopeMatch.APPLICABLE,
                max_results=10,
                max_bytes=4000,
            ),
        )
        ids = {item.entry_id for item in response.results}
        revision_ids = {item.revision_id for item in response.results}
        assert live.entry_id in ids
        assert superseded_base.revision_id not in revision_ids
        assert superseded_base.revision_id not in ids
        assert personal.entry.entry_id not in ids
        assert personal.entry.revision_id not in revision_ids
        assert forgotten.entry_id not in ids
        assert forgotten.revision_id not in revision_ids
        serialized = json.dumps(response.model_dump(mode="json"), ensure_ascii=False)
        for forbidden in ("UNSECRETPERSONAL", "FORGOTTENCONTENT"):
            assert forbidden not in serialized
        if lane == "hybrid_unavailable":
            assert response.retrieval_backend in {"fts5", "lexical"}
    finally:
        database.close()


# ---------------------------------------------------------------------------
# V01 / V02 / V03 / V08 and find_related / C05 isolation
# ---------------------------------------------------------------------------


def test_V01_candidate_immediately_visible_and_watermark_feed(env: ServiceEnv) -> None:
    writer = env.session(env.register(label="A"))
    reader = env.session(env.register(label="B"))
    before = env.service.retrieval.get_context(
        reader,
        "Investigate Myers stack frames V01MYERS1729",
        Scope(repository="example/myers", backend="cuda"),
        mode=RetrievalMode.IMMEDIATE,
        format="compact",
        max_bytes=2000,
    )
    assert before.watermark
    assert before.results == ()
    captured = _capture(
        env,
        writer,
        claim="V01MYERS1729 Myers stack frame is 64 bytes on sm_90 with nvcc 13.3",
        title="Myers stack frame V01MYERS1729 64 bytes",
        conditions="nvcc 13.3, sm_90, commit abc123",
        scope=Scope(
            repository="example/myers",
            backend="cuda",
            commit="abc123",
            compiler="nvcc-13.3",
        ),
        importance=4,
    )
    after = env.service.retrieval.get_context(
        reader,
        "Investigate Myers stack frames V01MYERS1729",
        Scope(repository="example/myers", backend="cuda"),
        mode=RetrievalMode.IMMEDIATE,
        format="compact",
        max_bytes=2000,
    )
    hit = next(result for result in after.results if result.revision_id == captured.revision_id)
    assert hit.lifecycle is Lifecycle.CANDIDATE
    assert hit.evidence_class is EvidenceClass.UNVERIFIED
    assert "V01MYERS1729" in hit.claim
    assert "nvcc 13.3" in str(hit.conditions)
    changes = env.service.knowledge.changes_since(reader, before.watermark)
    assert any(event.revision_id == captured.revision_id for event in changes.events)
    compact = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="V01MYERS1729",
            filters=SearchFilters(scope=Scope(repository="example/myers", backend="cuda")),
            mode=ScopeMatch.APPLICABLE,
            max_results=5,
            max_bytes=2400,
        ),
    )
    assert captured.revision_id in {result.revision_id for result in compact.results}
    detail = env.service.get_entry(reader, captured.entry_id, captured.revision_id)
    assert detail.lifecycle is Lifecycle.CANDIDATE
    assert detail.evidence_class is EvidenceClass.UNVERIFIED


def test_V02_no_leak_without_permission_and_private_namespace(env: ServiceEnv) -> None:
    writer = env.session(env.register(label="A"))
    reader = env.session(env.register(label="B"))
    env.service.namespace_create("v02restrictedns", kind="shared")
    env.service.namespace_create("v02secretns", kind="private")
    env.service.grants_add(writer.agent_id, "v02restrictedns", "contributor")
    env.service.grants_add(writer.agent_id, "v02secretns", "contributor")
    restricted = _capture(
        env,
        writer,
        namespace="v02restrictedns",
        claim="V02LEAK restricted secret claim V02RESTRICTEDTOKEN",
        title="V02LEAK restricted",
    )
    secret = _capture(
        env,
        writer,
        namespace="v02secretns",
        claim="V02LEAK private secret claim V02SECRETTOKEN",
        title="V02LEAK secret",
    )
    personal = env.service.memory_add(
        kind="observation",
        namespace="personal",
        text="V02LEAK personal claim V02PERSONALTOKEN",
        title="V02LEAK personal",
    )
    forbidden = (
        "V02LEAK",
        "V02RESTRICTEDTOKEN",
        "V02SECRETTOKEN",
        "V02PERSONALTOKEN",
        restricted.entry_id,
        restricted.revision_id,
        secret.entry_id,
        secret.revision_id,
        personal.entry.entry_id,
        personal.entry.revision_id,
        "v02restrictedns",
        "v02secretns",
    )
    context = env.service.retrieval.get_context(
        reader,
        "V02LEAK V02RESTRICTEDTOKEN V02SECRETTOKEN V02PERSONALTOKEN",
        mode=RetrievalMode.IMMEDIATE,
        format="compact",
        max_bytes=2000,
    )
    serialized = json.dumps(context.model_dump(mode="json"), ensure_ascii=False)
    assert context.results == ()
    assert "v02restrictedns" not in context.namespaces
    assert "v02secretns" not in context.namespaces
    assert "personal" not in context.namespaces
    for token in forbidden:
        assert token not in serialized
    search = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(
            query="V02LEAK V02SECRETTOKEN V02RESTRICTEDTOKEN V02PERSONALTOKEN",
            mode=ScopeMatch.EXPLORATORY,
            max_results=5,
            max_bytes=2400,
        ),
    )
    serialized_search = json.dumps(search.model_dump(mode="json"), ensure_ascii=False)
    assert search.results == ()
    for token in forbidden:
        assert token not in serialized_search
    for entry_id, revision_id in (
        (restricted.entry_id, restricted.revision_id),
        (secret.entry_id, secret.revision_id),
        (personal.entry.entry_id, personal.entry.revision_id),
    ):
        with pytest.raises(ServiceError) as excinfo:
            env.service.get_entry(reader, entry_id, revision_id)
        assert excinfo.value.code in {ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN}
        text = json.dumps(
            {"code": excinfo.value.code.value, "message": str(excinfo.value)}, ensure_ascii=False
        )
        for token in forbidden:
            assert token not in text
    related = env.service.retrieval.find_related(
        reader,
        FindRelatedRequest(namespace="shared", claim="V02LEAK V02SECRETTOKEN lookalike"),
    )
    assert related.hints == ()
    serialized_related = json.dumps(related.model_dump(mode="json"), ensure_ascii=False)
    for token in forbidden:
        assert token not in serialized_related


def test_V03_correction_visible_alongside_publication_and_verified_warning(
    env: ServiceEnv, reader: SessionInfo
) -> None:
    operator = _operator(env)
    author = env.session(env.register(label="author"))
    base = _published(
        env,
        operator,
        "V03PROBE published base value is green",
        title="V03PROBE base finding",
        conditions="gcc-15",
        scope=Scope(repository="alpaka", backend="cuda"),
    )
    proposal = _capture(
        env,
        author,
        claim="V03PROBE correction: published base value is red",
        title="V03PROBE base finding",
        conditions="gcc-15",
        scope=Scope(repository="alpaka", backend="cuda"),
        provenance=(ProvenanceRef(to_revision_id=base.revision_id, relation="supersedes"),),
        entry_id=base.entry_id,
        expected_revision=base.revision_id,
    )
    immediate = env.service.retrieval.get_context(
        reader,
        "V03PROBE base correction",
        Scope(repository="alpaka", backend="cuda"),
        mode=RetrievalMode.IMMEDIATE,
        format="compact",
        max_bytes=2000,
    )
    by_revision = {item.revision_id: item for item in immediate.results}
    assert base.revision_id in by_revision
    assert proposal.revision_id in by_revision
    assert by_revision[base.revision_id].lifecycle is Lifecycle.PUBLISHED
    assert by_revision[proposal.revision_id].lifecycle is Lifecycle.CANDIDATE
    assert by_revision[base.revision_id].pending_correction or by_revision[base.revision_id].warnings
    verified = env.service.retrieval.get_context(
        reader,
        "V03PROBE base correction",
        Scope(repository="alpaka", backend="cuda"),
        mode=RetrievalMode.VERIFIED,
        format="compact",
        max_bytes=2000,
    )
    verified_ids = {item.revision_id for item in verified.results}
    assert base.revision_id in verified_ids
    assert proposal.revision_id not in verified_ids
    verified_text = json.dumps(verified.model_dump(mode="json"), ensure_ascii=False).lower()
    assert any(term in verified_text for term in ("pending", "correction", "conflict", "supersed"))


def test_V08_cursor_restarts_on_expiry_revocation_and_epoch(env: ServiceEnv) -> None:
    operator = _operator(env)
    for index in range(4):
        _published(env, operator, f"CURSORPAGE entry {index}", title=f"CURSORPAGE {index}")
    reader_reg = env.register(label="reader")
    reader = env.service.authenticate(reader_reg.session_token)
    first = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="CURSORPAGE", max_results=2, max_bytes=1800),
    )
    assert first.next_cursor is not None
    second = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="CURSORPAGE", max_results=2, max_bytes=1800, cursor=first.next_cursor),
    )
    assert second.results
    # Reusing a consumed cursor restarts safely.
    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="CURSORPAGE", max_results=2, max_bytes=1800, cursor=first.next_cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    expiry_cursor = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="CURSORPAGE", max_results=1, max_bytes=1800),
    ).next_cursor
    assert expiry_cursor is not None
    env.clock.advance(3 * 3600)
    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="CURSORPAGE", max_results=1, max_bytes=1800, cursor=expiry_cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    env.clock.advance(-3 * 3600)
    epoch_cursor = env.service.retrieval.search_compact(
        reader,
        SearchCompactRequest(query="CURSORPAGE", max_results=1, max_bytes=1800),
    ).next_cursor
    assert epoch_cursor is not None
    env.db.rotate_epoch()
    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            reader,
            SearchCompactRequest(query="CURSORPAGE", max_results=1, max_bytes=1800, cursor=epoch_cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART
    revoked_reg = env.register(label="reader-revoked")
    revoked_reader = env.service.authenticate(revoked_reg.session_token)
    revoke_cursor = env.service.retrieval.search_compact(
        revoked_reader,
        SearchCompactRequest(query="CURSORPAGE", max_results=1, max_bytes=1800),
    ).next_cursor
    assert revoke_cursor is not None
    with env.db.transaction() as conn:
        conn.execute(
            "UPDATE grants SET revoked_at = ? WHERE agent_id = ?",
            (iso(env.service._now()), revoked_reader.agent_id),
        )
    with pytest.raises(ServiceError) as excinfo:
        env.service.retrieval.search_compact(
            revoked_reader,
            SearchCompactRequest(query="CURSORPAGE", max_results=1, max_bytes=1800, cursor=revoke_cursor),
        )
    assert excinfo.value.code is ErrorCode.CURSOR_RESTART


def test_find_related_hints_are_authorized_and_advisory(env: ServiceEnv, reader: SessionInfo) -> None:
    operator = _operator(env)
    base = _published(
        env,
        operator,
        "FINDRELATED flag makes the build succeed",
        title="FINDRELATED build result",
        scope=Scope(repository="alpaka"),
    )
    author = env.session(env.register(label="author"))
    _capture(
        env,
        author,
        claim="FINDRELATED flag makes the build fail",
        title="FINDRELATED build result",
        scope=Scope(repository="alpaka"),
        provenance=(ProvenanceRef(to_revision_id=base.revision_id, relation="contradicts"),),
        entry_id=base.entry_id,
        expected_revision=base.revision_id,
    )
    duplicate = env.service.retrieval.find_related(
        reader,
        FindRelatedRequest(
            namespace="shared",
            claim="FINDRELATED flag makes the build succeed",
            scope=Scope(repository="alpaka"),
        ),
    )
    assert duplicate.hints
    assert duplicate.hints[0].kind == "duplicate"
    conflict = env.service.retrieval.find_related(
        reader,
        FindRelatedRequest(
            namespace="shared",
            claim="FINDRELATED flag makes the build succeed",
            max_results=5,
        ),
    )
    assert any(hint.kind in {"conflict", "possible_overlap"} for hint in conflict.hints)


def test_policy_can_broaden_requires_operator(env: ServiceEnv) -> None:
    contributor = env.session(env.register(label="contributor"))
    operator = _operator(env)
    at = env.service._now()
    conn = env.db.connect()
    assert can_broaden(conn, contributor, "shared", at) is False
    assert can_broaden(conn, operator, "shared", at) is True


def test_explain_query_plan_uses_indexes_for_compact_candidates(env: ServiceEnv) -> None:
    operator = _operator(env)
    _published(
        env,
        operator,
        "PLANPROBE indexed row",
        title="PLANPROBE",
        scope=Scope(repository="alpaka"),
        tags=("plan",),
    )
    conn = env.db.connect()
    fts_plan = [
        str(row[3])
        for row in conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT r.revision_id
            FROM entry_fts
            JOIN discovery d ON d.revision_id = entry_fts.revision_id
            JOIN entry_revisions r ON r.revision_id = d.revision_id
            JOIN entries e ON e.entry_id = d.entry_id
            LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
            WHERE entry_fts MATCH ? AND d.namespace IN (?)
              AND r.lifecycle IN (?)
              AND (d.valid_from IS NULL OR d.valid_from <= ?)
              AND (d.valid_until IS NULL OR d.valid_until > ?)
            """,
            ('"PLANPROBE"', "shared", "published", iso(env.service._now()), iso(env.service._now())),
        ).fetchall()
    ]
    assert any("entry_fts" in line and "VIRTUAL TABLE INDEX" in line for line in fts_plan), fts_plan
    assert any("discovery" in line and "SEARCH" in line for line in fts_plan), fts_plan
    assert not any("SCAN entry_revisions" in line for line in fts_plan), fts_plan
    like_plan = [
        str(row[3])
        for row in conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT r.revision_id
            FROM discovery d
            JOIN entry_revisions r ON r.revision_id = d.revision_id
            JOIN entries e ON e.entry_id = d.entry_id
            WHERE d.namespace IN (?)
              AND (d.valid_from IS NULL OR d.valid_from <= ?)
              AND (r.title LIKE ? ESCAPE '\\')
            LIMIT ?
            """,
            ("shared", iso(env.service._now()), "%PLANPROBE%", 10),
        ).fetchall()
    ]
    assert any("idx_discovery_namespace" in line for line in like_plan), like_plan


def test_budget_token_estimate_digits_and_topic_fitting() -> None:
    from knowlage_mcp.budget import compact_json_bytes, fit_topic_view
    from knowlage_mcp.retrieval import CompactSearchResponse

    results = tuple(
        CompactResult(
            entry_id=f"ent_{index:04d}",
            revision_id=f"rev_{index:04d}",
            kind=Kind.OBSERVATION,
            lifecycle=Lifecycle.PUBLISHED,
            evidence_class=EvidenceClass.SOURCE_CHECKED,
            claim="Größe 🚀 body " * 12,
        )
        for index in range(9)
    )
    response = CompactSearchResponse(results=results)
    from knowlage_mcp.budget import settle_response

    settled, data_len, estimate = settle_response(response)
    payload = settled.model_dump(mode="json")
    assert data_len == len(compact_json_bytes(payload))
    assert estimate == math.ceil(data_len / 4)
    assert settled.estimated_tokens == estimate
    topic_payload = {
        "topic_id": "topic_1",
        "statements": [{"line_id": f"line_{index}", "statement": "Größe 🚀 " * 20} for index in range(6)],
        "warnings": [],
    }
    trimmed, _size, truncated = fit_topic_view(topic_payload, 600)
    assert truncated is True
    assert envelope_bytes(trimmed) <= 600
    assert len(trimmed["statements"]) < 6


def test_expired_detail_is_explicit_only_and_hydration_omits_hidden(
    env: ServiceEnv, reader: SessionInfo
) -> None:
    from knowlage_mcp.retrieval import hydrate_compact_results

    operator = _operator(env)
    now = env.service._now()
    payload = EntryPayload(
        kind=Kind.OBSERVATION,
        title="EXPIREDDETAIL fact",
        claim="EXPIREDDETAIL old fact",
        valid_from=datetime.fromtimestamp(env.clock.now - 1000.0, UTC),
        valid_until=datetime.fromtimestamp(env.clock.now - 10.0, UTC),
    )
    item = env.service.knowledge.capture_checkpoint(
        operator,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key=_key("expired"),
            items=(CheckpointItem(entry=payload),),
        ),
    ).items[0]
    result = env.service.retrieval.search_compact(
        reader, SearchCompactRequest(query="EXPIREDDETAIL", max_bytes=2400)
    )
    assert result.results == ()
    detail = env.service.get_entry(reader, item.entry_id, item.revision_id)
    assert detail.claim == "EXPIREDDETAIL old fact"
    assert any("expired" in warning for warning in detail.warnings)
    hydrated = hydrate_compact_results(env.db.connect(), reader, [item.revision_id], now)
    assert hydrated == {}


def test_topic_alias_matching_and_stopword_only_query_are_gated(env: ServiceEnv, reader: SessionInfo) -> None:
    operator = _operator(env)
    item = _published(
        env,
        operator,
        "ALIASENTRY claim without topic words",
        title="ALIASENTRY",
        topics=("project/alias-topic",),
    )
    conn = env.db.connect()
    row = conn.execute("SELECT topic_id FROM topics WHERE slug = ?", ("project/alias-topic",)).fetchone()
    assert row is not None
    with env.db.transaction() as tx:
        tx.execute(
            "UPDATE topics SET aliases = ? WHERE topic_id = ?",
            (json.dumps(["zebra-alias-token"]), str(row["topic_id"])),
        )
    by_alias = env.service.retrieval.search_compact(
        reader, SearchCompactRequest(query="zebra-alias-token", max_bytes=2400)
    )
    assert item.revision_id in {result.revision_id for result in by_alias.results}
    noise = env.service.retrieval.search_compact(
        reader, SearchCompactRequest(query="the of and", max_bytes=2400)
    )
    assert noise.results == ()
    assert noise.incomplete is False
