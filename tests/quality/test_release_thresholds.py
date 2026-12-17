# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Release quality gates (guide section 11, Q1) on the deterministic 1,600 tier.

The tier corpus is loaded through the documented ``memory_v2`` tool surface and
evaluated on the held-out split only. Recall@5 requires the labelled gold
revisions; precision@5 counts a query's declared ``related_entry_ids`` as
judged-relevant returned items (F5b semantics); unanswerable queries are
measured separately as a false-positive rate.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.quality

REPO_ROOT = Path(__file__).resolve().parents[2]
TIER_SIZE = 1600
SEED = 1729
EXPECTED_RECALL_TARGET = 0.90
EXPECTED_PRECISION_TARGET = 0.70
EXPECTED_FPR_TARGET = 0.05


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


@pytest.fixture(scope="module")
def release_eval(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    runner = _load_runner()
    root = tmp_path_factory.mktemp("release-tier-1600")
    service, _config = runner._build_service(root, candidate_limit=TIER_SIZE)
    surface = None
    try:
        writer_token, reader_tokens, readable_namespaces = runner._ensure_principals(service, 1)
        surface = runner.InProcessSurface(service)
        targets: list[dict[str, Any]] = []
        rows = runner.iter_tier_entries(TIER_SIZE, SEED, targets=targets)
        seed_retries: list[str] = []
        seeded, seed_stats = runner._seed_tier(surface, writer_token, rows, TIER_SIZE, seed_retries)
        queries = runner.build_tier_queries(TIER_SIZE, SEED, targets)
        metadata = runner.tier_metadata(TIER_SIZE, SEED, targets, queries)
        held_out_queries = [query for query in queries if query["split"] == "held-out"]
        revision_map = runner._resolve_revision_map(seeded)
        state = runner._evaluate_split(
            surface,
            reader_tokens[0],
            held_out_queries,
            seeded,
            revision_map,
            readable_namespaces,
        )
        summary = runner._summarize_eval(state)
        return {
            "runner": runner,
            "seeded": seeded,
            "metadata": metadata,
            "held_out_queries": held_out_queries,
            "summary": summary,
            "seed_stats": seed_stats,
        }
    finally:
        if surface is not None:
            surface.close()
        service.close()


def test_release_targets_are_pinned_to_guide_thresholds(release_eval: dict[str, Any]) -> None:
    runner = release_eval["runner"]
    assert runner.RECALL_TARGET == EXPECTED_RECALL_TARGET
    assert runner.PRECISION_TARGET == EXPECTED_PRECISION_TARGET
    assert runner.UNANSWERABLE_FPR_TARGET == EXPECTED_FPR_TARGET


def test_release_held_out_corpus_shape_and_related_labels(release_eval: dict[str, Any]) -> None:
    queries = release_eval["held_out_queries"]
    answerable = [query for query in queries if query["answerable"]]
    unanswerable = [query for query in queries if not query["answerable"]]
    assert len(queries) == 240
    assert len(answerable) == 180
    assert len(unanswerable) == 60
    assert queries and all(query["split"] == "held-out" for query in queries)
    assert len([query for query in queries if query["expects_pending_warning"]]) > 0
    near_duplicates = [query for query in queries if query["category"] == "near_duplicate"]
    assert near_duplicates
    for query in near_duplicates:
        related = set(query["related_entry_ids"])
        expected = set(query["expected_entry_ids"])
        assert related, f"{query['id']} must declare its judged-related sibling"
        assert related.isdisjoint(expected), f"{query['id']} related id overlaps gold"
        assert not (related & set(query.get("forbidden_entry_ids", [])))


def test_release_recall_at_5_meets_threshold(release_eval: dict[str, Any]) -> None:
    summary = release_eval["summary"]
    assert summary["answerable_queries"] == 180
    assert summary["recall_at_5"] >= EXPECTED_RECALL_TARGET, summary["missed_queries_by_category"]
    assert "missing_gold_entry" not in summary["failure_counts"]


def test_release_precision_at_5_meets_threshold_with_related_semantics(
    release_eval: dict[str, Any],
) -> None:
    summary = release_eval["summary"]
    queries = release_eval["held_out_queries"]
    assert summary["precision_at_5"] >= EXPECTED_PRECISION_TARGET
    assert summary["precision_at_5_micro"] >= EXPECTED_PRECISION_TARGET
    assert summary["related_entry_hits"] > 0
    assert "missing_related_entry" not in summary["failure_counts"]
    assert "forbidden_violations" not in summary["failure_counts"]
    assert any(query["related_entry_ids"] for query in queries if query["category"] == "near_duplicate")


def test_release_unanswerable_false_positive_rate_meets_threshold(
    release_eval: dict[str, Any],
) -> None:
    summary = release_eval["summary"]
    assert summary["unanswerable_queries"] == 60
    assert summary["unanswerable_false_positive_rate"] <= EXPECTED_FPR_TARGET


def test_release_pending_conflict_markers_and_zero_violation_gates(
    release_eval: dict[str, Any],
) -> None:
    summary = release_eval["summary"]
    queries = release_eval["held_out_queries"]
    assert len([query for query in queries if query["expects_pending_warning"]]) > 0
    assert summary["failure_counts"].get("missing_pending_conflict_markers", 0) == 0
    for gate in (
        "unauthorized_disclosures",
        "stale_hard_expired_results",
        "silent_trust_upgrades",
        "oversized_successful_envelopes",
        "candidates_in_verified_mode",
        "tool_errors",
    ):
        assert summary["failure_counts"].get(gate, 0) == 0, (gate, summary["failure_samples"])
