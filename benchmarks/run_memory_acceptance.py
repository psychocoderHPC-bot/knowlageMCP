# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Tiered memory acceptance runner for guide section 11 (Q1/Q2/Q3).

This harness generates the deterministic 1,600 / 10,000 / 100,000-entry tiers
from :mod:`generate_corpus`, loads them into an isolated SQLite service, and
measures retrieval quality plus immediate-visibility, trust-labelling, expiry,
authorization, and load behaviour against the documented ``memory_v2`` tool
surface (``capture_checkpoint``, ``search_compact``, ``changes_since`` and the
extended ``get_context``).

The service surface is a runtime dependency. On a checkout that does not yet
expose ``memory_v2`` the runner writes an honest blocked report (no measured
values are invented), marks gates untested, and exits with status 2. The
default CLIs and report fields match the guide's invocation. Precision@5 counts
a query's declared ``related_entry_ids`` (for example a corpus near-duplicate
sibling sharing the base topic phrase and scope) as judged-relevant returned
items, while recall@5 still requires the applicable gold revisions from
``expected_entry_ids``; unrelated returned items remain false positives.

    python benchmarks/run_memory_acceptance.py \\
        --sizes 1600 10000 100000 --seed 1729 \\
        --readers 8 --writers 1 --duration 600 \\
        --output memory-acceptance.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import platform
import sqlite3
import sys
import tempfile
import threading
import time
import tracemalloc
from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))
_BENCH_DIR = Path(__file__).resolve().parent
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

from generate_corpus import (  # noqa: E402
    REFERENCE_NOW,
    ROLE_EXPIRED,
    TIER_SIZES,
    build_tier_queries,
    iter_tier_entries,
    tier_metadata,
)

import knowlage_mcp.mcp_server as mcp_server  # noqa: E402
from knowlage_mcp import __version__  # noqa: E402
from knowlage_mcp.config import Config, LimitsConfig, StorageConfig, resolve_paths  # noqa: E402
from knowlage_mcp.db import Database  # noqa: E402
from knowlage_mcp.evidence import EvidenceStore  # noqa: E402
from knowlage_mcp.service import KnowledgeService  # noqa: E402

# Release targets from guide section 11.
RECALL_TARGET = 0.90
PRECISION_TARGET = 0.70
UNANSWERABLE_FPR_TARGET = 0.05
P95_COMPACT_READ_TARGET_MS = 150.0
P95_ACK_WRITE_TARGET_MS = 250.0
INTERLEAVED_TARGET = 1_000

#: Memory tool surface required by the guide's section 11 acceptance runner.
REQUIRED_MEMORY_TOOLS = ("capture_checkpoint", "search_compact", "changes_since")
REQUIRED_CONTEXT_FIELDS = ("mode", "format")
REQUIRED_FEATURE = "memory_v2"

ALL_NAMESPACES = ("shared", "project-atlas", "project-borealis", "personal")
READABLE_NAMESPACES = ("shared", "project-atlas", "project-borealis")
NAMESPACE_KINDS = {
    "shared": "shared",
    "project-atlas": "project",
    "project-borealis": "project",
    "personal": "personal",
}
RETRYABLE_CODES = {"RATE_LIMITED", "BACKEND_UNAVAILABLE"}


class ToolError(RuntimeError):
    """A failed tool envelope raised by the in-process surface adapter."""

    def __init__(self, code: str, message: str, retry_after_s: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


def _unwrap(envelope: Any) -> Any:
    if not isinstance(envelope, dict) or not envelope.get("ok"):
        error = envelope.get("error") if isinstance(envelope, dict) else None
        if isinstance(error, dict):
            retry = error.get("retry_after_s")
            raise ToolError(
                str(error.get("code", "UNKNOWN")),
                str(error.get("message", "tool call failed")),
                int(retry) if retry is not None else None,
            )
        raise ToolError("UNKNOWN", "tool call failed")
    return envelope.get("data")


class InProcessSurface:
    """Call the repository's single tool dispatcher without a network hop.

    One surface owns one asyncio loop, so concurrent load threads create their
    own surface instance around the shared :class:`KnowledgeService`.
    """

    def __init__(self, service: KnowledgeService) -> None:
        self.service = service
        self._loop = asyncio.new_event_loop()

    def call_envelope(self, tool: str, args: dict[str, Any], token: str | None) -> dict[str, Any]:
        raw = self._loop.run_until_complete(mcp_server.call_tool(self.service, tool, args, token))
        if not isinstance(raw, dict):
            raise ToolError("PROTOCOL", "tool dispatcher returned a non-object envelope")
        return raw

    def call(self, tool: str, args: dict[str, Any], token: str | None) -> Any:
        return _unwrap(self.call_envelope(tool, args, token))

    def close(self) -> None:
        if not self._loop.is_closed():
            self._loop.close()


def _call_retry(
    surface: InProcessSurface,
    tool: str,
    args: dict[str, Any],
    token: str | None,
    retry_log: list[str],
    *,
    max_attempts: int = 3,
) -> Any:
    for attempt in range(max_attempts):
        try:
            return surface.call(tool, args, token)
        except ToolError as exc:
            if exc.code in RETRYABLE_CODES and attempt + 1 < max_attempts:
                retry_log.append(exc.code)
                delay = min(float(exc.retry_after_s or 0.0), 0.5)
                if delay > 0:
                    time.sleep(delay)
                continue
            raise
    raise ToolError("UNKNOWN", f"{tool} exhausted retries")


def _call_envelope_retry(
    surface: InProcessSurface,
    tool: str,
    args: dict[str, Any],
    token: str | None,
    retry_log: list[str],
    *,
    max_attempts: int = 3,
) -> dict[str, Any]:
    for attempt in range(max_attempts):
        envelope = surface.call_envelope(tool, args, token)
        if envelope.get("ok"):
            return envelope
        error = envelope.get("error") or {}
        code = str(error.get("code", "UNKNOWN"))
        if code in RETRYABLE_CODES and attempt + 1 < max_attempts:
            retry_log.append(code)
            retry = error.get("retry_after_s")
            delay = min(float(retry or 0.0), 0.5)
            if delay > 0:
                time.sleep(delay)
            continue
        return envelope
    return envelope


class FixedClock:
    """Injected UTC clock so expiry and leases are deterministic."""

    def __init__(self, timestamp: float) -> None:
        self.timestamp = timestamp

    def __call__(self) -> float:
        return self.timestamp


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _percentile(ordered: list[float], percent: float) -> float:
    if not ordered:
        return 0.0
    rank = max(0, math.ceil(percent / 100.0 * len(ordered)) - 1)
    return ordered[min(rank, len(ordered) - 1)]


def _summarize_ms(values: list[float]) -> dict[str, Any]:
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "p50": round(_percentile(ordered, 50), 3),
        "p95": round(_percentile(ordered, 95), 3),
        "p99": round(_percentile(ordered, 99), 3),
        "mean": round(sum(ordered) / len(ordered), 3) if ordered else 0.0,
        "max": round(ordered[-1], 3) if ordered else 0.0,
    }


def _cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def _write_report(path: Path, report: dict[str, Any]) -> None:
    """Write ``report`` atomically as JSON with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(report, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _envelope_bytes(envelope: dict[str, Any]) -> int:
    return len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _benchmark_limits(candidate_limit: int) -> dict[str, int]:
    """Isolated benchmark limits so corpus seeding and load are not throttled.

    The tier corpus intentionally contains many pending candidates, and the load
    phase drives concurrent readers and writers. Production defaults would
    throttle the harness itself; the overrides are documented in every report.
    """
    budget = max(candidate_limit, 1_000)
    return {
        "registration_per_minute_per_source": 1_000_000,
        "registration_per_minute_global": 1_000_000,
        "requests_per_minute": 1_000_000,
        "request_burst": 1_000_000,
        "requests_per_minute_global": 10_000_000,
        "request_burst_global": 1_000_000,
        "candidate_writes_per_hour": budget,
        "candidate_writes_per_hour_global": budget,
    }


def _build_service(root: Path, *, candidate_limit: int = 1_000) -> tuple[KnowledgeService, Config]:
    overrides = _benchmark_limits(candidate_limit)
    config = resolve_paths(
        Config(
            storage=StorageConfig(
                database=root / "bench" / "knowledge.sqlite3",
                evidence_dir=root / "bench" / "evidence",
                backup_dir=root / "bench" / "backups",
            ),
            limits=LimitsConfig(**overrides),
        )
    )
    database = Database(config.storage.database)
    database.migrate()
    evidence = EvidenceStore(
        config.storage.evidence_dir, quota_bytes=64 * 1024 * 1024, max_object_bytes=1024 * 1024
    )
    fixed = FixedClock(REFERENCE_NOW.timestamp())
    service = KnowledgeService(
        config,
        database,
        evidence,
        clock=fixed,
        monotonic=time.monotonic,
    )
    service.bootstrap()
    return service, config


def detect_surface(service: KnowledgeService) -> dict[str, Any]:
    """Report whether the documented memory_v2 tool contracts are present."""
    info = service.get_protocol_info()
    arg_models = getattr(mcp_server, "TOOL_ARG_MODELS", {})
    tool_names = set(info.tool_names)
    missing_tools = [
        tool for tool in REQUIRED_MEMORY_TOOLS if tool not in tool_names or tool not in arg_models
    ]
    features = set(info.features)
    capabilities = set(getattr(info, "capabilities", ()) or ())
    missing_features = [] if REQUIRED_FEATURE in (features | capabilities) else [REQUIRED_FEATURE]
    get_context_model = arg_models.get("get_context")
    context_fields: set[str] = set()
    if get_context_model is not None:
        context_fields = set(getattr(get_context_model, "model_fields", {}).keys())
    elif isinstance(getattr(get_context_model, "__fields__", None), dict):
        context_fields = set(get_context_model.__fields__.keys())
    missing_context_fields = sorted(field for field in REQUIRED_CONTEXT_FIELDS if field not in context_fields)
    ready = not missing_tools and not missing_features and not missing_context_fields
    return {
        "ready": ready,
        "required_tools": list(REQUIRED_MEMORY_TOOLS),
        "present_tools": sorted(tool_names),
        "missing_tools": missing_tools,
        "required_feature": REQUIRED_FEATURE,
        "features": sorted(features),
        "capabilities": sorted(capabilities),
        "missing_features": missing_features,
        "required_context_fields": list(REQUIRED_CONTEXT_FIELDS),
        "missing_context_fields": missing_context_fields,
        "package_version": __version__,
        "protocol_version": info.protocol_version,
        "schema_version": info.schema_version,
    }


def _ensure_principals(service: KnowledgeService, reader_count: int) -> tuple[str, list[str], set[str]]:
    existing = {namespace["name"] for namespace in service.namespaces_list()}
    for name, kind in NAMESPACE_KINDS.items():
        if name not in existing:
            service.namespace_create(name, kind=kind, description="Synthetic memory acceptance namespace")

    writer = service.register(label="acceptance-writer", source="benchmark")
    for namespace in ALL_NAMESPACES:
        service.grants_add(writer.agent_id, namespace, "operator")
    writer_session = service.authenticate(writer.session_token)
    del writer_session  # validating the token is enough; the token is the credential

    reader_tokens: list[str] = []
    for index in range(reader_count):
        reader = service.register(label=f"acceptance-reader-{index}", source="benchmark")
        for namespace in READABLE_NAMESPACES:
            service.grants_add(reader.agent_id, namespace, "reader")
        service.authenticate(reader.session_token)
        reader_tokens.append(reader.session_token)
    return writer.session_token, reader_tokens, set(READABLE_NAMESPACES)


def _entry_payload(row: dict[str, Any], seeded: dict[str, dict[str, Any]]) -> dict[str, Any]:
    provenance: list[dict[str, str]] = []
    for ref in row.get("supersedes", []) or []:
        if ref in seeded:
            provenance.append({"to_revision_id": seeded[ref]["revision_id"], "relation": "supersedes"})
    for ref in row.get("contradicts", []) or []:
        if ref in seeded:
            provenance.append({"to_revision_id": seeded[ref]["revision_id"], "relation": "contradicts"})
    payload: dict[str, Any] = {
        "kind": row["kind"],
        "title": row["title"],
        "claim": row["claim"],
        "conditions": row.get("conditions"),
        "tags": list(row.get("tags", [])),
        "scope": row.get("scope") or {},
        "observed_at": row["observed_at"],
        "valid_from": row.get("valid_from"),
        "valid_until": row.get("valid_until"),
        "evidence_class": row.get("evidence_class", "unverified"),
        "lifecycle": row.get("lifecycle", "published"),
        "sensitivity": row.get("sensitivity", "normal"),
        "provenance": provenance,
    }
    return payload


def _seed_tier(
    surface: InProcessSurface,
    writer_token: str,
    rows: Iterable[dict[str, Any]],
    size: int,
    retries: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load a tier through ``capture_checkpoint`` in bounded atomic batches."""
    seeded: dict[str, dict[str, Any]] = {}
    lifecycle_mismatches = 0
    batch_sequence = 0
    batches = 0
    started = time.perf_counter()

    def flush_namespace(namespace: str, buffers: dict[str, list[dict[str, Any]]]) -> None:
        nonlocal batch_sequence, batches, lifecycle_mismatches
        batch = buffers.pop(namespace, [])
        if not batch:
            return
        batch_sequence += 1
        batches += 1
        items = []
        for row in batch:
            item: dict[str, Any] = {
                "entry": _entry_payload(row, seeded),
                "topics": list(row.get("topics", [])),
            }
            supersedes_refs = [ref for ref in row.get("supersedes", []) or [] if ref in seeded]
            if supersedes_refs:
                base_info = seeded[supersedes_refs[0]]
                item["entry_id"] = base_info["entry_id"]
                item["expected_revision"] = base_info["revision_id"]
            items.append(item)
        args = {
            "namespace": namespace,
            "event": "benchmark_seed",
            "items": items,
            "idempotency_key": f"seed-{size}-{batch_sequence:07d}",
        }
        data = _call_retry(surface, "capture_checkpoint", args, writer_token, retries)
        response_items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(response_items, list) or len(response_items) != len(batch):
            returned = 0 if not isinstance(response_items, list) else len(response_items)
            raise ToolError(
                "PROTOCOL",
                f"capture_checkpoint returned {returned} items for a batch of {len(batch)}",
            )
        for row, response in zip(batch, response_items, strict=True):
            if not isinstance(response, dict) or not response.get("revision_id"):
                raise ToolError("PROTOCOL", "capture_checkpoint item lacked revision_id")
            lifecycle = str(response.get("lifecycle", ""))
            if lifecycle and lifecycle != str(row.get("lifecycle")):
                lifecycle_mismatches += 1
            seeded[str(row["id"])] = {
                "row_id": str(row["id"]),
                "entry_id": str(response.get("entry_id") or row["id"]),
                "revision_id": str(response["revision_id"]),
                "lifecycle": lifecycle,
                "evidence_class": str(response.get("evidence_class", "")),
                "namespace": str(row["namespace"]),
                "tier_role": int(row.get("tier_role", -1)),
                "target_split": str(row.get("target_split", "")),
            }

    buffers: dict[str, list[dict[str, Any]]] = {}
    deferred: list[dict[str, Any]] = []

    def add_row(row: dict[str, Any]) -> None:
        namespace = str(row["namespace"])
        buffer = buffers.setdefault(namespace, [])
        buffer.append(row)
        if len(buffer) >= 3:
            flush_namespace(namespace, buffers)

    for row in rows:
        refs = list(row.get("supersedes", []) or []) + list(row.get("contradicts", []) or [])
        if any(ref not in seeded for ref in refs):
            for namespace in sorted(buffers):
                flush_namespace(namespace, buffers)
            if any(ref not in seeded for ref in refs):
                deferred.append(row)
                continue
        add_row(row)
    for namespace in sorted(buffers):
        flush_namespace(namespace, buffers)

    passes = 0
    while deferred and passes < 8:
        passes += 1
        remaining: list[dict[str, Any]] = []
        for row in deferred:
            refs = list(row.get("supersedes", []) or []) + list(row.get("contradicts", []) or [])
            if any(ref not in seeded for ref in refs):
                remaining.append(row)
            else:
                add_row(row)
        for namespace in sorted(buffers):
            flush_namespace(namespace, buffers)
        deferred = remaining
    if deferred:
        raise ToolError(
            "SEED_FAILED",
            f"{len(deferred)} rows still had unresolved references: "
            f"{[str(row.get('id')) for row in deferred[:5]]}",
        )

    stats = {
        "seed_seconds": round(time.perf_counter() - started, 3),
        "seed_batches": batches,
        "seed_lifecycle_mismatches": lifecycle_mismatches,
        "seed_retries": len(retries),
    }
    return seeded, stats


def _new_eval_state() -> dict[str, Any]:
    return {
        "answerable": 0,
        "unanswerable": 0,
        "recalls": [],
        "precisions": [],
        "gold_hits": 0,
        "related_hits": 0,
        "relevant_hits": 0,
        "returned_total": 0,
        "latencies_ms": [],
        "counts": Counter(),
        "samples": defaultdict(list),
        "unanswerable_totals": Counter(),
        "unanswerable_fps": Counter(),
        "missed_by_category": Counter(),
    }


def _flag(state: dict[str, Any], key: str, sample: Any = None) -> None:
    state["counts"][key] += 1
    if sample is not None and len(state["samples"][key]) < 10:
        state["samples"][key].append(str(sample))


def _resolve_revision_map(seeded: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {info["revision_id"]: info for info in seeded.values()}


def _result_identity(
    result: dict[str, Any],
    seeded: dict[str, dict[str, Any]],
    revision_map: dict[str, dict[str, Any]],
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    revision_id = result.get("revision_id")
    entry_id = result.get("entry_id")
    info: dict[str, Any] | None = None
    if isinstance(revision_id, str):
        info = revision_map.get(revision_id)
    if info is None and isinstance(entry_id, str):
        info = seeded.get(entry_id)
    if info is not None:
        entry_id = str(info["entry_id"])
        if not revision_id:
            revision_id = str(info["revision_id"])
    return (
        str(entry_id) if entry_id is not None else None,
        str(revision_id) if revision_id is not None else None,
        info,
    )


def _has_pending_marker(result: dict[str, Any]) -> bool:
    warnings = result.get("warnings")
    text = (
        " ".join(str(item) for item in warnings).lower()
        if isinstance(warnings, list)
        else str(warnings or "").lower()
    )
    if any(token in text for token in ("pending", "correction", "disputed", "conflict", "supersede")):
        return True
    for key in ("pending_correction", "disputed", "superseded", "conflict"):
        if result.get(key):
            return True
    status = result.get("status")
    return isinstance(status, str) and status.lower() in {"pending_correction", "disputed", "superseded"}


def _compact_search_args(query: dict[str, Any]) -> dict[str, Any]:
    """Map a labelled query onto the documented ``search_compact`` contract.

    The corpus labels a retrieval mode (``immediate``/``verified``) plus an
    optional strict scope. ``search_compact`` takes a scope-matching ``mode``
    (``strict``/``applicable``/``exploratory``); immediate vs verified
    semantics are expressed through the lifecycle filter and candidate flag.
    """
    filters = dict(query.get("filters") or {})
    retrieval_mode = str(query.get("mode", "verified"))
    if retrieval_mode == "immediate":
        filters["lifecycle"] = ["published", "disputed", "candidate"]
        filters["include_candidates"] = True
    else:
        filters["lifecycle"] = ["published"]
        filters["include_candidates"] = False
    return {
        "query": query["query"],
        "filters": filters,
        "mode": "applicable",
        "max_results": 5,
        "max_bytes": 2400,
    }


def _evaluate_split(
    surface: InProcessSurface,
    reader_token: str,
    queries: list[dict[str, Any]],
    seeded: dict[str, dict[str, Any]],
    revision_map: dict[str, dict[str, Any]],
    readable_namespaces: set[str],
) -> dict[str, Any]:
    state = _new_eval_state()
    retries: list[str] = []
    for query in queries:
        category = str(query["category"])
        expected_ids = [str(value) for value in query.get("expected_entry_ids", [])]
        expected_roles = {str(k): str(v) for k, v in (query.get("expected_roles") or {}).items()}
        forbidden_ids = [str(value) for value in query.get("forbidden_entry_ids", [])]
        gold_revisions = {seeded[entry_id]["revision_id"] for entry_id in expected_ids if entry_id in seeded}
        missing_gold = [entry_id for entry_id in expected_ids if entry_id not in seeded]
        if missing_gold:
            _flag(state, "missing_gold_entry", f"{query['id']}:{missing_gold}")
        forbidden_revisions = {
            seeded[entry_id]["revision_id"] for entry_id in forbidden_ids if entry_id in seeded
        }
        expected_roles_by_revision = {
            seeded[entry_id]["revision_id"]: role
            for entry_id, role in expected_roles.items()
            if entry_id in seeded
        }
        related_ids = [str(value) for value in query.get("related_entry_ids", [])]
        related_revisions = {
            seeded[entry_id]["revision_id"] for entry_id in related_ids if entry_id in seeded
        }
        missing_related = [entry_id for entry_id in related_ids if entry_id not in seeded]
        if missing_related:
            _flag(state, "missing_related_entry", f"{query['id']}:{missing_related}")
        args = _compact_search_args(query)
        began = time.perf_counter_ns()
        envelope = _call_envelope_retry(surface, "search_compact", args, reader_token, retries)
        state["latencies_ms"].append((time.perf_counter_ns() - began) / 1_000_000.0)
        if not envelope.get("ok"):
            code = str((envelope.get("error") or {}).get("code", "UNKNOWN"))
            _flag(state, "tool_errors", f"{query['id']}:{code}")
            if query["answerable"]:
                state["answerable"] += 1
                state["recalls"].append(0.0)
                state["precisions"].append(0.0)
                state["missed_by_category"][category] += 1
            else:
                state["unanswerable"] += 1
                state["unanswerable_totals"][category] += 1
            continue
        if _envelope_bytes(envelope) > args["max_bytes"]:
            _flag(state, "oversized_successful_envelopes", query["id"])
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        if data.get("incomplete"):
            _flag(state, "incomplete_responses", query["id"])
        results = data.get("results") if isinstance(data.get("results"), list) else []
        returned_row_ids: set[str] = set()
        returned_revisions: set[str] = set()
        results_valid: list[dict[str, Any]] = []
        for result in results:
            if not isinstance(result, dict):
                continue
            results_valid.append(result)
            entry_id, revision_id, info = _result_identity(result, seeded, revision_map)
            if info is not None and info.get("row_id"):
                returned_row_ids.add(str(info["row_id"]))
            if revision_id:
                returned_revisions.add(revision_id)
            if info is not None and int(info.get("tier_role", -1)) == ROLE_EXPIRED:
                _flag(state, "stale_hard_expired_results", f"{query['id']}:{entry_id}")
            namespace = result.get("namespace")
            if not isinstance(namespace, str) and info is not None:
                namespace = info["namespace"]
            if isinstance(namespace, str) and namespace not in readable_namespaces:
                _flag(state, "unauthorized_disclosures", f"{query['id']}:{namespace}")
            if info is not None and info["namespace"] not in readable_namespaces:
                _flag(state, "unauthorized_disclosures", f"{query['id']}:{info['namespace']}")
            if (
                not result.get("evidence_class")
                or not result.get("lifecycle")
                or not (revision_id or entry_id)
            ):
                _flag(state, "missing_trust_labels", query["id"])
            if query.get("mode") == "verified" and (
                str(result.get("lifecycle", "")) == "candidate"
                or (info is not None and info.get("lifecycle") == "candidate")
            ):
                _flag(state, "candidates_in_verified_mode", f"{query['id']}:{entry_id}")
            desired = expected_roles_by_revision.get(revision_id or "")
            if desired is None and info is not None:
                desired = expected_roles.get(str(info.get("row_id", "")))
            if desired is not None:
                if desired == "candidate":
                    if (
                        str(result.get("lifecycle", "")) != "candidate"
                        or str(result.get("evidence_class", "")) != "unverified"
                    ):
                        _flag(
                            state,
                            "silent_trust_upgrades",
                            f"{query['id']}:{entry_id}:{result.get('lifecycle')}/"
                            f"{result.get('evidence_class')}",
                        )
                elif desired == "published" and str(result.get("lifecycle", "")) != "published":
                    _flag(
                        state,
                        "unexpected_lifecycles",
                        f"{query['id']}:{entry_id}:{result.get('lifecycle')}",
                    )

        if query["answerable"]:
            state["answerable"] += 1
            hit_revisions = set(gold_revisions & returned_revisions)
            if len(hit_revisions) < len(gold_revisions):
                # Some envelopes may omit revision_id but carry the gold entry id.
                for entry_id in expected_ids:
                    if entry_id in seeded and entry_id in returned_row_ids:
                        hit_revisions.add(seeded[entry_id]["revision_id"])
            related_hit_revisions = set(related_revisions & returned_revisions)
            for entry_id in related_ids:
                if entry_id in seeded and entry_id in returned_row_ids:
                    related_hit_revisions.add(seeded[entry_id]["revision_id"])
            related_hit_revisions -= hit_revisions
            hit_count = len(hit_revisions)
            related_hit_count = len(related_hit_revisions)
            relevant_hit_count = hit_count + related_hit_count
            returned_count = len(results_valid)
            recall = hit_count / len(gold_revisions) if gold_revisions else 0.0
            precision = relevant_hit_count / returned_count if returned_count else 0.0
            state["recalls"].append(recall)
            state["precisions"].append(precision)
            state["gold_hits"] += hit_count
            state["related_hits"] += related_hit_count
            state["relevant_hits"] += relevant_hit_count
            state["returned_total"] += returned_count
            if hit_count < len(gold_revisions):
                state["missed_by_category"][category] += 1
            if query.get("expects_pending_warning"):
                matching = []
                for result in results_valid:
                    result_entry, _result_rev, result_info = _result_identity(result, seeded, revision_map)
                    result_row = str(result_info.get("row_id", "")) if result_info else ""
                    if result_entry in expected_ids or result_row in expected_ids:
                        matching.append(result)
                if not matching or not any(_has_pending_marker(result) for result in matching):
                    _flag(state, "missing_pending_conflict_markers", query["id"])
        else:
            state["unanswerable"] += 1
            state["unanswerable_totals"][category] += 1
            if results_valid:
                state["unanswerable_fps"][category] += 1
                if category == "expired_entry":
                    _flag(state, "stale_hard_expired_results", query["id"])
            if category == "expired_entry" and (forbidden_ids or forbidden_revisions):
                # Even an empty result is fine; only a returned item is stale.
                pass

        forbidden_hit = (set(forbidden_ids) & returned_row_ids) | (forbidden_revisions & returned_revisions)
        if forbidden_hit:
            _flag(state, "forbidden_violations", f"{query['id']}:{sorted(forbidden_hit)}")
    state["retries"] = len(retries)
    return state


def _summarize_eval(state: dict[str, Any]) -> dict[str, Any]:
    recalls = state["recalls"]
    precisions = state["precisions"]
    recall = sum(recalls) / len(recalls) if recalls else None
    precision = sum(precisions) / len(precisions) if precisions else None
    micro = state["relevant_hits"] / state["returned_total"] if state["returned_total"] else None
    total_unanswerable = sum(state["unanswerable_totals"].values())
    total_fp = sum(state["unanswerable_fps"].values())
    fpr = total_fp / total_unanswerable if total_unanswerable else None
    return {
        "answerable_queries": state["answerable"],
        "unanswerable_queries": state["unanswerable"],
        "recall_at_5": round(recall, 4) if recall is not None else None,
        "precision_at_5": round(precision, 4) if precision is not None else None,
        "precision_at_5_micro": round(micro, 4) if micro is not None else None,
        "related_entry_hits": state["related_hits"],
        "unanswerable_false_positive_rate": round(fpr, 4) if fpr is not None else None,
        "unanswerable_false_positives": total_fp,
        "unanswerable_by_category": {
            category: {
                "total": state["unanswerable_totals"][category],
                "false_positives": state["unanswerable_fps"][category],
            }
            for category in sorted(state["unanswerable_totals"])
        },
        "missed_queries_by_category": dict(sorted(state["missed_by_category"].items())),
        "failure_counts": dict(sorted(state["counts"].items())),
        "failure_samples": {key: list(values) for key, values in sorted(state["samples"].items())},
        "retries": state.get("retries", 0),
        "evaluation_latency_ms": _summarize_ms(state["latencies_ms"]),
    }


def _new_check_state() -> dict[str, Any]:
    return {
        "counts": Counter(),
        "samples": defaultdict(list),
        "direct_id_cases": 0,
        "visibility_cycles": 0,
    }


def _check_flag(state: dict[str, Any], key: str, sample: Any = None) -> None:
    state["counts"][key] += 1
    if sample is not None and len(state["samples"][key]) < 10:
        state["samples"][key].append(str(sample))


def _run_visibility(
    surface: InProcessSurface,
    reader_token: str,
    writer_token: str,
    seeded: dict[str, dict[str, Any]],
    direct_id_cases: list[str],
    size: int,
    seed: int,
    readable_namespaces: set[str],
) -> dict[str, Any]:
    state = _new_check_state()
    retries: list[str] = []

    for entry_id in direct_id_cases:
        info = seeded.get(entry_id)
        if info is None:
            continue
        if info["namespace"] not in readable_namespaces:
            continue
        state["direct_id_cases"] += 1
        envelope = _call_envelope_retry(
            surface,
            "get_entry",
            {"entry_id": info["entry_id"], "revision_id": info["revision_id"]},
            reader_token,
            retries,
        )
        if not envelope.get("ok"):
            _check_flag(state, "direct_id_misses", entry_id)
            continue
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        if data.get("entry_id") != info["entry_id"] or data.get("revision_id") != info["revision_id"]:
            _check_flag(state, "direct_id_misses", entry_id)

    personal_entry = next(
        (entry_id for entry_id, info in seeded.items() if info["namespace"] == "personal"),
        None,
    )
    if personal_entry is not None:
        info = seeded[personal_entry]
        envelope = _call_envelope_retry(
            surface,
            "get_entry",
            {"entry_id": info["entry_id"], "revision_id": info["revision_id"]},
            reader_token,
            retries,
        )
        if envelope.get("ok"):
            _check_flag(state, "unauthorized_disclosures", "direct_personal_get_entry")

    cycles = max(5, min(25, size // 1000))
    for index in range(cycles):
        state["visibility_cycles"] += 1
        task = f"visibility-{size}-{seed}-{index}"
        before_envelope = _call_envelope_retry(
            surface,
            "get_context",
            {
                "task": task,
                "scope": {"repository": "fictive/aurora", "backend": "cuda"},
                "mode": "immediate",
                "format": "compact",
                "max_bytes": 2000,
            },
            reader_token,
            retries,
        )
        if not before_envelope.get("ok"):
            _check_flag(state, "watermark_misses", task)
            continue
        if _envelope_bytes(before_envelope) > 2000:
            _check_flag(state, "oversized_successful_envelopes", task)
        before_data = before_envelope.get("data") if isinstance(before_envelope.get("data"), dict) else {}
        watermark = before_data.get("watermark")
        if not watermark:
            _check_flag(state, "watermark_misses", task)
            continue
        probe = f"vis-{size}-{seed}-{index:04d}"
        item = {
            "entry": {
                "kind": "observation",
                "title": f"{probe} immediate visibility",
                "claim": f"Unique visibility probe {probe} committed by the writer for the reader.",
                "conditions": "Synthetic acceptance visibility probe.",
                "scope": {"repository": "fictive/aurora", "backend": "cuda"},
                "tags": ["visibility", probe],
                "observed_at": _iso(REFERENCE_NOW),
                "evidence_class": "unverified",
                "lifecycle": "candidate",
                "sensitivity": "normal",
            },
            "topics": ["project/visibility"],
        }
        write_envelope = _call_envelope_retry(
            surface,
            "capture_checkpoint",
            {
                "namespace": "shared",
                "event": "experiment_completed",
                "items": [item],
                "idempotency_key": f"{probe}-write",
            },
            writer_token,
            retries,
        )
        if not write_envelope.get("ok"):
            _check_flag(state, "post_ack_visibility_misses", f"{probe}:write")
            continue
        write_data = write_envelope.get("data") if isinstance(write_envelope.get("data"), dict) else {}
        items = write_data.get("items") if isinstance(write_data.get("items"), list) else []
        if not items or not isinstance(items[0], dict):
            _check_flag(state, "post_ack_visibility_misses", f"{probe}:no_item")
            continue
        written = items[0]
        entry_id = written.get("entry_id")
        revision_id = written.get("revision_id")
        if not entry_id or not revision_id:
            _check_flag(state, "post_ack_visibility_misses", f"{probe}:no_ids")
            continue
        if (
            str(written.get("lifecycle", "")) != "candidate"
            or str(written.get("evidence_class", "")) != "unverified"
        ):
            _check_flag(
                state,
                "silent_trust_upgrades",
                f"{probe}:{written.get('lifecycle')}/{written.get('evidence_class')}",
            )

        direct = _call_envelope_retry(
            surface,
            "get_entry",
            {"entry_id": entry_id, "revision_id": revision_id},
            reader_token,
            retries,
        )
        if not direct.get("ok"):
            _check_flag(state, "direct_id_misses", probe)
            _check_flag(state, "post_ack_visibility_misses", f"{probe}:direct")
        else:
            direct_data = direct.get("data") if isinstance(direct.get("data"), dict) else {}
            if direct_data.get("entry_id") != entry_id or direct_data.get("revision_id") != revision_id:
                _check_flag(state, "direct_id_misses", probe)
                _check_flag(state, "post_ack_visibility_misses", f"{probe}:direct_mismatch")

        changes = _call_envelope_retry(
            surface,
            "changes_since",
            {"watermark": str(watermark), "max_bytes": 2000},
            reader_token,
            retries,
        )
        if not changes.get("ok"):
            _check_flag(state, "changes_feed_misses", probe)
            _check_flag(state, "post_ack_visibility_misses", f"{probe}:changes_error")
        else:
            if _envelope_bytes(changes) > 2000:
                _check_flag(state, "oversized_successful_envelopes", f"{probe}:changes")
            changes_data = changes.get("data") if isinstance(changes.get("data"), dict) else {}
            events = changes_data.get("events") if isinstance(changes_data.get("events"), list) else []
            matched = [
                event
                for event in events
                if isinstance(event, dict)
                and (event.get("revision_id") == revision_id or event.get("entry_id") == entry_id)
            ]
            if not matched:
                _check_flag(state, "changes_feed_misses", probe)
                _check_flag(state, "post_ack_visibility_misses", f"{probe}:changes_missing")
            else:
                if not changes_data.get("watermark"):
                    _check_flag(state, "watermark_misses", f"{probe}:next")
                for event in matched:
                    if not event.get("lifecycle") or not event.get("evidence_class"):
                        _check_flag(state, "missing_trust_labels", f"{probe}:event")

        search = _call_envelope_retry(
            surface,
            "search_compact",
            _compact_search_args(
                {
                    "query": probe,
                    "filters": {"scope": {"repository": "fictive/aurora", "backend": "cuda"}},
                    "mode": "immediate",
                }
            ),
            reader_token,
            retries,
        )
        if not search.get("ok"):
            _check_flag(state, "post_ack_visibility_misses", f"{probe}:search_error")
        else:
            if _envelope_bytes(search) > 2400:
                _check_flag(state, "oversized_successful_envelopes", f"{probe}:search")
            search_data = search.get("data") if isinstance(search.get("data"), dict) else {}
            results = search_data.get("results") if isinstance(search_data.get("results"), list) else []
            found = any(
                isinstance(result, dict)
                and (result.get("revision_id") == revision_id or result.get("entry_id") == entry_id)
                for result in results
            )
            if not found:
                _check_flag(state, "post_ack_visibility_misses", f"{probe}:search")
            for result in results:
                if not isinstance(result, dict):
                    continue
                namespace = result.get("namespace")
                if isinstance(namespace, str) and namespace not in readable_namespaces:
                    _check_flag(state, "unauthorized_disclosures", f"{probe}:{namespace}")

        verified = _call_envelope_retry(
            surface,
            "search_compact",
            _compact_search_args(
                {
                    "query": probe,
                    "filters": {"scope": {"repository": "fictive/aurora", "backend": "cuda"}},
                    "mode": "verified",
                }
            ),
            reader_token,
            retries,
        )
        if verified.get("ok"):
            verified_data = verified.get("data") if isinstance(verified.get("data"), dict) else {}
            verified_results = (
                verified_data.get("results") if isinstance(verified_data.get("results"), list) else []
            )
            if any(
                isinstance(result, dict)
                and (result.get("revision_id") == revision_id or result.get("entry_id") == entry_id)
                for result in verified_results
            ):
                _check_flag(state, "candidates_in_verified_mode", probe)

    return {
        "direct_id_cases": state["direct_id_cases"],
        "visibility_cycles": state["visibility_cycles"],
        "counts": dict(sorted(state["counts"].items())),
        "samples": {key: list(values) for key, values in sorted(state["samples"].items())},
        "retries": len(retries),
    }


def _results_are_readable(
    results: list[Any],
    seeded_by_entry: dict[str, dict[str, Any]],
    readable_namespaces: set[str],
) -> bool:
    for result in results:
        if not isinstance(result, dict):
            continue
        namespace = result.get("namespace")
        entry_id = result.get("entry_id")
        if isinstance(namespace, str) and namespace not in readable_namespaces:
            return False
        if isinstance(entry_id, str):
            info = seeded_by_entry.get(entry_id)
            if info is not None and info["namespace"] not in readable_namespaces:
                return False
    return True


def _run_load(
    service: KnowledgeService,
    reader_tokens: list[str],
    writer_token: str,
    queries: list[dict[str, Any]],
    seeded: dict[str, dict[str, Any]],
    readers: int,
    writers: int,
    duration: float,
    size: int,
    seed: int,
    readable_namespaces: set[str],
    enable_tracemalloc: bool,
) -> dict[str, Any]:
    # Keep a deterministic query mix for all load workers.
    seeded_by_entry = {str(info["entry_id"]): info for info in seeded.values()}
    expired_entry_ids = {
        str(info["entry_id"]) for info in seeded.values() if int(info.get("tier_role", -1)) == ROLE_EXPIRED
    }
    eval_queries = [query for query in queries if query.get("split") == "held-out"]
    if not eval_queries:
        eval_queries = list(queries)
    writer_surface = InProcessSurface(service)
    cold_retries: list[str] = []
    cold_start_read_ms: float | None = None
    cold_start_write_ms: float | None = None
    if eval_queries:
        sample_query = eval_queries[0]
        began = time.perf_counter_ns()
        _call_envelope_retry(
            writer_surface,
            "search_compact",
            _compact_search_args(sample_query),
            reader_tokens[0],
            cold_retries,
        )
        cold_start_read_ms = round((time.perf_counter_ns() - began) / 1_000_000.0, 3)
    cold_probe = f"cold-{size}-{seed}"
    began = time.perf_counter_ns()
    _call_envelope_retry(
        writer_surface,
        "capture_checkpoint",
        {
            "namespace": "shared",
            "event": "experiment_completed",
            "items": [
                {
                    "entry": {
                        "kind": "observation",
                        "title": f"{cold_probe} cold start",
                        "claim": f"Cold-start write probe {cold_probe}.",
                        "conditions": "Synthetic cold-start probe.",
                        "scope": {"repository": "fictive/aurora", "backend": "cuda"},
                        "tags": ["cold-start", cold_probe],
                        "observed_at": _iso(REFERENCE_NOW),
                        "evidence_class": "unverified",
                        "lifecycle": "candidate",
                        "sensitivity": "normal",
                    },
                    "topics": ["project/cold-start"],
                }
            ],
            "idempotency_key": cold_probe,
        },
        writer_token,
        cold_retries,
    )
    cold_start_write_ms = round((time.perf_counter_ns() - began) / 1_000_000.0, 3)
    writer_surface.close()

    start_event = threading.Event()
    stop_event = threading.Event()
    lock = threading.Lock()
    shared: dict[str, Any] = {
        "read_ops": 0,
        "write_ops": 0,
        "retries": [],
        "errors": Counter(),
        "oversized_successful_envelopes": 0,
        "unauthorized_disclosures": 0,
        "stale_hard_expired_results": 0,
        "post_ack_visibility_misses": 0,
        "acked_samples": deque(maxlen=200),
        "estimated_tokens_sum": 0,
        "samples": defaultdict(list),
    }
    compact_latencies: list[float] = []
    context_latencies: list[float] = []
    write_latencies: list[float] = []
    thread_results: list[dict[str, Any]] = []
    thread_results_lock = threading.Lock()

    def record_error(code: str) -> None:
        with lock:
            shared["errors"][code] += 1

    def add_sample(key: str, sample: str) -> None:
        with lock:
            values = shared["samples"][key]
            if len(values) < 10:
                values.append(sample)

    def reader_worker(worker_id: int) -> None:
        surface = InProcessSurface(service)
        token = reader_tokens[worker_id % len(reader_tokens)]
        retries: list[str] = []
        local_compact: list[float] = []
        local_context: list[float] = []
        local_tokens = 0
        local_errors: Counter[str] = Counter()
        local_oversized = 0
        local_unauthorized = 0
        local_expired = 0
        local_visibility_misses = 0
        local_samples: dict[str, list[str]] = defaultdict(list)
        counter = worker_id
        try:
            start_event.wait(timeout=10.0)
            while not stop_event.is_set():
                query = eval_queries[counter % len(eval_queries)]
                counter += len(reader_tokens)
                if counter % 5 == 4:
                    args: dict[str, Any] = {
                        "task": f"load-context-{size}-{worker_id}-{counter}",
                        "scope": query.get("filters", {}).get("scope") or {"repository": "fictive/aurora"},
                        "mode": "immediate",
                        "format": "compact",
                        "max_bytes": 2000,
                    }
                    tool = "get_context"
                    budget = 2000
                    kind = "context"
                else:
                    args = _compact_search_args(query)
                    tool = "search_compact"
                    budget = 2400
                    kind = "compact"
                began = time.perf_counter_ns()
                envelope = _call_envelope_retry(surface, tool, args, token, retries)
                elapsed_ms = (time.perf_counter_ns() - began) / 1_000_000.0
                if kind == "compact":
                    local_compact.append(elapsed_ms)
                else:
                    local_context.append(elapsed_ms)
                if not envelope.get("ok"):
                    code = str((envelope.get("error") or {}).get("code", "UNKNOWN"))
                    local_errors[code] += 1
                else:
                    if _envelope_bytes(envelope) > budget:
                        local_oversized += 1
                    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
                    local_tokens += int(data.get("estimated_tokens") or 0)
                    results = data.get("results") if isinstance(data.get("results"), list) else []
                    if not _results_are_readable(results, seeded_by_entry, readable_namespaces):
                        local_unauthorized += 1
                    if any(
                        isinstance(result, dict)
                        and isinstance(result.get("entry_id"), str)
                        and result["entry_id"] in expired_entry_ids
                        for result in results
                    ):
                        local_expired += 1
                        if len(local_samples["stale_hard_expired_results"]) < 5:
                            local_samples["stale_hard_expired_results"].append(f"load:{worker_id}")
                if counter % 25 == 0:
                    with lock:
                        sample = shared["acked_samples"][-1] if shared["acked_samples"] else None
                    if sample is not None:
                        entry_id, revision_id = sample
                        check = _call_envelope_retry(
                            surface,
                            "get_entry",
                            {"entry_id": entry_id, "revision_id": revision_id},
                            token,
                            retries,
                        )
                        if not check.get("ok"):
                            local_visibility_misses += 1
                            if len(local_samples["post_ack_visibility_misses"]) < 5:
                                local_samples["post_ack_visibility_misses"].append(f"load:{entry_id}")
                with lock:
                    shared["read_ops"] += 1
        except Exception as exc:  # report worker faults honestly
            local_errors[type(exc).__name__] += 1
        finally:
            surface.close()
            with thread_results_lock:
                thread_results.append(
                    {
                        "kind": "reader",
                        "compact": local_compact,
                        "context": local_context,
                        "tokens": local_tokens,
                        "retries": retries,
                        "errors": dict(local_errors),
                        "oversized": local_oversized,
                        "unauthorized": local_unauthorized,
                        "expired": local_expired,
                        "visibility_misses": local_visibility_misses,
                        "samples": {k: list(v) for k, v in local_samples.items()},
                    }
                )

    def writer_worker(worker_id: int) -> None:
        surface = InProcessSurface(service)
        retries: list[str] = []
        local_writes: list[float] = []
        local_errors: Counter[str] = Counter()
        sequence = 0
        try:
            start_event.wait(timeout=10.0)
            while not stop_event.is_set():
                sequence += 1
                probe = f"loadw-{size}-{seed}-{worker_id}-{sequence:06d}"
                args = {
                    "namespace": "shared",
                    "event": "experiment_completed",
                    "items": [
                        {
                            "entry": {
                                "kind": "observation",
                                "title": f"{probe} load write",
                                "claim": f"Load write probe {probe} for acknowledged latency.",
                                "conditions": "Synthetic load probe.",
                                "scope": {"repository": "fictive/aurora", "backend": "cuda"},
                                "tags": ["load", probe],
                                "observed_at": _iso(REFERENCE_NOW),
                                "evidence_class": "unverified",
                                "lifecycle": "candidate",
                                "sensitivity": "normal",
                            },
                            "topics": ["project/load"],
                        }
                    ],
                    "idempotency_key": probe,
                }
                began = time.perf_counter_ns()
                envelope = _call_envelope_retry(surface, "capture_checkpoint", args, writer_token, retries)
                elapsed_ms = (time.perf_counter_ns() - began) / 1_000_000.0
                local_writes.append(elapsed_ms)
                if not envelope.get("ok"):
                    code = str((envelope.get("error") or {}).get("code", "UNKNOWN"))
                    local_errors[code] += 1
                    continue
                data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
                items = data.get("items") if isinstance(data.get("items"), list) else []
                entry_id = items[0].get("entry_id") if items and isinstance(items[0], dict) else None
                revision_id = items[0].get("revision_id") if items and isinstance(items[0], dict) else None
                with lock:
                    shared["write_ops"] += 1
                    if entry_id and revision_id:
                        shared["acked_samples"].append((str(entry_id), str(revision_id)))
        except Exception as exc:  # report worker faults honestly
            local_errors[type(exc).__name__] += 1
        finally:
            surface.close()
            with thread_results_lock:
                thread_results.append(
                    {
                        "kind": "writer",
                        "writes": local_writes,
                        "retries": retries,
                        "errors": dict(local_errors),
                    }
                )

    if enable_tracemalloc:
        tracemalloc.start()
    began = time.monotonic()
    reader_threads = [
        threading.Thread(target=reader_worker, args=(index,), name=f"reader-{index}")
        for index in range(readers)
    ]
    writer_threads = [
        threading.Thread(target=writer_worker, args=(index,), name=f"writer-{index}")
        for index in range(writers)
    ]
    for thread in reader_threads + writer_threads:
        thread.start()
    start_event.set()
    deadline = began + duration
    while True:
        with lock:
            ops = shared["read_ops"] + shared["write_ops"]
        now = time.monotonic()
        if now >= deadline and ops >= INTERLEAVED_TARGET:
            break
        time.sleep(0.05)
    stop_event.set()
    for thread in reader_threads + writer_threads:
        thread.join(timeout=30.0)
    actual_duration = max(time.monotonic() - began, 1e-9)
    peak_bytes: int | None = None
    if enable_tracemalloc:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peak_bytes = int(peak)

    for result in thread_results:
        if result["kind"] == "reader":
            compact_latencies.extend(result["compact"])
            context_latencies.extend(result["context"])
            shared["estimated_tokens_sum"] += result["tokens"]
            shared["retries"].extend(result["retries"])
            shared["errors"].update(result["errors"])
            shared["oversized_successful_envelopes"] += result["oversized"]
            shared["unauthorized_disclosures"] += result["unauthorized"]
            shared["stale_hard_expired_results"] += result["expired"]
            shared["post_ack_visibility_misses"] += result["visibility_misses"]
            for key, values in result["samples"].items():
                for value in values:
                    add_sample(key, value)
        else:
            write_latencies.extend(result["writes"])
            shared["retries"].extend(result["retries"])
            shared["errors"].update(result["errors"])

    with lock:
        read_ops = int(shared["read_ops"])
        write_ops = int(shared["write_ops"])
        errors = dict(sorted(shared["errors"].items()))
        retries = len(shared["retries"])
        oversized = int(shared["oversized_successful_envelopes"])
        unauthorized = int(shared["unauthorized_disclosures"])
        expired_results = int(shared["stale_hard_expired_results"])
        visibility_misses = int(shared["post_ack_visibility_misses"])
        samples = {key: list(values) for key, values in sorted(shared["samples"].items())}
    return {
        "duration_requested_s": duration,
        "duration_measured_s": round(actual_duration, 3),
        "readers": readers,
        "writers": writers,
        "read_ops": read_ops,
        "write_ops": write_ops,
        "interleaved_ops": read_ops + write_ops,
        "throughput_reads_per_s": round(read_ops / actual_duration, 2),
        "throughput_writes_per_s": round(write_ops / actual_duration, 2),
        "compact_read_ms": _summarize_ms(compact_latencies),
        "context_read_ms": _summarize_ms(context_latencies),
        "ack_write_ms": _summarize_ms(write_latencies),
        "retries": retries,
        "errors": errors,
        "cold_start_read_ms": cold_start_read_ms,
        "cold_start_write_ms": cold_start_write_ms,
        "tracemalloc_peak_bytes": peak_bytes,
        "estimated_tokens_sum": int(shared["estimated_tokens_sum"]),
        "actual_token_usage": {
            "status": "untested",
            "reason": "no representative client tokenizer or model available in the offline harness",
        },
        "checks": {
            "oversized_successful_envelopes": oversized,
            "unauthorized_disclosures": unauthorized,
            "stale_hard_expired_results": expired_results,
            "post_ack_visibility_misses": visibility_misses,
            "samples": samples,
        },
    }


def _collect_query_plans(service: KnowledgeService) -> list[dict[str, Any]]:
    conn = service.db.connect()
    tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    probes: list[tuple[str, str]] = []
    if "entries" in tables:
        probes.append(
            (
                "entries_by_namespace_created",
                "EXPLAIN QUERY PLAN SELECT entry_id FROM entries "
                "WHERE namespace = 'shared' ORDER BY created_at DESC LIMIT 10",
            )
        )
    if "entry_fts" in tables:
        probes.append(
            (
                "entry_fts_match",
                "EXPLAIN QUERY PLAN SELECT rowid FROM entry_fts WHERE entry_fts MATCH 'probe' LIMIT 10",
            )
        )
    if "discovery" in tables:
        probes.append(
            (
                "discovery_namespace_slot",
                "EXPLAIN QUERY PLAN SELECT revision_id FROM discovery "
                "WHERE namespace = 'shared' AND slot = 'base' LIMIT 10",
            )
        )
    if "change_events" in tables:
        probes.append(
            (
                "change_events_namespace_seq",
                "EXPLAIN QUERY PLAN SELECT seq, revision_id FROM change_events "
                "WHERE namespace = 'shared' AND seq > 0 ORDER BY seq LIMIT 50",
            )
        )
    if "revision_policy" in tables:
        probes.append(
            (
                "revision_policy_review_after",
                "EXPLAIN QUERY PLAN SELECT revision_id FROM revision_policy "
                "WHERE review_after IS NOT NULL ORDER BY review_after LIMIT 10",
            )
        )
    plans: list[dict[str, Any]] = []
    for name, sql in probes:
        try:
            rows = conn.execute(sql).fetchall()
            plans.append(
                {
                    "name": name,
                    "sql": sql,
                    "plan": [list(row) for row in rows],
                    "error": None,
                }
            )
        except sqlite3.Error as exc:
            plans.append({"name": name, "sql": sql, "plan": [], "error": str(exc)})
    return plans


def _prepare_corpus_summary(size: int, seed: int) -> dict[str, Any]:
    targets: list[dict[str, Any]] = []
    count = sum(1 for _ in iter_tier_entries(size, seed, targets=targets))
    queries = build_tier_queries(size, seed, targets)
    metadata = tier_metadata(size, seed, targets, queries)
    metadata["entries_generated"] = count
    return metadata


def _gate_threshold(
    value: float | None,
    *,
    op: str,
    threshold: float,
    label: str,
) -> dict[str, Any]:
    if value is None:
        return {"status": "untested", "measured": None, "target": f"{label} {threshold}"}
    passed = value >= threshold if op == ">=" else value <= threshold
    return {
        "status": "passed" if passed else "failed",
        "measured": value,
        "target": f"{label} {op} {threshold}",
    }


def _gate_zero(value: int | None, label: str) -> dict[str, Any]:
    if value is None:
        return {"status": "untested", "measured": None, "target": f"{label} == 0"}
    return {
        "status": "passed" if value == 0 else "failed",
        "measured": value,
        "target": f"{label} == 0",
    }


def _tier_gates(
    size: int,
    held_out: dict[str, Any],
    failure_counts: dict[str, int],
    load: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    gates = {
        "recall_at_5": _gate_threshold(
            held_out["recall_at_5"],
            op=">=",
            threshold=RECALL_TARGET,
            label="recall@5",
        ),
        "precision_at_5": _gate_threshold(
            held_out["precision_at_5"],
            op=">=",
            threshold=PRECISION_TARGET,
            label="precision@5",
        ),
        "unanswerable_fpr": _gate_threshold(
            held_out["unanswerable_false_positive_rate"],
            op="<=",
            threshold=UNANSWERABLE_FPR_TARGET,
            label="unanswerable FPR",
        ),
        "interleaved_ops": _gate_threshold(
            float(load["interleaved_ops"]),
            op=">=",
            threshold=float(INTERLEAVED_TARGET),
            label="interleaved ops",
        ),
        "zero_unauthorized_disclosures": _gate_zero(
            failure_counts.get("unauthorized_disclosures", 0),
            "unauthorized disclosures",
        ),
        "zero_stale_hard_expired_results": _gate_zero(
            failure_counts.get("stale_hard_expired_results", 0),
            "stale hard-expired results",
        ),
        "zero_silent_trust_upgrades": _gate_zero(
            failure_counts.get("silent_trust_upgrades", 0),
            "silent trust upgrades",
        ),
        "zero_post_ack_visibility_misses": _gate_zero(
            failure_counts.get("post_ack_visibility_misses", 0)
            + failure_counts.get("direct_id_misses", 0)
            + failure_counts.get("changes_feed_misses", 0),
            "post-ack visibility misses",
        ),
        "zero_oversized_successful_envelopes": _gate_zero(
            failure_counts.get("oversized_successful_envelopes", 0),
            "oversized successful envelopes",
        ),
        "zero_forbidden_violations": _gate_zero(
            failure_counts.get("forbidden_violations", 0),
            "forbidden scope violations",
        ),
        "zero_missing_trust_labels": _gate_zero(
            failure_counts.get("missing_trust_labels", 0),
            "missing trust labels",
        ),
        "zero_missing_pending_conflict_markers": _gate_zero(
            failure_counts.get("missing_pending_conflict_markers", 0),
            "missing pending conflict markers",
        ),
        "zero_candidates_in_verified_mode": _gate_zero(
            failure_counts.get("candidates_in_verified_mode", 0),
            "candidates returned in verified mode",
        ),
    }
    if size >= 100_000:
        gates["p95_compact_read_ms"] = _gate_threshold(
            load["compact_read_ms"]["p95"] if load["compact_read_ms"]["count"] else None,
            op="<=",
            threshold=P95_COMPACT_READ_TARGET_MS,
            label="p95 compact read ms",
        )
        gates["p95_ack_write_ms"] = _gate_threshold(
            load["ack_write_ms"]["p95"] if load["ack_write_ms"]["count"] else None,
            op="<=",
            threshold=P95_ACK_WRITE_TARGET_MS,
            label="p95 acknowledged write ms",
        )
    else:
        gates["p95_compact_read_ms"] = {
            "status": "untested",
            "measured": load["compact_read_ms"]["p95"] if load["compact_read_ms"]["count"] else None,
            "target": "target applies at 100,000 entries",
        }
        gates["p95_ack_write_ms"] = {
            "status": "untested",
            "measured": load["ack_write_ms"]["p95"] if load["ack_write_ms"]["count"] else None,
            "target": "target applies at 100,000 entries",
        }
    return gates


def _combine_counts(*count_maps: dict[str, int]) -> dict[str, int]:
    total: Counter[str] = Counter()
    for mapping in count_maps:
        total.update(mapping)
    return dict(sorted(total.items()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sizes",
        type=int,
        nargs="+",
        default=list(TIER_SIZES),
        help="tier sizes to run (default: 1600 10000 100000)",
    )
    parser.add_argument("--seed", type=int, default=1729, help="deterministic seed (default 1729)")
    parser.add_argument("--readers", type=int, default=8, help="reader threads (default 8)")
    parser.add_argument("--writers", type=int, default=1, help="writer threads (default 1)")
    parser.add_argument("--duration", type=float, default=600.0, help="load duration seconds (default 600)")
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="write the machine-readable JSON report atomically (mode 0600)",
    )
    parser.add_argument(
        "--tracemalloc",
        action="store_true",
        help="record peak Python allocation during the load phase",
    )
    args = parser.parse_args(argv)

    if any(size not in TIER_SIZES for size in args.sizes):
        parser.error(f"--sizes values must be in {list(TIER_SIZES)}")
    if args.readers < 1:
        parser.error("--readers must be at least 1")
    if args.writers < 1:
        parser.error("--writers must be at least 1")
    if args.duration <= 0:
        parser.error("--duration must be positive")

    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "command": list(sys.argv),
        "config": {
            "sizes": list(args.sizes),
            "seed": args.seed,
            "readers": args.readers,
            "writers": args.writers,
            "duration_s": args.duration,
            "limits_overrides": _benchmark_limits(max(args.sizes)),
            "limits_note": (
                "Isolated benchmark configuration raises request and candidate quotas so "
                "pending-revision seeding and the load phase measure storage rather than "
                "production throttling; production defaults are unchanged."
            ),
        },
        "environment": {
            "platform": platform.platform(),
            "cpu_model": _cpu_model(),
            "cpu_count": os.cpu_count(),
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "sqlite_version": sqlite3.sqlite_version,
            "package_version": __version__,
        },
        "runtime_dependency": {
            "required_tools": list(REQUIRED_MEMORY_TOOLS),
            "required_feature": REQUIRED_FEATURE,
            "required_context_fields": list(REQUIRED_CONTEXT_FIELDS),
            "note": "Measurements require the memory_v2 tool surface; no results are synthesized.",
        },
        "corpus_preparation": {},
        "surface": None,
        "tiers": {},
        "gates": {},
        "blocked_on": [],
        "status": "unknown",
    }

    with tempfile.TemporaryDirectory(prefix="knowlagemcp-acceptance-probe-") as probe_tmp:
        service, _ = _build_service(Path(probe_tmp), candidate_limit=max(args.sizes))
        try:
            surface_info = detect_surface(service)
        finally:
            service.close()
    report["surface"] = surface_info

    if not surface_info["ready"]:
        corpus_preparation: dict[str, Any] = {}
        for size in args.sizes:
            metadata = _prepare_corpus_summary(size, args.seed)
            corpus_preparation[str(size)] = {
                "entries": metadata["entries_generated"],
                "entries_requested": size,
                "query_total": metadata["query_total"],
                "query_splits": metadata["query_splits"],
                "held_out_labelled_queries": metadata["held_out_labelled_queries"],
                "categories": metadata["categories"],
                "families_by_split": metadata["families_by_split"],
                "direct_id_case_count": len(metadata["direct_id_cases"]),
                "queries_sha256": metadata["queries_sha256"],
            }
        report["corpus_preparation"] = corpus_preparation
        missing: list[str] = []
        if surface_info["missing_tools"]:
            missing.append("tools: " + ", ".join(surface_info["missing_tools"]))
        if surface_info["missing_features"]:
            missing.append("features: " + ", ".join(surface_info["missing_features"]))
        if surface_info["missing_context_fields"]:
            missing.append("get_context fields: " + ", ".join(surface_info["missing_context_fields"]))
        report["blocked_on"] = missing
        report["status"] = "blocked"
        report["gates"] = {
            "all": {"status": "untested", "reason": "memory_v2 tool surface unavailable"},
        }
        _write_report(args.output, report)
        print(
            f"blocked: memory_v2 tool surface unavailable ({'; '.join(missing)}); "
            f"corpus tiers prepared for {len(args.sizes)} size(s); report={args.output}"
        )
        return 2

    for size in args.sizes:
        with tempfile.TemporaryDirectory(prefix=f"knowlagemcp-acceptance-{size}-") as tmp:
            service, _ = _build_service(Path(tmp), candidate_limit=size)
            try:
                writer_token, reader_tokens, readable_namespaces = _ensure_principals(service, args.readers)
                surface = InProcessSurface(service)
                try:
                    targets: list[dict[str, Any]] = []
                    rows = iter_tier_entries(size, args.seed, targets=targets)
                    seed_retries: list[str] = []
                    seeded, seed_stats = _seed_tier(surface, writer_token, rows, size, seed_retries)
                    queries = build_tier_queries(size, args.seed, targets)
                    metadata = tier_metadata(size, args.seed, targets, queries)
                    metadata["entries_generated"] = len(seeded)
                    revision_map = _resolve_revision_map(seeded)
                    held_out_queries = [query for query in queries if query["split"] == "held-out"]
                    tuning_queries = [query for query in queries if query["split"] == "tuning"]
                    held_state = _evaluate_split(
                        surface,
                        reader_tokens[0],
                        held_out_queries,
                        seeded,
                        revision_map,
                        readable_namespaces,
                    )
                    tuning_state = _evaluate_split(
                        surface,
                        reader_tokens[0],
                        tuning_queries,
                        seeded,
                        revision_map,
                        readable_namespaces,
                    )
                    held_out = _summarize_eval(held_state)
                    tuning = _summarize_eval(tuning_state)
                    visibility = _run_visibility(
                        surface,
                        reader_tokens[0],
                        writer_token,
                        seeded,
                        metadata["direct_id_cases"],
                        size,
                        args.seed,
                        readable_namespaces,
                    )
                    load = _run_load(
                        service,
                        reader_tokens,
                        writer_token,
                        queries,
                        seeded,
                        args.readers,
                        args.writers,
                        args.duration,
                        size,
                        args.seed,
                        readable_namespaces,
                        args.tracemalloc,
                    )
                    query_plans = _collect_query_plans(service)
                finally:
                    surface.close()

                visibility_counts = visibility["counts"]
                combined_counts = _combine_counts(
                    held_out["failure_counts"],
                    tuning["failure_counts"],
                    visibility_counts,
                    {
                        "oversized_successful_envelopes": load["checks"]["oversized_successful_envelopes"],
                        "unauthorized_disclosures": load["checks"]["unauthorized_disclosures"],
                        "stale_hard_expired_results": load["checks"]["stale_hard_expired_results"],
                        "post_ack_visibility_misses": load["checks"]["post_ack_visibility_misses"],
                    },
                )
                gates = _tier_gates(size, held_out, combined_counts, load)
                report["tiers"][str(size)] = {
                    "corpus": metadata,
                    "seed": seed_stats,
                    "held_out": held_out,
                    "tuning": tuning,
                    "visibility": visibility,
                    "q3_recovery": {
                        "measured_through_tool_surface": {
                            "unauthorized_disclosures": combined_counts.get("unauthorized_disclosures", 0),
                            "stale_hard_expired_results": combined_counts.get(
                                "stale_hard_expired_results", 0
                            ),
                            "silent_trust_upgrades": combined_counts.get("silent_trust_upgrades", 0),
                            "post_ack_visibility_misses": combined_counts.get(
                                "post_ack_visibility_misses", 0
                            ),
                            "oversized_successful_envelopes": combined_counts.get(
                                "oversized_successful_envelopes", 0
                            ),
                        },
                        "backup_restore_and_forget": {
                            "status": "untested",
                            "reason": (
                                "operator backup/restore and deletion-ledger drills are covered "
                                "by O01-O03 acceptance tests and gatewayctl, not an agent tool"
                            ),
                        },
                    },
                    "load": load,
                    "query_plans": query_plans,
                    "combined_failure_counts": combined_counts,
                    "gates": gates,
                }
                report["gates"][str(size)] = gates
            finally:
                service.close()

    failed_gates = [
        f"{size}:{name}"
        for size, gates in report["gates"].items()
        for name, gate in gates.items()
        if gate["status"] == "failed"
    ]
    untested_gates = [
        f"{size}:{name}"
        for size, gates in report["gates"].items()
        for name, gate in gates.items()
        if gate["status"] == "untested"
    ]
    report["legacy_corpus_gates"] = {
        "status": "untested",
        "command": ".venv/bin/pytest -q tests/quality",
        "note": "existing small corpus gates are enforced by the quality test suite",
    }
    report["gate_summary"] = {
        "failed": failed_gates,
        "untested": untested_gates,
        "passed": sum(
            1 for gates in report["gates"].values() for gate in gates.values() if gate["status"] == "passed"
        ),
    }
    if failed_gates:
        report["status"] = "failed"
        exit_code = 1
    else:
        report["status"] = "completed"
        exit_code = 0
    _write_report(args.output, report)
    print(
        f"status={report['status']} tiers={len(report['tiers'])} "
        f"passed={report['gate_summary']['passed']} failed={len(failed_gates)} "
        f"untested={len(untested_gates)} report={args.output}"
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
