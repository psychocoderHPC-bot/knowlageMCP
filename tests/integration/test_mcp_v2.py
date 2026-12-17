# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase D MCP surface, capability negotiation, and transport parity tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import MethodType
from typing import Any

import httpx2
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from conftest import RunningGateway, free_port
from knowlage_mcp import (
    MENTOR_RESOURCE_URI,
    PROTOCOL_FEATURES,
    SKILL_RESOURCE_NAME,
    SKILL_RESOURCE_URI,
    TOOL_NAMES,
)
from knowlage_mcp.config import (
    Config,
    IdentityConfig,
    LimitsConfig,
    ServerConfig,
    StorageConfig,
    resolve_paths,
)
from knowlage_mcp.db import Database
from knowlage_mcp.evidence import EvidenceStore
from knowlage_mcp.gateway import create_app, http_status_for
from knowlage_mcp.mcp_server import ALL_TOOL_NAMES, TOOL_ARG_MODELS, call_tool
from knowlage_mcp.models import ErrorCode, ProtocolInfo
from knowlage_mcp.service import KnowledgeService

pytestmark = pytest.mark.integration


class ManualClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class LocalEnv:
    service: KnowledgeService
    db: Database
    evidence: EvidenceStore
    config: Config
    clock: ManualClock
    root: Path


@pytest.fixture
def local_env(tmp_path: Path) -> Iterator[LocalEnv]:
    data = tmp_path / "data"
    config = resolve_paths(
        Config(
            storage=StorageConfig(
                database=data / "knowledge.sqlite3",
                evidence_dir=data / "evidence",
                backup_dir=data / "backups",
                runtime_socket=tmp_path / "run" / "admin.sock",
            ),
            limits=LimitsConfig(
                registration_per_minute_per_source=1000,
                registration_per_minute_global=1000,
                requests_per_minute=60000,
                request_burst=100000,
                requests_per_minute_global=600000,
                request_burst_global=1000000,
            ),
        )
    )
    db = Database(config.storage.database)
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=8 * 1024 * 1024,
        max_object_bytes=config.limits.evidence_object_bytes,
    )
    clock = ManualClock()
    service = KnowledgeService(config, db, evidence, clock=clock)
    service.bootstrap()
    try:
        yield LocalEnv(service=service, db=db, evidence=evidence, config=config, clock=clock, root=tmp_path)
    finally:
        service.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _http_register(
    client: httpx2.Client, *, label: str = "http-agent", task: str | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "mode": "root",
        "label": label,
        "model": "pytest",
        "provider": "local",
    }
    if task is not None:
        body["task"] = task
    response = client.post("/v1/bridge/register", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _token(service: KnowledgeService, *, label: str = "agent", task: str | None = None) -> tuple[str, Any]:
    registration = service.register(label=label, task=task, source="test")
    session = service.authenticate(registration.session_token)
    return registration.session_token, session


def _payload(claim: str, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": "observation",
        "title": f"title {claim[:20]}",
        "claim": claim,
        "tags": ["v2", "test"],
        "scope": {"repository": "example/myers", "backend": "cuda"},
    }
    entry.update(extra)
    return entry


def _call(env: LocalEnv, token: str | None, tool: str, **arguments: Any) -> dict[str, Any]:
    return asyncio.run(call_tool(env.service, tool, arguments, token))


def _ok(env: LocalEnv, token: str | None, tool: str, **arguments: Any) -> Any:
    envelope = _call(env, token, tool, **arguments)
    assert envelope["ok"] is True, envelope
    return envelope["data"]


def _error(env: LocalEnv, token: str | None, tool: str, code: str, **arguments: Any) -> dict[str, Any]:
    envelope = _call(env, token, tool, **arguments)
    assert envelope["ok"] is False, envelope
    assert envelope["error"]["code"] == code, envelope
    assert envelope.get("data") is None
    return envelope["error"]


def test_tool_registry_and_protocol_capabilities(local_env: LocalEnv) -> None:
    env = local_env
    legacy = (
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
    )
    new = (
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
    )
    assert TOOL_NAMES[:15] == legacy
    assert TOOL_NAMES[15:] == new
    assert (*TOOL_NAMES, "upload_evidence") == ALL_TOOL_NAMES
    assert set(ALL_TOOL_NAMES) == set(TOOL_ARG_MODELS)
    assert "get_evidence_text" not in ALL_TOOL_NAMES

    protocol = _ok(env, None, "get_protocol_info")
    assert "memory_v2" in protocol["capabilities"]
    required_features = {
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
    assert required_features <= set(protocol["features"])
    assert set(PROTOCOL_FEATURES) <= set(protocol["features"])
    limits = protocol["limits"]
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
        assert key in limits
    assert {2000, 2400, 8000} <= set(limits.values())
    skill_path = (
        Path(__file__).resolve().parents[2] / "src" / "knowlage_mcp" / "resources" / SKILL_RESOURCE_NAME
    )
    skill_bytes = skill_path.read_bytes()
    assert protocol["skill_digest"] == hashlib.sha256(skill_bytes).hexdigest()
    assert protocol["mentor_uri"] == MENTOR_RESOURCE_URI
    assert protocol["mentor_digest"]
    assert set(new) <= set(protocol["tool_names"])

    skill = _ok(env, None, "get_usage_skill")
    assert skill["uri"] == SKILL_RESOURCE_URI
    assert skill["truncated"] is False
    assert skill["text"].encode("utf-8") == skill_bytes
    assert skill["digest"] == protocol["skill_digest"]

    info = env.service.get_protocol_info()
    assert isinstance(info, ProtocolInfo)
    assert info.resource_uri == SKILL_RESOURCE_URI
    assert info.capabilities == ("memory_v2",)
    assert info.limits["max_bytes"] == 8000


def test_protocol_route_health_compatibility_and_http_unauth_tools(
    gateway_server: RunningGateway,
) -> None:
    with httpx2.Client(base_url=gateway_server.base_url) as client:
        health = client.get("/v1/health")
        assert health.status_code == 200
        assert set(health.json()) == {
            "status",
            "version",
            "protocol_version",
            "schema_version",
            "uptime_s",
        }
        protocol = client.get("/v1/protocol")
        assert protocol.status_code == 200
        data = protocol.json()
        assert "memory_v2" in data["capabilities"]
        assert data["tool_names"]
        assert data["skill_digest"]
        assert data["mentor_uri"] == MENTOR_RESOURCE_URI

        unauth = client.post("/v1/tools/get_protocol_info", json={})
        assert unauth.status_code == 200
        assert unauth.json()["data"]["capabilities"] == data["capabilities"]

        usage = client.post("/v1/tools/get_usage_skill", json={})
        assert usage.status_code == 200
        assert usage.json()["data"]["text"]

        denied = client.post("/v1/tools/search", json={"query": "x"})
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == "AUTH_REQUIRED"

        unknown = client.post("/v1/tools/not_a_tool", json={})
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "INVALID_ARGUMENT"

        bridge_only = client.post("/v1/tools/get_evidence_text", json={"evidence_id": "ev_x"})
        assert bridge_only.status_code == 404


def test_get_context_mode_validation_and_retrieval_delegation(
    local_env: LocalEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = local_env
    token, _session = _token(env.service, task="context-task")

    legacy = _ok(env, token, "get_context", task="legacy task", scope={"project": "legacy"})
    assert "results" in legacy and "namespaces" in legacy

    error = _error(
        env,
        token,
        "get_context",
        "INVALID_ARGUMENT",
        task="legacy",
        format="compact",
    )
    assert "mode" in error["message"]

    def legacy_only_get_context(self: Any, sess: Any, task: str, scope: Any) -> Any:
        raise AssertionError("legacy-only retrieval must not receive the v2 mode arguments")

    monkeypatch.setattr(
        env.service.retrieval,
        "get_context",
        MethodType(legacy_only_get_context, env.service.retrieval),
    )
    _error(
        env,
        token,
        "get_context",
        "BACKEND_UNAVAILABLE",
        task="modern",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )

    captured: dict[str, Any] = {}

    def fake_get_context(
        self: Any,
        sess: Any,
        task: str,
        scope: Any,
        *,
        mode: Any = None,
        format: str = "compact",
        max_bytes: int | None = None,
        topic_ids: tuple[str, ...] = (),
    ) -> Any:
        captured.update(
            {
                "mode": mode,
                "format": format,
                "max_bytes": max_bytes,
                "topic_ids": topic_ids,
                "task": task,
                "scope": scope,
            }
        )

        class Result:
            def model_dump(self, mode: str = "json") -> dict[str, Any]:
                return {
                    "results": [{"revision_id": "rev_1", "lifecycle": "candidate"}],
                    "namespaces": ["shared"],
                    "watermark": "wm_result",
                    "truncation": False,
                    "warnings": [],
                }

        return Result()

    monkeypatch.setattr(
        env.service.retrieval, "get_context", MethodType(fake_get_context, env.service.retrieval)
    )
    data = _ok(
        env,
        token,
        "get_context",
        task="modern task",
        scope={"project": "modern"},
        mode="immediate",
        format="compact",
        max_bytes=2000,
        topic_ids=["project/demo"],
    )
    assert data["watermark"] == "wm_result"
    assert data["results"][0]["revision_id"] == "rev_1"
    assert captured["mode"] == "immediate"
    assert captured["format"] == "compact"
    assert captured["max_bytes"] == 2000
    assert captured["topic_ids"] == ("project/demo",)
    assert captured["task"] == "modern task"


def test_capture_checkpoint_changes_since_and_cursor_restart(local_env: LocalEnv) -> None:
    env = local_env
    writer_token, writer_session = _token(env.service, label="writer")
    start = env.service.knowledge.issue_watermark(writer_session, namespaces=["shared"])

    item = {"entry": _payload("checkpoint claim alpha", conditions="nvcc 13.3", limitations="one host")}
    first = _ok(
        env,
        writer_token,
        "capture_checkpoint",
        namespace="shared",
        event="experiment_completed",
        items=[item],
        idempotency_key="ckpt-alpha-1",
    )
    result = first["items"][0]
    assert result["action"] == "created"
    assert result["lifecycle"] == "candidate"
    assert result["evidence_class"] == "unverified"
    assert result["entry_id"].startswith("ent_")
    assert result["revision_id"].startswith("rev_")
    assert first["idempotent"] is False

    replay = _ok(
        env,
        writer_token,
        "capture_checkpoint",
        namespace="shared",
        event="experiment_completed",
        items=[item],
        idempotency_key="ckpt-alpha-1",
    )
    assert replay["idempotent"] is True
    assert replay["items"][0]["revision_id"] == result["revision_id"]

    changed = {"entry": _payload("checkpoint claim changed")}
    _error(
        env,
        writer_token,
        "capture_checkpoint",
        "CONFLICT",
        namespace="shared",
        event="experiment_completed",
        items=[changed],
        idempotency_key="ckpt-alpha-1",
    )

    feed = _ok(env, writer_token, "changes_since", watermark=start, max_bytes=4000)
    event = next(
        (entry for entry in feed["events"] if entry.get("revision_id") == result["revision_id"]), None
    )
    assert event is not None, feed
    assert event["action"] in {"created", "updated"}
    assert event["lifecycle"] == "candidate"
    assert event["evidence_class"] == "unverified"
    assert "checkpoint claim alpha" in event["claim"]
    assert event["scope"]["repository"] == "example/myers"
    assert event["conditions"] == "nvcc 13.3"
    assert event["warnings"]
    assert feed["more"] is False
    assert feed["watermark"].startswith("wm_")
    assert feed["approx_bytes"] > 0
    assert feed["estimated_tokens"] == (feed["approx_bytes"] + 3) // 4
    assert feed["token_estimate_method"]

    restart = _error(env, writer_token, "changes_since", "CURSOR_RESTART", watermark="garbage")
    assert restart["code"] == "CURSOR_RESTART"

    before_entries = _count(env, "entries")
    four_items = [{"entry": _payload(f"four batch item {index}")} for index in range(4)]
    _error(
        env,
        writer_token,
        "capture_checkpoint",
        "INVALID_ARGUMENT",
        namespace="shared",
        event="checkpoint",
        items=four_items,
        idempotency_key="four-items",
    )
    assert _count(env, "entries") == before_entries

    auto = _ok(
        env,
        writer_token,
        "capture_checkpoint",
        namespace="shared",
        event="checkpoint",
        items=[{"entry": _payload("auto idempotency claim")}],
    )
    assert auto["items"][0]["action"] == "created"


def _count(env: LocalEnv, table: str) -> int:
    row = env.db.connect().execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0]) if row is not None else 0


def test_task_notes_and_foreign_identity_rejected(local_env: LocalEnv) -> None:
    env = local_env
    owner_token, owner_session = _token(env.service, label="owner", task="task-alpha")
    sibling_token, _ = _token(env.service, label="sibling", task="task-beta")
    ticket = env.service.delegate_child(owner_session, ttl_s=600).ticket
    child_registration = env.service.register(
        mode="child", ticket=ticket, label="child", task="task-alpha", source="test"
    )
    child_token = child_registration.session_token

    saved = _ok(
        env,
        owner_token,
        "save_task_note",
        namespace="shared",
        text="private handoff note",
    )
    assert saved["namespace"] == "shared"
    assert saved["text"] == "private handoff note"
    created = _parse_iso(saved["created_at"])
    expires = _parse_iso(saved["expires_at"])
    assert (expires - created).total_seconds() == 14 * 86400

    short = _ok(
        env,
        owner_token,
        "save_task_note",
        namespace="shared",
        text="short lived note",
        ttl_s=60,
    )
    assert (_parse_iso(short["expires_at"]) - _parse_iso(short["created_at"])).total_seconds() == 60

    _error(
        env,
        owner_token,
        "save_task_note",
        "INVALID_ARGUMENT",
        namespace="shared",
        text="too long ttl",
        ttl_s=14 * 86400 + 1,
    )
    _error(
        env,
        owner_token,
        "save_task_note",
        "INVALID_ARGUMENT",
        namespace="shared",
        text="foreign task identity",
        task="foreign-task",
    )
    _error(
        env,
        owner_token,
        "save_task_note",
        "BUDGET_EXCEEDED",
        namespace="shared",
        text="x" * 1001,
    )

    owner_notes = _ok(env, owner_token, "get_task_notes", namespace="shared")
    assert {note["note_id"] for note in owner_notes["notes"]} >= {saved["note_id"], short["note_id"]}
    child_notes = _ok(env, child_token, "get_task_notes", namespace="shared")
    assert saved["note_id"] in {note["note_id"] for note in child_notes["notes"]}
    sibling_notes = _ok(env, sibling_token, "get_task_notes", namespace="shared")
    assert sibling_notes["notes"] == []
    _error(
        env,
        owner_token,
        "get_task_notes",
        "INVALID_ARGUMENT",
        namespace="shared",
        task="foreign-task",
    )

    env.clock.advance(60)
    after_expiry = _ok(env, owner_token, "get_task_notes", namespace="shared")
    ids = {note["note_id"] for note in after_expiry["notes"]}
    assert short["note_id"] not in ids
    assert saved["note_id"] in ids


def _parse_iso(value: str) -> Any:
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_record_feedback_effective_votes_and_task_requirement(local_env: LocalEnv) -> None:
    env = local_env
    writer_token, _ = _token(env.service, label="writer", task="write-task")
    voter_token, _ = _token(env.service, label="voter", task="vote-task")
    created = _ok(
        env,
        writer_token,
        "capture_checkpoint",
        namespace="shared",
        event="checkpoint",
        items=[{"entry": _payload("feedback target claim")}],
        idempotency_key="feedback-target",
    )["items"][0]
    revision_id = created["revision_id"]

    first = _ok(
        env,
        voter_token,
        "record_feedback",
        revision_id=revision_id,
        feedback="helpful",
        reason="avoided_reinvestigation",
        estimated_time_saved_minutes=5,
        idempotency_key="vote-1",
    )
    assert first["effective"] is True
    assert first["idempotent"] is False
    assert first["category"] == "helpful"
    assert first["feedback"] == "helpful"
    feedback_id = first["feedback_id"]

    replay = _ok(
        env,
        voter_token,
        "record_feedback",
        revision_id=revision_id,
        feedback="helpful",
        reason="avoided_reinvestigation",
        estimated_time_saved_minutes=5,
        idempotency_key="vote-1",
    )
    assert replay["feedback_id"] == feedback_id
    assert replay["idempotent"] is True
    assert replay["effective"] is False

    second = _ok(
        env,
        voter_token,
        "record_feedback",
        revision_id=revision_id,
        feedback="helpful",
        reason="avoided_reinvestigation",
        idempotency_key="vote-2",
    )
    assert second["feedback_id"] == feedback_id
    assert second["effective"] is False
    assert _count(env, "feedback") == 1

    no_task_token, _ = _token(env.service, label="no-task")
    _error(
        env,
        no_task_token,
        "record_feedback",
        "INVALID_ARGUMENT",
        revision_id=revision_id,
        feedback="helpful",
    )
    _error(
        env,
        voter_token,
        "record_feedback",
        "INVALID_ARGUMENT",
        revision_id=revision_id,
        feedback="not-a-category",
    )


def test_backend_unavailable_and_delegation_for_phase_c_components(
    local_env: LocalEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = local_env
    token, _session = _token(env.service, label="reader", task="delegation-task")
    operator_token, operator_session = _token(env.service, label="operator", task="operator-task")

    # Simulate a build where the optional Phase C/E/F backends are absent so
    # the lazy-wiring fallbacks are exercised even after the branches merge.
    import knowlage_mcp.stats as stats_module

    monkeypatch.setattr(env.service.retrieval, "search_compact", None, raising=False)
    monkeypatch.setattr(env.service.retrieval, "find_related", None, raising=False)
    monkeypatch.setattr(env.service, "topics", None)
    monkeypatch.setattr(env.service, "stats", None)
    monkeypatch.setattr(stats_module, "compute_memory_stats", None)

    for tool, arguments in (
        ("search_compact", {"query": "probe"}),
        ("find_related", {"namespace": "shared", "claim": "probe"}),
        ("get_topic", {"namespace": "shared", "slug": "demo"}),
        (
            "review_consolidate",
            {
                "operation": "summarize",
                "namespace": "shared",
                "source_revision_ids": ["rev_x"],
                "rationale": "test",
            },
        ),
    ):
        envelope = _call(env, token, tool, **arguments)
        assert envelope["ok"] is False, envelope
        assert envelope["error"]["code"] == "BACKEND_UNAVAILABLE", (tool, envelope)

    _error(env, token, "get_memory_stats", "FORBIDDEN", days=30, namespaces=["shared"])
    approval = env.service.request_mentor(operator_session, "shared", ["operator"])
    env.service.approve(approval.request_id, role="operator", namespace="shared")
    envelope = _call(env, operator_token, "get_memory_stats", days=30, namespaces=["shared"])
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "BACKEND_UNAVAILABLE"

    compact_calls: list[dict[str, Any]] = []

    def fake_search_compact(self: Any, sess: Any, request: Any) -> Any:
        compact_calls.append(
            {
                "query": request.query,
                "mode": request.mode,
                "max_results": request.max_results,
                "max_bytes": request.max_bytes,
                "cursor": request.cursor,
                "filters": request.filters,
            }
        )

        class Result:
            def model_dump(self, mode: str = "json") -> dict[str, Any]:
                return {
                    "results": [
                        {
                            "entry_id": "ent_1",
                            "revision_id": "rev_1",
                            "claim": "compact probe",
                            "lifecycle": "candidate",
                            "evidence_class": "unverified",
                        }
                    ],
                    "next_cursor": None,
                    "incomplete": False,
                }

        return Result()

    monkeypatch.setattr(
        env.service.retrieval,
        "search_compact",
        MethodType(fake_search_compact, env.service.retrieval),
        raising=False,
    )
    found = _ok(
        env,
        token,
        "search_compact",
        query="compact probe",
        filters={"scope": {"project": "demo"}},
        mode="exploratory",
        max_results=5,
        max_bytes=2400,
    )
    assert found["results"][0]["revision_id"] == "rev_1"
    assert compact_calls[-1]["mode"] == "exploratory"
    assert compact_calls[-1]["max_results"] == 5
    assert compact_calls[-1]["max_bytes"] == 2400
    assert compact_calls[-1]["filters"].scope.project == "demo"
    _error(env, token, "search_compact", "INVALID_ARGUMENT", query="x", mode="bogus")

    related_calls: list[dict[str, Any]] = []

    def fake_find_related(self: Any, sess: Any, request: Any) -> dict[str, Any]:
        related_calls.append(
            {
                "namespace": request.namespace,
                "claim": request.claim,
                "topics": list(request.topics),
                "max_results": request.max_results,
            }
        )
        return {"hints": [{"kind": "duplicate", "entry_id": "ent_1", "revision_id": "rev_1"}]}

    monkeypatch.setattr(
        env.service.retrieval,
        "find_related",
        MethodType(fake_find_related, env.service.retrieval),
        raising=False,
    )
    hints = _ok(
        env,
        token,
        "find_related",
        namespace="shared",
        claim="probe",
        topics=["project/demo"],
    )
    assert hints["hints"][0]["kind"] == "duplicate"
    assert related_calls[-1]["max_results"] == 5
    assert related_calls[-1]["topics"] == ["project/demo"]
    _error(
        env,
        token,
        "find_related",
        "INVALID_ARGUMENT",
        namespace="shared",
        claim="probe",
        max_results=6,
    )

    class FakeTopics:
        def __init__(self) -> None:
            self.rebuild_args: tuple[Any, ...] | None = None
            self.consolidate: dict[str, Any] | None = None

        def get_topic(self, sess: Any, request: Any) -> dict[str, Any]:
            return {
                "topic_id": "top_1",
                "namespace": request.namespace,
                "slug": request.slug,
                "display_name": "Demo",
                "statements": [
                    {
                        "line_id": "line_1",
                        "statement": "authorized statement",
                        "revision_ids": ["rev_1"],
                        "last_verified_at": "2026-01-01T00:00:00Z",
                        "evidence_class": "source_checked",
                    }
                ],
                "generation": 1,
                "truncated": False,
            }

        def review_consolidate(self, sess: Any, request: Any) -> dict[str, Any]:
            self.consolidate = {
                "operation": request.operation,
                "namespace": request.namespace,
                "source_revision_ids": list(request.source_revision_ids),
                "proposed_claim": request.proposed_claim,
                "rationale": request.rationale,
            }
            return {
                "proposal_id": "prp_1",
                "entry_id": "ent_new",
                "revision_id": "rev_new",
                "job_id": "job_1",
                "state": "candidate",
            }

        def rebuild_topic(self, topic_id: str, namespace: str, *, worker_owner: str) -> dict[str, Any]:
            self.rebuild_args = (topic_id, namespace, worker_owner)
            return {"topic_id": topic_id, "generation": 2}

    topics = FakeTopics()
    monkeypatch.setattr(env.service, "topics", topics)
    topic = _ok(
        env,
        token,
        "get_topic",
        namespace="shared",
        slug="demo",
        scope={"project": "demo"},
        max_bytes=2400,
    )
    assert topic["statements"][0]["statement"] == "authorized statement"
    proposal = _ok(
        env,
        token,
        "review_consolidate",
        operation="correction",
        namespace="shared",
        source_revision_ids=["rev_1"],
        scope={"repository": "alpaka"},
        proposed_claim="corrected claim",
        rationale="independent review requested",
        idempotency_key="consolidate-1",
    )
    assert proposal["proposal_id"] == "prp_1"
    assert proposal["state"] == "candidate"
    assert topics.consolidate is not None
    assert topics.consolidate["operation"] == "correction"
    rebuilt = env.service.admin_dispatch(
        "topic.rebuild", {"topic_id": "top_1", "namespace": "shared", "worker_owner": "op"}
    )
    assert rebuilt["generation"] == 2
    assert topics.rebuild_args == ("top_1", "shared", "op")

    class FakeStats:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def compute_memory_stats(
            self,
            db: Database,
            *,
            days: int,
            namespaces: Any,
            now: Any,
            min_group: int,
        ) -> dict[str, Any]:
            self.calls.append(
                {
                    "days": days,
                    "namespaces": list(namespaces or []),
                    "min_group": min_group,
                }
            )
            return {
                "window_days": days,
                "generated_at": "2026-01-01T00:00:00Z",
                "namespaces": list(namespaces or []),
                "metrics": {
                    "capture_coverage": {"completed": 2},
                    "write_distribution": {},
                    "review_health": {},
                    "retrieval_funnel": {},
                    "cost": {},
                    "repeated_investigation": {"status": "unknown"},
                    "capture_recall": {"status": "unknown"},
                },
                "suppressed_groups": 0,
                "warnings": [],
            }

    stats = FakeStats()
    monkeypatch.setattr(env.service, "stats", stats)
    result = _ok(
        env,
        operator_token,
        "get_memory_stats",
        days=30,
        namespaces=["shared"],
    )
    assert result["window_days"] == 30
    assert "shared" in result["namespaces"]
    assert stats.calls[-1]["days"] == 30
    assert "capture_coverage" in result["metrics"]

    admin_result = env.service.admin_dispatch("knowledge.stats", {"days": 7, "namespaces": ["shared"]})
    assert admin_result["window_days"] == 7

    # Operator requesting an unauthorized namespace is forbidden.
    env.service.namespace_create("other", kind="shared")
    _error(env, operator_token, "get_memory_stats", "FORBIDDEN", days=30, namespaces=["other"])

    requeue_calls: list[tuple[str, str]] = []

    def fake_requeue(self: Any, job_id: str, reason: str) -> dict[str, Any]:
        requeue_calls.append((job_id, reason))
        return {"job_id": job_id, "state": "queued"}

    monkeypatch.setattr(
        env.service.review,
        "requeue_job",
        MethodType(fake_requeue, env.service.review),
        raising=False,
    )
    requeued = env.service.admin_dispatch("review.requeue", {"job_id": "job_1", "reason": "new evidence"})
    assert requeued["state"] == "queued"
    assert requeue_calls == [("job_1", "new evidence")]

    restore_calls: list[dict[str, Any]] = []

    def fake_restore(path: Any, destination: Any, *, extra_ledger: Any = None) -> dict[str, Any]:
        restore_calls.append(
            {"path": str(path), "destination": str(destination), "extra_ledger": extra_ledger}
        )
        return {"restored": True}

    monkeypatch.setattr(env.service.backup, "restore", fake_restore)
    restored = env.service.admin_dispatch(
        "backup.restore",
        {"path": "/tmp/snap", "destination": "/tmp/dest", "ledger": "/tmp/ledger.jsonl"},
    )
    assert restored["restored"] is True
    assert restore_calls[-1]["extra_ledger"] == "/tmp/ledger.jsonl"


def test_http_mcp_stdio_parity_and_revocation_no_cached_payload(
    gateway_server: RunningGateway,
) -> None:
    base_url = gateway_server.base_url
    with httpx2.Client(base_url=base_url) as client:
        registration = _http_register(client, label="http-writer", task="http-task")
        token = registration["session_token"]
        headers = _auth(token)

        captured = client.post(
            "/v1/tools/capture_checkpoint",
            headers=headers,
            json={
                "namespace": "shared",
                "event": "checkpoint",
                "items": [{"entry": _payload("http parity claim")}],
                "idempotency_key": "http-parity-1",
            },
        )
        assert captured.status_code == 200, captured.text
        captured_data = captured.json()["data"]
        revision_id = captured_data["items"][0]["revision_id"]

        note = client.post(
            "/v1/tools/save_task_note",
            headers=headers,
            json={"namespace": "shared", "text": "http parity note"},
        )
        assert note.status_code == 200, note.text
        listed = client.post("/v1/tools/get_task_notes", headers=headers, json={"namespace": "shared"})
        assert listed.status_code == 200
        assert any(item["text"] == "http parity note" for item in listed.json()["data"]["notes"])

        bad_cursor = client.post(
            "/v1/tools/changes_since", headers=headers, json={"watermark": "not-a-watermark"}
        )
        assert bad_cursor.status_code == 409
        assert bad_cursor.json()["error"]["code"] == "CURSOR_RESTART"

    # Direct MCP /mcp sees the same new tools and dispatches identically.
    async def _mcp_calls() -> None:
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http_client,
            streamable_http_client(f"{base_url}/mcp", http_client=http_client) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            assert set(TOOL_NAMES).issubset(names)
            assert "get_evidence_text" not in names
            protocol = json.loads((await session.call_tool("get_protocol_info", {})).content[0].text)
            assert "memory_v2" in protocol["data"]["capabilities"]
            feedback = json.loads(
                (
                    await session.call_tool(
                        "record_feedback",
                        {
                            "revision_id": revision_id,
                            "feedback": "helpful",
                            "reason": "easy_use",
                            "idempotency_key": "mcp-feedback-1",
                        },
                    )
                )
                .content[0]
                .text
            )
            assert feedback["ok"] is True, feedback
            assert feedback["data"]["effective"] is True
            notes = json.loads(
                (
                    await session.call_tool(
                        "get_task_notes",
                        {"namespace": "shared", "actor_handle": registration["actor_handle"]},
                    )
                )
                .content[0]
                .text
            )
            assert notes["ok"] is True
            assert any(item["text"] == "http parity note" for item in notes["data"]["notes"])

    asyncio.run(_mcp_calls())

    # stdio bridge forwards new tools and serves negotiated discovery.
    repo_root = Path(__file__).resolve().parents[2]
    skill_bytes = (repo_root / "src" / "knowlage_mcp" / "resources" / SKILL_RESOURCE_NAME).read_bytes()
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "knowlage_mcp.bridge", "--url", base_url],
        env={**os.environ, "PYTHONPATH": str(repo_root / "src")},
        cwd=str(repo_root),
    )

    async def _bridge_calls() -> None:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            protocol = json.loads((await session.call_tool("get_protocol_info", {})).content[0].text)
            assert "memory_v2" in protocol["data"]["capabilities"]
            assert protocol["data"]["skill_digest"] == hashlib.sha256(skill_bytes).hexdigest()
            assert protocol["data"]["mentor_uri"] == MENTOR_RESOURCE_URI
            skill = json.loads((await session.call_tool("get_usage_skill", {})).content[0].text)
            assert skill["data"]["text"].encode("utf-8") == skill_bytes
            bridge_registration = json.loads(
                (
                    await session.call_tool(
                        "register_agent",
                        {"label": "bridge-parity", "task": "bridge-task"},
                    )
                )
                .content[0]
                .text
            )
            assert bridge_registration["ok"] is True, bridge_registration
            bridge_handle = bridge_registration["data"]["actor_handle"]
            saved = json.loads(
                (
                    await session.call_tool(
                        "save_task_note",
                        {
                            "namespace": "shared",
                            "text": "bridge parity note",
                            "actor_handle": bridge_handle,
                        },
                    )
                )
                .content[0]
                .text
            )
            assert saved["ok"] is True, saved
            notes = json.loads(
                (
                    await session.call_tool(
                        "get_task_notes",
                        {
                            "namespace": "shared",
                            "actor_handle": bridge_handle,
                        },
                    )
                )
                .content[0]
                .text
            )
            assert notes["ok"] is True
            assert any(item["text"] == "bridge parity note" for item in notes["data"]["notes"])

    asyncio.run(_bridge_calls())

    # Revocation invalidates cached responses and cursors without payload leaks.
    gateway_server.service.revoke(registration["agent_id"])
    with httpx2.Client(base_url=base_url) as client:
        replay = client.post(
            "/v1/tools/capture_checkpoint",
            headers=headers,
            json={
                "namespace": "shared",
                "event": "checkpoint",
                "items": [{"entry": _payload("http parity claim")}],
                "idempotency_key": "http-parity-1",
            },
        )
        assert replay.status_code == 401
        body = replay.json()
        assert body["ok"] is False
        assert body["error"]["code"] in {"SESSION_EXPIRED", "AUTH_REQUIRED"}
        serialized = replay.text
        assert "http parity claim" not in serialized
        assert revision_id not in serialized


def test_http_rate_limit_retry_after_and_error_status_mapping(
    gateway_factory: Any, tmp_path: Path, short_runtime_dir: Path
) -> None:
    data = tmp_path / "rate-data"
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
                runtime_socket=short_runtime_dir / "admin.sock",
            ),
            limits=LimitsConfig(
                registration_per_minute_per_source=100,
                registration_per_minute_global=100,
                requests_per_minute=1,
                request_burst=1,
                requests_per_minute_global=100,
                request_burst_global=100,
            ),
        )
    )
    running = gateway_factory(config)
    with httpx2.Client(base_url=running.base_url) as client:
        registration = _http_register(client, label="limited", task="limited-task")
        headers = _auth(registration["session_token"])
        first = client.post(
            "/v1/tools/save_task_note",
            headers=headers,
            json={"namespace": "shared", "text": "rate limited note"},
        )
        assert first.status_code == 200, first.text
        second = client.post("/v1/tools/get_task_notes", headers=headers, json={"namespace": "shared"})
        assert second.status_code == 429, second.text
        body = second.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "RATE_LIMITED"
        assert int(body["error"]["retry_after_s"]) >= 1
        assert int(second.headers["Retry-After"]) >= 1
        assert "rate limited note" not in second.text

    assert http_status_for(ErrorCode.CURSOR_RESTART.value) == 409
    assert http_status_for(ErrorCode.STALE_SNAPSHOT.value) == 409
    assert http_status_for(ErrorCode.REVIEW_INELIGIBLE.value) == 403
    assert http_status_for(ErrorCode.RATE_LIMITED.value) == 429


def test_admin_socket_knowledge_stats_operator_bypass(
    gateway_server: RunningGateway, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stats:
        def compute_memory_stats(
            self, db: Database, *, days: int, namespaces: Any, now: Any, min_group: int
        ) -> dict[str, Any]:
            return {
                "window_days": days,
                "generated_at": "2026-01-01T00:00:00Z",
                "namespaces": list(namespaces or []),
                "metrics": {},
                "suppressed_groups": 0,
            }

    monkeypatch.setattr(gateway_server.service, "stats", Stats())
    result = admin.call("knowledge.stats", {"days": 30, "namespaces": ["shared"]})
    assert result["window_days"] == 30
    assert result["namespaces"] == ["shared"]


def test_render_gateway_app_keeps_mcp_mount(tmp_path: Path) -> None:
    data = tmp_path / "app-data"
    config = resolve_paths(
        Config(
            storage=StorageConfig(
                database=data / "knowledge.sqlite3",
                evidence_dir=data / "evidence",
                backup_dir=data / "backups",
                runtime_socket=tmp_path / "run" / "admin.sock",
            ),
            identity=IdentityConfig(initial_namespace="shared"),
        )
    )
    db = Database(config.storage.database)
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=config.storage.evidence_quota_bytes,
        max_object_bytes=config.limits.evidence_object_bytes,
    )
    service = KnowledgeService(config, db, evidence)
    service.bootstrap()
    try:
        app = create_app(config, service)
        assert app.state.mcp is not None
        # Touch time so imports remain deterministic in plain runs.
        assert time.monotonic() > 0
    finally:
        service.close()
