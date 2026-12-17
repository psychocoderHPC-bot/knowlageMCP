# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Acceptance R01-R08: retrieval, applicability, ranking, budgets, and vectors."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from acceptance_support import (
    AcceptanceEnv,
    assert_error,
    assert_token_estimate,
    build_acceptance_env,
    checkpoint_item,
    entry_payload,
    envelope_bytes,
    iso_at,
    unwrap,
)


def _search_revs(
    env: AcceptanceEnv,
    client: Any,
    query: str,
    *,
    scope: dict[str, Any] | None = None,
    mode: str = "applicable",
    max_results: int = 10,
    max_bytes: int = 4000,
) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "query": query,
        "mode": mode,
        "max_results": max_results,
        "max_bytes": max_bytes,
    }
    if scope:
        arguments["filters"] = {"scope": scope}
    return env.ok(client, "search_compact", **arguments)


@pytest.mark.parametrize("lane", ["lexical", "hybrid_fake", "hybrid_unavailable"])
def test_R01_verified_search_finds_publication_after_25_candidates(tmp_path: Path, lane: str) -> None:
    env = build_acceptance_env(
        tmp_path / lane,
        lane=lane,
        limits={"candidate_writes_per_hour": 100},
    )
    try:
        writer = env.client(label="candidate-writer")
        candidate_revisions: list[str] = []
        for batch_start in range(0, 25, 3):
            batch = range(batch_start, min(batch_start + 3, 25))
            items = [
                checkpoint_item(
                    entry_payload(
                        f"R01UNIQUE high scoring candidate {index}",
                        title=f"R01UNIQUE candidate {index}",
                        scope={"repository": "example/r01", "backend": "cuda"},
                        tags=["R01UNIQUE", f"candidate-{index}"],
                    )
                )
                for index in batch
            ]
            captured = env.capture(writer, event="checkpoint", items=items)
            candidate_revisions.extend(item["revision_id"] for item in captured["items"])
        assert len(set(candidate_revisions)) == 25

        publication = env.published_entry(
            "R01UNIQUE relevant published answer",
            title="R01UNIQUE published answer",
            scope={"repository": "example/r01", "backend": "cuda"},
            tags=["R01UNIQUE", "published"],
        )
        pub_revision = publication["revision_id"]
        if lane == "hybrid_fake":
            env.service.index_rebuild()

        reader = env.client(label="reader")
        verified = env.ok(
            reader,
            "get_context",
            task="R01UNIQUE published answer",
            scope={"repository": "example/r01", "backend": "cuda"},
            mode="verified",
            format="compact",
            max_bytes=2000,
        )
        ids = [item["revision_id"] for item in verified["results"]]
        assert pub_revision in ids, verified
        assert all(item["lifecycle"] == "published" for item in verified["results"])
        assert not (set(candidate_revisions) & set(ids))

        filtered = env.ok(
            reader,
            "search_compact",
            query="R01UNIQUE",
            filters={
                "scope": {"repository": "example/r01", "backend": "cuda"},
                "lifecycle": ["published"],
            },
            mode="applicable",
            max_results=5,
            max_bytes=2400,
        )
        assert pub_revision in {item["revision_id"] for item in filtered["results"]}
    finally:
        env.close()


def test_R02_oversized_first_result_does_not_hide_short_result(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    long_claim = "R02PROBE R02LONGID::primary " + ("lorem ipsum " * 300)
    long_entry = env.published_entry(
        long_claim,
        title="R02PROBE R02LONGID::primary long result",
        tags=["R02PROBE", "R02LONGID::primary"],
        conditions="long diagnostic output",
    )
    short_entry = env.published_entry(
        "R02PROBE concise result",
        title="R02PROBE short answer",
        tags=["R02PROBE"],
    )
    reader = env.client(label="reader")
    budget = 1200
    envelope = env.call(
        reader,
        "search_compact",
        query="R02PROBE R02LONGID::primary",
        mode="applicable",
        max_results=5,
        max_bytes=budget,
    )
    data = unwrap(envelope)
    assert envelope_bytes(envelope) <= budget
    ids = [item["revision_id"] for item in data["results"]]
    assert short_entry["revision_id"] in ids, data

    if long_entry["revision_id"] in ids:
        long_item = next(item for item in data["results"] if item["revision_id"] == long_entry["revision_id"])
        assert long_item["entry_id"] == long_entry["entry_id"]
        assert long_item["revision_id"] == long_entry["revision_id"]
        assert long_item["claim"] != long_claim or long_item.get("warnings")
        detail = env.ok(
            reader,
            "get_entry",
            entry_id=long_item["entry_id"],
            revision_id=long_item["revision_id"],
        )
        assert detail["claim"] == long_claim
    else:
        assert data.get("next_cursor") or data.get("warnings") or data.get("incomplete")

    cursor = data.get("next_cursor")
    seen_cursors: set[str] = set()
    pages = 0
    while cursor:
        assert cursor not in seen_cursors, "cursor loop detected"
        seen_cursors.add(cursor)
        pages += 1
        assert pages <= 10
        page_envelope = env.call(
            reader,
            "search_compact",
            query="R02PROBE R02LONGID::primary",
            mode="applicable",
            max_results=5,
            max_bytes=budget,
            cursor=cursor,
        )
        assert envelope_bytes(page_envelope) <= budget
        page = unwrap(page_envelope)
        cursor = page.get("next_cursor")


def test_R03_half_open_validity_boundaries_across_search_paths(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    base = env.clock.now
    t0 = base + 3600.0
    t1 = t0 + 100.0
    operator = env.make_operator()
    entries: dict[str, dict[str, Any]] = {}
    windows = {
        "A": (iso_at(t0), iso_at(t1)),
        "B": (None, iso_at(t0)),
        "C": (iso_at(t0), None),
        "D": (None, iso_at(t1)),
    }
    for label, (valid_from, valid_until) in windows.items():
        entry: dict[str, Any] = {
            "kind": "observation",
            "title": f"R03WINDOW {label}",
            "claim": f"R03WINDOW entry {label}",
            "tags": ["R03WINDOW", label],
        }
        if valid_from is not None:
            entry["valid_from"] = valid_from
        if valid_until is not None:
            entry["valid_until"] = valid_until
        result = env.ok(operator, "record", namespace="shared", entry=entry)["entry"]
        entries[label] = result
    reader = env.client(label="reader")

    def expected(at: float) -> set[str]:
        return {
            entries[label]["revision_id"]
            for label in ("A", "B", "C", "D")
            if (t0 <= at or windows[label][0] is None)
            and (at < t1 if label in {"A", "D"} else (at < t0 if label == "B" else True))
        }

    checkpoints = [t0 - 1.0, t0, t0 + 50.0, t1 - 1.0, t1, t1 + 1.0]
    for at in checkpoints:
        env.clock.now = at
        wanted = expected(at)
        compact = _search_revs(env, reader, "R03WINDOW")
        assert {item["revision_id"] for item in compact["results"]} == wanted, (at, compact)
        legacy = env.ok(
            reader,
            "search",
            query="R03WINDOW",
            max_results=10,
            max_bytes=4000,
        )
        assert {item["revision_id"] for item in legacy["results"]} == wanted, (at, legacy)
        for mode in ("immediate", "verified"):
            context = env.ok(
                reader,
                "get_context",
                task="R03WINDOW",
                mode=mode,
                format="compact",
                max_bytes=2000,
            )
            assert {item["revision_id"] for item in context["results"]} == wanted, (at, mode, context)


def test_R03_soft_review_after_warns_without_hiding(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    author = env.client(label="author")
    item = env.capture(
        author,
        event="checkpoint",
        items=[
            checkpoint_item(
                entry_payload(
                    "R03SOFT stale review date probe",
                    title="R03SOFT finding",
                ),
                review_after=iso_at(env.clock.now - 86400.0),
            )
        ],
    )["items"][0]
    env.publish(item["entry_id"], item["revision_id"], evidence_class="source_checked")
    reader = env.client(label="reader")
    results = _search_revs(env, reader, "R03SOFT", max_bytes=2400)
    by_revision = {entry["revision_id"]: entry for entry in results["results"]}
    assert item["revision_id"] in by_revision, results
    text = json.dumps(results, ensure_ascii=False).lower()
    assert any(term in text for term in ("review_after", "review date", "stale", "revalidate", "review"))


def test_R04_applicability_matrix_direct() -> None:
    from knowlage_mcp.models import Applicability, Scope, ScopeMatch
    from knowlage_mcp.policy import match_applicability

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
    from knowlage_mcp.models import Applicability, Scope, ScopeMatch
    from knowlage_mcp.policy import match_applicability, normalize_dimension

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


def test_R04_service_applicability_rows_and_casing(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    author = env.make_operator()

    def publish(
        claim: str,
        title: str,
        *,
        scope: dict[str, Any],
        applies_all: Sequence[str] = (),
        tags: Sequence[str] = (),
        **extra: Any,
    ) -> dict[str, Any]:
        entry = entry_payload(claim, title=title, scope=scope, tags=list(tags), **extra)
        item = env.capture(
            author,
            event="checkpoint",
            items=[
                checkpoint_item(
                    entry,
                    applies_all=applies_all,
                    scope_mode="broad" if applies_all else None,
                    topics=["project/r04"],
                )
            ],
        )["items"][0]
        lifecycle = env.scalar(
            "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (item["revision_id"],)
        )
        if lifecycle == "candidate":
            env.publish(
                item["entry_id"],
                item["revision_id"],
                tags=tags,
                evidence_class="source_checked",
            )
        return item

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
        source_role="agent_reported_user",
        tags=("r04-global",),
    )
    reader = env.client(label="reader")

    applicable = _search_revs(
        env,
        reader,
        "R04MATCH",
        scope={"repository": "alpaka", "backend": "cuda", "compiler": "clang"},
        mode="applicable",
        max_bytes=8000,
        max_results=10,
    )
    applicable_ids = {item["revision_id"] for item in applicable["results"]}
    assert rule["revision_id"] in applicable_ids, applicable
    assert global_rule["revision_id"] in applicable_ids, applicable
    assert unknown["revision_id"] not in applicable_ids, "unknown dimension was treated as unrestricted"
    assert host_rule["revision_id"] not in applicable_ids, "known mismatch was returned"

    host_mismatch = _search_revs(
        env,
        reader,
        "R04MATCH host hal result",
        scope={"host": "Frontier"},
        mode="exploratory",
        max_bytes=8000,
        max_results=10,
    )
    assert host_rule["revision_id"] not in {item["revision_id"] for item in host_mismatch["results"]}

    commit_mismatch = _search_revs(
        env,
        reader,
        "R04MATCH commit abc123 result",
        scope={"commit": "def456"},
        mode="exploratory",
        max_bytes=8000,
        max_results=10,
    )
    assert commit_rule["revision_id"] not in {item["revision_id"] for item in commit_mismatch["results"]}

    exploratory = _search_revs(
        env,
        reader,
        "R04MATCH compiler gcc-15",
        scope={"repository": "alpaka", "backend": "cuda"},
        mode="exploratory",
        max_bytes=8000,
        max_results=10,
    )
    exploratory_by_rev = {item["revision_id"]: item for item in exploratory["results"]}
    assert unknown["revision_id"] in exploratory_by_rev, exploratory
    qualified = exploratory_by_rev.get(compiler_rule["revision_id"])
    assert qualified is not None, exploratory
    assert "gcc-15" in json.dumps(qualified, ensure_ascii=False)
    assert qualified.get("warnings") or qualified.get("conditions")

    broad_casing = _search_revs(
        env,
        reader,
        "R04MATCH applicable repository rule",
        scope={"repository": "ALPAKA", "backend": "CUDA", "compiler": "CLANG"},
        mode="applicable",
        max_bytes=8000,
        max_results=10,
    )
    assert rule["revision_id"] in {item["revision_id"] for item in broad_casing["results"]}


@pytest.mark.parametrize("lane", ["lexical", "hybrid_fake", "hybrid_unavailable"])
def test_R05_special_characters_unicode_identifiers_and_scope_loss(tmp_path: Path, lane: str) -> None:
    env = build_acceptance_env(tmp_path / lane, lane=lane)
    try:
        operator = env.make_operator()
        identifier = env.ok(
            operator,
            "record",
            namespace="shared",
            entry=entry_payload(
                "C++ identifier SimdPtr::shift fails with template<typename T>",
                title="SimdPtr::shift failure",
                scope={"repository": "alpaka"},
                tags=["c++", "simd"],
            ),
        )["entry"]
        phrase = env.ok(
            operator,
            "record",
            namespace="shared",
            entry=entry_payload(
                'error: "missing include" in std::vector<int> Größe naïve',
                title='quotes "missing include"',
                scope={"repository": "alpaka"},
            ),
        )["entry"]
        umlaut = env.ok(
            operator,
            "record",
            namespace="shared",
            entry=entry_payload(
                "Größe größer naïve compiler warning 🚀",
                title="Größe warning",
            ),
        )["entry"]
        scope_target = env.ok(
            operator,
            "record",
            namespace="shared",
            entry=entry_payload(
                "R05SCOPE probe target right scope",
                title="R05SCOPE target",
                scope={"repository": "alpaka"},
            ),
        )["entry"]
        for index in range(8):
            env.ok(
                operator,
                "record",
                namespace="shared",
                entry=entry_payload(
                    f"R05SCOPE probe distractor {index}",
                    title=f"R05SCOPE distractor {index}",
                    scope={"repository": "picongpu"},
                ),
            )
        # A separate identifier entry that must stay out of the alpaka scope filter.
        hip = env.ok(
            operator,
            "record",
            namespace="shared",
            entry=entry_payload(
                "hipStreamLegacy returned nullptr",
                title="hipStreamLegacy issue",
                scope={"repository": "picongpu"},
            ),
        )["entry"]
        if lane == "hybrid_fake":
            env.service.index_rebuild()
        reader = env.client(label="reader")

        for query in ("SimdPtr::shift", "SimdPtr::shift template<typename T>"):
            result = _search_revs(
                env,
                reader,
                query,
                scope={"repository": "alpaka"},
                mode="applicable",
                max_bytes=4000,
            )
            assert identifier["revision_id"] in {item["revision_id"] for item in result["results"]}

        quoted = _search_revs(env, reader, '"missing include"', max_bytes=4000)
        assert phrase["revision_id"] in {item["revision_id"] for item in quoted["results"]}

        unicode_envelope = env.call(
            reader,
            "search_compact",
            query="Größe größer naïve",
            mode="applicable",
            max_results=5,
            max_bytes=2400,
        )
        unicode_data = unwrap(unicode_envelope)
        assert umlaut["revision_id"] in {item["revision_id"] for item in unicode_data["results"]}
        encoded = json.dumps(unicode_data, ensure_ascii=False)
        assert "Größe" in encoded
        encoded.encode("utf-8").decode("utf-8")
        json.loads(encoded)

        scoped = _search_revs(
            env,
            reader,
            "R05SCOPE probe",
            scope={"repository": "alpaka"},
            mode="applicable",
            max_results=1,
            max_bytes=4000,
        )
        assert [item["revision_id"] for item in scoped["results"]] == [scope_target["revision_id"]]
        assert hip["revision_id"] not in {
            item["revision_id"]
            for item in _search_revs(
                env,
                reader,
                "hipStreamLegacy",
                scope={"repository": "alpaka"},
                mode="applicable",
            )["results"]
        }

        before_entries = env.count("entries")
        for injection in ("'; DROP TABLE entries; --", '" OR 1=1 --', "NEAR(alpha beta, 5)"):
            injection_envelope = env.call(
                reader,
                "search_compact",
                query=injection,
                mode="applicable",
                max_results=5,
                max_bytes=2400,
            )
            assert injection_envelope["ok"] is True, injection_envelope
            json.loads(json.dumps(injection_envelope, ensure_ascii=False))
        assert env.count("entries") == before_entries
        assert "entries" in env.table_names()
    finally:
        env.close()


def test_R06_conflicting_candidate_under_tiny_budget_is_marked(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    published = env.published_entry(
        "R06CONFLICT flag A makes the build succeed",
        title="R06CONFLICT build result",
        conditions="flag A",
        scope={"repository": "alpaka", "backend": "cuda"},
    )
    author = env.client(label="author")
    proposal = env.capture(
        author,
        event="checkpoint",
        items=[
            checkpoint_item(
                entry_payload(
                    "R06CONFLICT flag A makes the build fail",
                    title="R06CONFLICT build result",
                    conditions="flag A",
                    scope={"repository": "alpaka", "backend": "cuda"},
                    provenance=[{"to_revision_id": published["revision_id"], "relation": "contradicts"}],
                ),
                entry_id=published["entry_id"],
                expected_revision=published["revision_id"],
            )
        ],
    )["items"][0]
    candidate_revision = proposal.get("revision_id") or proposal.get("pending_revision_id")
    assert candidate_revision
    assert (
        env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (published["entry_id"],))
        == published["revision_id"]
    )

    reader = env.client(label="reader")
    budget = 1100
    envelope = env.call(
        reader,
        "search_compact",
        query="R06CONFLICT flag A build",
        mode="applicable",
        max_results=5,
        max_bytes=budget,
    )
    data = unwrap(envelope)
    assert envelope_bytes(envelope) <= budget
    returned_revisions = {item["revision_id"] for item in data["results"]}
    combined = json.dumps(data, ensure_ascii=False).lower()
    conflict_words = ("conflict", "disput", "pending", "correction", "contradict")

    assert returned_revisions <= {published["revision_id"], candidate_revision}
    if {published["revision_id"], candidate_revision} <= returned_revisions:
        assert any(item.get("entry_id") and item.get("revision_id") for item in data["results"])
        assert any(word in combined for word in conflict_words) or any(
            item.get("disputed") or item.get("pending_correction") or item.get("lifecycle") == "candidate"
            for item in data["results"]
        ), data
    elif returned_revisions:
        item = data["results"][0]
        assert item.get("entry_id") and item.get("revision_id")
        assert any(word in combined for word in conflict_words) or (
            item.get("disputed") or item.get("pending_correction")
        ), data
        assert data.get("warnings") or item.get("warnings") or item.get("disputed")
    else:
        assert any(word in combined for word in conflict_words), data
        assert data.get("warnings"), data

    for text in (json.dumps(data, ensure_ascii=False),):
        assert "flag a makes" not in text.lower() or any(
            word in text.lower() for word in (*conflict_words, "candidate", "unverified")
        )


def test_R07_serialized_envelope_budget_tokens_utf8_and_pagination(
    lexical_env: AcceptanceEnv,
) -> None:
    env = lexical_env
    operator = env.make_operator()
    long_tags = [f"tag-{index}-" + ("x" * 40) for index in range(32)]
    for index in range(12):
        env.ok(
            operator,
            "record",
            namespace="shared",
            entry=entry_payload(
                f'R07BUDGET entry {index} "quoted" \\ backslash Größe 🚀 ' + ("padding " * 30),
                title=f"R07BUDGET entry {index}",
                tags=long_tags,
                conditions="escaped condition Größe",
            ),
        )
    utf8_entry = env.ok(
        operator,
        "record",
        namespace="shared",
        entry=entry_payload(
            "R07UTF8 " + ("Größe 🚀 " * 120),
            title="R07UTF8 multibyte entry",
        ),
    )["entry"]
    reader = env.client(label="reader")

    startup_envelope = env.call(
        reader,
        "get_context",
        task="R07BUDGET",
        mode="immediate",
        format="compact",
    )
    startup = unwrap(startup_envelope)
    assert envelope_bytes(startup_envelope) <= 2000
    assert len(startup["results"]) <= 5
    assert_token_estimate(startup, startup_envelope)

    compact_envelope = env.call(
        reader,
        "search_compact",
        query="R07BUDGET",
        mode="applicable",
        max_results=10,
        max_bytes=2400,
    )
    compact = unwrap(compact_envelope)
    assert envelope_bytes(compact_envelope) <= 2400
    assert len(compact["results"]) <= 10
    assert_token_estimate(compact, compact_envelope)
    json.loads(json.dumps(compact, ensure_ascii=False))

    utf8_envelope = env.call(
        reader,
        "search_compact",
        query="R07UTF8",
        mode="applicable",
        max_results=5,
        max_bytes=1200,
    )
    utf8_data = unwrap(utf8_envelope)
    assert envelope_bytes(utf8_envelope) <= 1200
    assert_token_estimate(utf8_data, utf8_envelope)
    data_text = json.dumps(utf8_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert len(data_text.encode("utf-8")) > len(data_text)
    assert any(item["revision_id"] == utf8_entry["revision_id"] for item in utf8_data["results"])
    assert utf8_data["estimated_tokens"] >= math.ceil(len(data_text.encode("utf-8")) / 4) - 2

    impossible = env.call(
        reader,
        "search_compact",
        query="R07BUDGET",
        mode="applicable",
        max_results=5,
        max_bytes=1,
    )
    error = assert_error(impossible, "INVALID_ARGUMENT")
    assert isinstance(error.get("details", {}).get("min_bytes"), int)

    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    while True:
        pages += 1
        assert pages <= 20, "search_compact pagination did not terminate"
        arguments: dict[str, Any] = {
            "query": "R07BUDGET",
            "mode": "applicable",
            "max_results": 2,
            "max_bytes": 1800,
        }
        if cursor is not None:
            arguments["cursor"] = cursor
        page_envelope = env.call(reader, "search_compact", **arguments)
        assert envelope_bytes(page_envelope) <= 1800
        page = unwrap(page_envelope)
        assert_token_estimate(page, page_envelope)
        next_cursor = page.get("next_cursor")
        if next_cursor is None:
            break
        assert next_cursor not in seen_cursors, "search_compact repeated a cursor"
        seen_cursors.add(next_cursor)
        cursor = next_cursor


class StaleFirstReranker:
    name = "stale-first"
    available = True

    def __init__(self, stale_ids: list[str]) -> None:
        self.stale_ids = stale_ids

    def rerank(self, query: str, candidates: Any, top_n: int) -> list[str]:
        del query, top_n
        own = [candidate.entry_id for candidate in candidates]
        return [*self.stale_ids, *own]

    def health(self) -> dict[str, Any]:
        return {"name": self.name, "available": True}


def test_R08_stale_vector_hits_rejected_even_if_reranker_first(hybrid_env: AcceptanceEnv) -> None:
    env = hybrid_env
    live = env.published_entry(
        "R08VECTOR live lexical publication",
        title="R08VECTOR live",
    )
    superseded_base = env.published_entry(
        "R08VECTOR superseded older evidence",
        title="R08VECTOR superseded",
    )
    corrected = env.service.memory_correct(
        superseded_base["entry_id"],
        superseded_base["revision_id"],
        "R08VECTOR superseded current replacement",
    )
    assert corrected.created is True
    personal = env.service.memory_add(
        kind="observation",
        namespace="personal",
        text="R08VECTOR UNSECRETPERSONAL personal content",
        title="R08VECTOR personal",
    )
    forgotten = env.published_entry(
        "R08VECTOR FORGOTTENCONTENT forgotten evidence",
        title="R08VECTOR forgotten",
    )
    env.service.index_rebuild()
    env.service.memory_forget(forgotten["entry_id"])

    query = "R08VECTOR live lexical"
    vector = env.registry.embedding.embed([query])[0]
    assert env.fake is not None
    env.fake.add_stale(
        superseded_base["entry_id"],
        superseded_base["revision_id"],
        namespace="shared",
        vector=vector,
        claim="R08VECTOR superseded older evidence",
        lifecycle="published",
    )
    env.fake.add_stale(
        personal.entry.entry_id,
        personal.entry.revision_id,
        namespace="shared",
        vector=vector,
        claim="R08VECTOR UNSECRETPERSONAL personal content",
        lifecycle="published",
    )
    env.fake.add_stale(
        forgotten["entry_id"],
        forgotten["revision_id"],
        namespace="shared",
        vector=vector,
        claim="R08VECTOR FORGOTTENCONTENT forgotten evidence",
        lifecycle="published",
    )
    env.service.integrations.reranker = StaleFirstReranker(
        [
            superseded_base["entry_id"],
            personal.entry.entry_id,
            forgotten["entry_id"],
        ]
    )
    reader = env.client(label="reader")
    result_envelope = env.call(
        reader,
        "search_compact",
        query=query,
        mode="applicable",
        max_results=10,
        max_bytes=4000,
    )
    result = unwrap(result_envelope)
    ids = {item["entry_id"] for item in result["results"]}
    revision_ids = {item["revision_id"] for item in result["results"]}
    assert live["entry_id"] in ids, result
    stale_pairs = {
        (superseded_base["entry_id"], superseded_base["revision_id"]),
        (personal.entry.entry_id, personal.entry.revision_id),
        (forgotten["entry_id"], forgotten["revision_id"]),
    }
    returned_pairs = {(item["entry_id"], item["revision_id"]) for item in result["results"]}
    assert not (stale_pairs & returned_pairs), result
    stale_revision_ids = {
        superseded_base["revision_id"],
        personal.entry.revision_id,
        forgotten["revision_id"],
    }
    stale_entry_ids = {personal.entry.entry_id, forgotten["entry_id"]}
    assert not (stale_revision_ids & revision_ids), result
    assert not (stale_entry_ids & ids), result
    serialized = json.dumps(result_envelope, ensure_ascii=False)
    for forbidden in (
        "UNSECRETPERSONAL",
        "FORGOTTENCONTENT",
        *stale_revision_ids,
        *stale_entry_ids,
    ):
        assert forbidden not in serialized

    legacy_envelope = env.call(reader, "search", query=query, max_results=10, max_bytes=4000)
    legacy = unwrap(legacy_envelope)
    legacy_ids = {item["entry_id"] for item in legacy["results"]}
    legacy_revisions = {item["revision_id"] for item in legacy["results"]}
    assert live["entry_id"] in legacy_ids
    legacy_pairs = {(item["entry_id"], item["revision_id"]) for item in legacy["results"]}
    assert not (stale_pairs & legacy_pairs)
    assert not (stale_entry_ids & legacy_ids)
    assert not (stale_revision_ids & legacy_revisions)


def test_R08_unavailable_vector_lexical_fallback(tmp_path: Path) -> None:
    env = build_acceptance_env(tmp_path, lane="hybrid_unavailable")
    try:
        live = env.published_entry(
            "R08UNAVAILABLE offline lexical match",
            title="R08UNAVAILABLE live",
        )
        reader = env.client(label="reader")
        envelope = env.call(
            reader,
            "search_compact",
            query="R08UNAVAILABLE offline lexical match",
            mode="applicable",
            max_results=10,
            max_bytes=4000,
        )
        data = unwrap(envelope)
        assert live["revision_id"] in {item["revision_id"] for item in data["results"]}
        serialized = json.dumps(data, ensure_ascii=False)
        assert "R08UNAVAILABLE" in serialized
        if data.get("retrieval_backend") is not None:
            assert data["retrieval_backend"] in {"fts5", "lexical"}
    finally:
        env.close()
