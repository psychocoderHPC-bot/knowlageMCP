# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Shared fixtures and helpers for the spec-v2 acceptance suite.

The suite drives the public wire contract (``mcp_server.call_tool``), the
documented service facade, and canonical SQLite state. Nothing here skips a
test: before the implementation merges, individual tests fail loudly while
remaining collectable.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2

from knowlage_mcp.config import (
    Config,
    EmbeddingIntegrationConfig,
    IdentityConfig,
    IntegrationsConfig,
    LimitsConfig,
    RerankerIntegrationConfig,
    RetrievalConfig,
    ReviewConfig,
    ServerConfig,
    StorageConfig,
    VectorIntegrationConfig,
    resolve_paths,
)
from knowlage_mcp.db import Database, iso
from knowlage_mcp.evidence import EvidenceStore
from knowlage_mcp.integrations.registry import IntegrationRegistry
from knowlage_mcp.mcp_server import call_tool, encode_envelope
from knowlage_mcp.service import KnowledgeService

DIMENSIONS = 16
DEFAULT_TASK = "myers-fixture-1729"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def iso_at(epoch_seconds: float) -> str:
    return iso(datetime.fromtimestamp(epoch_seconds, UTC))


def token_for(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))[:12]


class ManualClock:
    """Deterministic wall clock and monotonic clock."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def advance_days(self, days: float) -> None:
        self.advance(days * 86400.0)


class FakeQdrant:
    """In-process fake Qdrant transport.

    Normal points honour the adapter's filters. Injected ``stale`` points are
    deliberately returned first regardless of filter, simulating a stale or
    hostile derived index; the service must still filter them canonically.
    """

    def __init__(self, *, fail_all: bool = False) -> None:
        self.collections: dict[str, dict[str, Any]] = {}
        self.stale: list[dict[str, Any]] = []
        self.fail_all = fail_all
        self.requests = 0

    def add_stale(
        self,
        entry_id: str,
        revision_id: str,
        *,
        namespace: str = "shared",
        vector: Sequence[float] | None = None,
        claim: str = "stale vector claim",
        lifecycle: str = "published",
    ) -> None:
        self.stale.append(
            {
                "id": f"stale-{revision_id}",
                "score": 1.0,
                "vector": list(vector or [1.0] * DIMENSIONS),
                "payload": {
                    "entry_id": entry_id,
                    "revision_id": revision_id,
                    "namespace": namespace,
                    "lifecycle": lifecycle,
                    "evidence_class": "operator_confirmed",
                    "claim": claim,
                    "scope": {},
                },
            }
        )

    def _json(self, request: httpx2.Request) -> Any:
        return json.loads(request.content) if request.content else {}

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests += 1
        if self.fail_all:
            return httpx2.Response(503, json={"status": {"error": "unavailable"}})
        parts = [part for part in request.url.path.split("/") if part]
        body = self._json(request)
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
                                "vectors": {
                                    "size": collection["size"],
                                    "distance": collection["distance"],
                                }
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
            allowed: set[str] | None = None
            for condition in (body.get("filter", {}) if isinstance(body, dict) else {}).get("must", []):
                if condition.get("key") == "namespace":
                    raw = (condition.get("match") or {}).get("any") or []
                    allowed = {str(value) for value in raw}
            scored: list[dict[str, Any]] = []
            for point in list(points.values()):
                payload = dict(point["payload"])
                if allowed is not None and str(payload.get("namespace")) not in allowed:
                    continue
                scored.append(
                    {
                        "id": str(payload.get("revision_id")),
                        "score": 0.9,
                        "payload": payload,
                    }
                )
            # Stale/hostile hits ignore the adapter filter and outrank real ones.
            scored = [*self.stale, *scored]
            limit = int(body.get("limit", 10)) if isinstance(body, dict) else 10
            return httpx2.Response(200, json={"result": scored[:limit]})
        if len(parts) == 4 and parts[3] == "delete":
            wanted_entry: set[str] = set()
            wanted_revision: set[str] = set()
            for condition in (body.get("filter", {}) if isinstance(body, dict) else {}).get("must", []):
                values = {str(value) for value in (condition.get("match") or {}).get("any", [])}
                if condition.get("key") == "entry_id":
                    wanted_entry |= values
                elif condition.get("key") == "revision_id":
                    wanted_revision |= values
            for point_id, point in list(points.items()):
                payload = point["payload"]
                if (
                    str(payload.get("entry_id")) in wanted_entry
                    or str(payload.get("revision_id")) in wanted_revision
                ):
                    del points[point_id]
            return httpx2.Response(200, json={"result": {"status": "completed"}})
        if len(parts) == 4 and parts[3] == "payload":
            update = body.get("payload") if isinstance(body, dict) else {}
            for point in points.values():
                point["payload"].update(update or {})
            return httpx2.Response(200, json={"result": {"status": "completed"}})
        return httpx2.Response(404, json={"status": {"error": "unknown"}})

    def all_points(self) -> list[dict[str, Any]]:
        return [point for collection in self.collections.values() for point in collection["points"].values()]

    def entry_ids(self) -> set[str]:
        return {str(point["payload"].get("entry_id")) for point in self.all_points()}


@dataclass
class Client:
    label: str
    task: str | None
    registration: Any
    token: str = field(init=False)
    actor_handle: str = field(init=False)
    agent_id: str = field(init=False)
    root_agent_id: str = field(init=False)
    session_id: str = field(init=False)

    def __post_init__(self) -> None:
        self.token = str(self.registration.session_token)
        self.actor_handle = str(self.registration.actor_handle)
        self.agent_id = str(self.registration.agent_id)
        self.root_agent_id = str(self.registration.root_agent_id)
        self.session_id = str(self.registration.session_id)


@dataclass
class AcceptanceEnv:
    service: KnowledgeService
    db: Database
    evidence: EvidenceStore
    config: Config
    clock: ManualClock
    monotonic: ManualClock
    root: Path
    lane: str
    fake: FakeQdrant | None = None
    registry: IntegrationRegistry | None = None
    clients: list[Client] = field(default_factory=list)
    _operators: dict[str, Client] = field(default_factory=dict)

    # -- identity --------------------------------------------------------
    def client(
        self,
        label: str = "agent",
        *,
        task: str | None = None,
        mode: str = "root",
        ticket: str | None = None,
        model: str = "acceptance-model",
        provider: str = "acceptance",
        source: str = "acceptance",
    ) -> Client:
        registration = self.service.register(
            mode=mode,
            ticket=ticket,
            label=label,
            model=model,
            provider=provider,
            task=task,
            source=source,
        )
        client = Client(label=label, task=task, registration=registration)
        self.clients.append(client)
        return client

    def child(self, parent: Client, *, label: str = "child", task: str | None = None) -> Client:
        delegation = self.service.delegate_child(self.session(parent), ttl_s=3600)
        return self.client(label=label, task=task, mode="child", ticket=delegation.ticket)

    def session(self, client: Client) -> Any:
        return self.service.authenticate(client.token)

    def make_mentor(
        self,
        label: str = "mentor",
        namespace: str = "shared",
        *,
        ttl: int | None = None,
        task: str | None = None,
    ) -> Client:
        client = self.client(label=label, task=task)
        request = self.service.request_mentor(self.session(client), namespace, ["review", "publish"])
        self.service.approve(request.request_id, role="mentor", ttl=ttl, namespace=namespace)
        return client

    def make_operator(self, namespace: str = "shared", label: str = "operator") -> Client:
        cached = self._operators.get(namespace)
        if cached is not None:
            return cached
        client = self.client(label=label)
        request = self.service.request_mentor(self.session(client), namespace, ["operator"])
        self.service.approve(request.request_id, role="operator", namespace=namespace)
        self._operators[namespace] = client
        return client

    def grant(
        self,
        agent_id: str,
        namespace: str,
        role: str = "reader",
        *,
        expires_at: datetime | None = None,
    ) -> str:
        grant_id = "grt_" + token_for(f"{agent_id}:{namespace}:{role}:{time.monotonic_ns()}")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO grants (grant_id, agent_id, namespace, role, created_at, "
                "expires_at, revoked_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (
                    grant_id,
                    agent_id,
                    namespace,
                    role,
                    iso_at(self.clock.now),
                    iso(expires_at) if expires_at is not None else None,
                ),
            )
        return grant_id

    # -- tool calls ------------------------------------------------------
    def call(self, client: Client | str | None, tool: str, **arguments: Any) -> dict[str, Any]:
        token = client.token if isinstance(client, Client) else client
        return asyncio.run(call_tool(self.service, tool, arguments, token))

    async def acall(self, client: Client | str | None, tool: str, **arguments: Any) -> dict[str, Any]:
        token = client.token if isinstance(client, Client) else client
        return await call_tool(self.service, tool, arguments, token)

    def ok(self, client: Client | str | None, tool: str, **arguments: Any) -> Any:
        envelope = self.call(client, tool, **arguments)
        return unwrap(envelope)

    def error(
        self,
        client: Client | str | None,
        tool: str,
        *expected_codes: str,
        **arguments: Any,
    ) -> dict[str, Any]:
        envelope = self.call(client, tool, **arguments)
        return assert_error(envelope, *expected_codes)

    # -- canonical state -------------------------------------------------
    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return list(self.db.connect().execute(sql, tuple(params)).fetchall())

    def scalar(self, sql: str, params: Sequence[Any] = ()) -> Any:
        row = self.db.connect().execute(sql, tuple(params)).fetchone()
        return row[0] if row is not None else None

    def count(self, table: str, where: str = "", params: Sequence[Any] = ()) -> int:
        suffix = f" WHERE {where}" if where else ""
        return int(self.scalar(f"SELECT COUNT(*) FROM {table}{suffix}", params) or 0)

    def table_names(self) -> set[str]:
        rows = self.db.connect().execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {str(row[0]) for row in rows}

    def all_db_text(self) -> str:
        """Serialize every table row so tests can assert a token is absent."""
        connection = self.db.connect()
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'entry_fts%'"
            ).fetchall()
        ]
        chunks: list[str] = []
        for table in tables:
            try:
                rows = connection.execute(f'SELECT * FROM "{table}"').fetchall()
            except sqlite3.DatabaseError:
                continue
            for row in rows:
                chunks.append(" ".join(str(value) for value in tuple(row)))
            chunks.append(repr(rows))
        # Also include FTS content so a lost index row cannot hide text.
        with contextlib.suppress(sqlite3.DatabaseError):
            for row in connection.execute("SELECT * FROM entry_fts").fetchall():
                chunks.append(" ".join(str(value) for value in tuple(row)))
        return "\n".join(chunks)

    def evidence_text(self) -> str:
        chunks: list[str] = []
        root = Path(self.evidence.root)
        if root.exists():
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    with contextlib.suppress(OSError):
                        chunks.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(chunks)

    # -- writes ----------------------------------------------------------
    def published_entry(
        self,
        claim: str,
        *,
        title: str | None = None,
        namespace: str = "shared",
        conditions: str | None = None,
        expected_result: str | None = None,
        limitations: str | None = None,
        tags: Sequence[str] = (),
        scope: dict[str, Any] | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        source_role: str = "operator",
    ) -> dict[str, Any]:
        operator = self.make_operator(namespace)
        entry: dict[str, Any] = {
            "kind": "observation",
            "title": title or f"published {token_for(claim)}",
            "claim": claim,
            "source_role": source_role,
            "tags": list(tags),
            "scope": dict(scope or {}),
        }
        if conditions is not None:
            entry["conditions"] = conditions
        if expected_result is not None:
            entry["expected_result"] = expected_result
        if limitations is not None:
            entry["limitations"] = limitations
        if valid_from is not None:
            entry["valid_from"] = valid_from
        if valid_until is not None:
            entry["valid_until"] = valid_until
        data = self.ok(operator, "record", namespace=namespace, entry=entry)
        return data["entry"]

    def capture(
        self,
        client: Client,
        *,
        namespace: str = "shared",
        event: str = "checkpoint",
        items: Sequence[dict[str, Any]],
        idempotency_key: str | None = None,
        expect_ok: bool = True,
    ) -> Any:
        arguments: dict[str, Any] = {
            "namespace": namespace,
            "event": event,
            "items": list(items),
        }
        if idempotency_key is not None:
            arguments["idempotency_key"] = idempotency_key
        envelope = self.call(client, "capture_checkpoint", **arguments)
        if expect_ok:
            return unwrap(envelope)
        return assert_error(envelope)

    def publish(
        self,
        entry_id: str,
        revision_id: str,
        *,
        mentor: Client | None = None,
        result: str = "supports",
        method: str = "independent source inspection",
        evidence: str = "verified against the authoritative source",
        conditions: str | None = None,
        limitations: str | None = None,
        evidence_class: str | None = None,
        tags: Sequence[str] = (),
    ) -> dict[str, Any]:
        reviewer = mentor if mentor is not None else self.make_mentor()
        filters: dict[str, Any] = {}
        if tags:
            filters["tags"] = list(tags)
        leased = unwrap(self.call(reviewer, "review_next", filters=filters or None))
        assert leased.get("available") is True, leased
        job = leased["job"]
        assert job["entry_id"] == entry_id, (job, entry_id)
        assert job["revision_id"] == revision_id, (job, revision_id)
        arguments: dict[str, Any] = {
            "entry_id": entry_id,
            "revision_id": revision_id,
            "result": result,
            "method": method,
            "job_id": job["job_id"],
            "lease_id": job["lease_id"],
            "evidence": evidence,
        }
        if conditions is not None:
            arguments["conditions"] = conditions
        if limitations is not None:
            arguments["limitations"] = limitations
        if evidence_class is not None:
            arguments["evidence_class"] = evidence_class
        return unwrap(self.call(reviewer, "submit_review", **arguments))

    # -- lifecycle -------------------------------------------------------
    def restart(self) -> AcceptanceEnv:
        """Open a fresh service on the same configuration and database."""
        self.service.close()
        database = Database(
            self.config.storage.database,
            busy_timeout_ms=int(getattr(self.db, "busy_timeout_ms", 5000)),
        )
        evidence = EvidenceStore(
            self.config.storage.evidence_dir,
            quota_bytes=self.config.storage.evidence_quota_bytes,
            max_object_bytes=self.config.limits.evidence_object_bytes,
        )
        registry: IntegrationRegistry | None = None
        if self.lane in {"hybrid_fake", "hybrid_unavailable"}:
            fake = self.fake or FakeQdrant(fail_all=self.lane == "hybrid_unavailable")
            transport = httpx2.MockTransport(fake.handler)
            registry = IntegrationRegistry(self.config, http_transport=transport)
        service = KnowledgeService(
            self.config,
            database,
            evidence,
            clock=self.clock,
            monotonic=self.monotonic,
            integrations=registry,
        )
        service.bootstrap()
        return AcceptanceEnv(
            service=service,
            db=database,
            evidence=evidence,
            config=self.config,
            clock=self.clock,
            monotonic=self.monotonic,
            root=self.root,
            lane=self.lane,
            fake=self.fake,
            registry=service.integrations if self.lane != "lexical" else None,
        )

    def close(self) -> None:
        self.service.close()


# -- envelope helpers -----------------------------------------------------
def unwrap(envelope: dict[str, Any]) -> Any:
    assert envelope.get("ok") is True, envelope
    return envelope["data"]


def assert_error(envelope: dict[str, Any], *expected_codes: str) -> dict[str, Any]:
    assert envelope.get("ok") is False, envelope
    error = envelope.get("error")
    assert isinstance(error, dict), envelope
    if expected_codes:
        assert error.get("code") in set(expected_codes), (expected_codes, envelope)
    assert "message" in error
    return error


def envelope_bytes(envelope: dict[str, Any]) -> int:
    return len(encode_envelope(envelope).encode("utf-8"))


def data_json_bytes(data: Any) -> int:
    return len(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def expected_token_estimate(data: Any, envelope: dict[str, Any]) -> int:
    """Accept either the serialized data payload or the final MCP envelope base."""
    data_based = math.ceil(data_json_bytes(data) / 4)
    envelope_based = math.ceil(envelope_bytes(envelope) / 4)
    return min(data_based, envelope_based)


def assert_token_estimate(data: Any, envelope: dict[str, Any]) -> None:
    method = str(data.get("token_estimate_method", ""))
    assert method, data
    assert ("utf8" in method.lower() and "4" in method) or "estimate" in method.lower(), method
    estimated = int(data.get("estimated_tokens", 0))
    assert estimated > 0, data
    valid = {
        math.ceil(data_json_bytes(data) / 4),
        math.ceil(envelope_bytes(envelope) / 4),
        math.ceil((data_json_bytes(data) - 2) / 4),
    }
    assert any(abs(estimated - value) <= 2 for value in valid), (estimated, valid, method)


def assert_no_tokens(serialized: str, *tokens: str) -> None:
    for token in tokens:
        assert token and token not in serialized, f"leaked token {token!r}"


# -- payload builders -----------------------------------------------------
def entry_payload(
    claim: str,
    *,
    title: str,
    kind: str = "observation",
    conditions: str | None = None,
    expected_result: str | None = None,
    limitations: str | None = None,
    tags: Sequence[str] = (),
    scope: dict[str, Any] | None = None,
    valid_from: str | None = None,
    valid_until: str | None = None,
    source_role: str | None = None,
    provenance: Sequence[dict[str, str]] = (),
    sources: Sequence[dict[str, Any]] = (),
    evidence: Sequence[dict[str, Any]] = (),
    contributors: Sequence[str] = (),
    lifecycle: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": kind,
        "title": title,
        "claim": claim,
        "tags": list(tags),
        "scope": dict(scope or {}),
    }
    if conditions is not None:
        payload["conditions"] = conditions
    if expected_result is not None:
        payload["expected_result"] = expected_result
    if limitations is not None:
        payload["limitations"] = limitations
    if valid_from is not None:
        payload["valid_from"] = valid_from
    if valid_until is not None:
        payload["valid_until"] = valid_until
    if source_role is not None:
        payload["source_role"] = source_role
    if provenance:
        payload["provenance"] = [dict(item) for item in provenance]
    if sources:
        payload["sources"] = [dict(item) for item in sources]
    if evidence:
        payload["evidence"] = [dict(item) for item in evidence]
    if contributors:
        payload["contributors"] = list(contributors)
    if lifecycle is not None:
        payload["lifecycle"] = lifecycle
    return payload


def checkpoint_item(
    entry: dict[str, Any],
    *,
    importance: int | None = None,
    applies_all: Sequence[str] = (),
    scope_mode: str | None = None,
    review_after: str | None = None,
    topics: Sequence[str] = (),
    entry_id: str | None = None,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"entry": entry}
    if importance is not None:
        item["importance"] = importance
    if applies_all:
        item["applies_all"] = list(applies_all)
    if scope_mode is not None:
        item["scope_mode"] = scope_mode
    if review_after is not None:
        item["review_after"] = review_after
    if topics:
        item["topics"] = list(topics)
    if entry_id is not None:
        item["entry_id"] = entry_id
    if expected_revision is not None:
        item["expected_revision"] = expected_revision
    return item


def upload_evidence(env: AcceptanceEnv, client: Client, text: str, **extra: Any) -> dict[str, Any]:
    return env.ok(client, "upload_evidence", text=text, **extra)


# -- environment builder --------------------------------------------------
_BASE_LIMITS: dict[str, Any] = {
    "registration_per_minute_per_source": 1000,
    "registration_per_minute_global": 1000,
    "requests_per_minute": 60000,
    "request_burst": 100000,
    "requests_per_minute_global": 600000,
    "request_burst_global": 1000000,
}


def build_acceptance_env(
    tmp_path: Path,
    *,
    lane: str = "lexical",
    identity: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    review: dict[str, Any] | None = None,
    retrieval: dict[str, Any] | None = None,
    storage: dict[str, Any] | None = None,
    busy_timeout_ms: int = 5000,
    clock: ManualClock | None = None,
    monotonic: ManualClock | None = None,
) -> AcceptanceEnv:
    if lane not in {"lexical", "hybrid_fake", "hybrid_unavailable"}:
        raise ValueError(f"unknown acceptance lane: {lane}")
    data = tmp_path / "data"
    merged_limits = {**_BASE_LIMITS, **(limits or {})}
    storage_kwargs: dict[str, Any] = {
        "database": data / "knowledge.sqlite3",
        "evidence_dir": data / "evidence",
        "backup_dir": data / "backups",
        "runtime_socket": tmp_path / "run" / "admin.sock",
        **(storage or {}),
    }
    if lane == "lexical":
        integrations = IntegrationsConfig(enabled=False)
    elif lane == "hybrid_fake":
        integrations = IntegrationsConfig(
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
        )
    else:
        integrations = IntegrationsConfig(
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
        )
    config = Config(
        server=ServerConfig(allowed_hosts=["127.0.0.1", "localhost"]),
        storage=StorageConfig(**storage_kwargs),
        identity=IdentityConfig(**(identity or {})),
        limits=LimitsConfig(**merged_limits),
        review=ReviewConfig(**(review or {})),
        retrieval=RetrievalConfig(**(retrieval or {})),
        integrations=integrations,
    )
    config = resolve_paths(config)
    database = Database(config.storage.database, busy_timeout_ms=busy_timeout_ms)
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=8 * 1024 * 1024,
        max_object_bytes=config.limits.evidence_object_bytes,
    )
    clock = clock or ManualClock()
    monotonic = monotonic or ManualClock(start=1000.0)
    fake: FakeQdrant | None = None
    registry: IntegrationRegistry | None = None
    if lane in {"hybrid_fake", "hybrid_unavailable"}:
        fake = FakeQdrant(fail_all=lane == "hybrid_unavailable")
        registry = IntegrationRegistry(config, http_transport=httpx2.MockTransport(fake.handler))
    service = KnowledgeService(
        config,
        database,
        evidence,
        clock=clock,
        monotonic=monotonic,
        integrations=registry,
    )
    service.bootstrap()
    return AcceptanceEnv(
        service=service,
        db=database,
        evidence=evidence,
        config=config,
        clock=clock,
        monotonic=monotonic,
        root=tmp_path,
        lane=lane,
        fake=fake,
        registry=service.integrations if lane != "lexical" else None,
    )


# -- gateway/stdio helpers (O04/O06) --------------------------------------
def free_port() -> int:
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
    finally:
        probe.close()


@contextlib.contextmanager
def live_gateway(config: Config) -> Iterator[str]:
    """Run the real ASGI gateway in a background thread and yield its base URL."""
    import uvicorn

    from knowlage_mcp.gateway import create_app

    database = Database(config.storage.database)
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=config.storage.evidence_quota_bytes,
        max_object_bytes=config.limits.evidence_object_bytes,
    )
    service = KnowledgeService(config, database, evidence)
    app = create_app(config, service)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.server.host,
            port=config.server.port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
    )
    errors: list[BaseException] = []

    async def run() -> None:
        try:
            await server.serve()
        except BaseException as exc:  # pragma: no cover - defensive
            errors.append(exc)

    thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if server.started or errors or not thread.is_alive():
            break
        time.sleep(0.02)
    if errors:
        raise errors[0]
    assert server.started, "gateway did not start"
    try:
        yield f"http://{config.server.host}:{config.server.port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        with contextlib.suppress(Exception):
            service.close()


# -- historical fixture (O01/O02) ----------------------------------------
def create_legacy_v3_database(path: Path, evidence_dir: Path) -> dict[str, Any]:
    """Create a schema-v3 SQLite fixture with identity, evidence, and pending history."""
    from knowlage_mcp import migrations

    path.parent.mkdir(parents=True, exist_ok=True)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        for version, _description, script in migrations.MIGRATIONS:
            if version > 3:
                continue
            connection.executescript(script)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, iso_at(1_700_000_000.0)),
            )

        now = iso_at(1_700_000_000.0)
        connection.execute(
            "INSERT INTO namespaces (name, kind, description, created_at) VALUES (?, ?, ?, ?)",
            ("shared", "shared", "Legacy shared", now),
        )
        connection.execute(
            "INSERT INTO namespaces (name, kind, description, created_at) VALUES (?, ?, ?, ?)",
            ("personal", "personal", "Legacy personal", now),
        )
        connection.execute(
            "INSERT INTO agents (agent_id, root_agent_id, parent_agent_id, label, model, provider, "
            "task, enrollment_mode, created_at, revoked_at) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, NULL)",
            (
                "agt_legacy_author",
                "agt_legacy_author",
                "legacy",
                "legacy-model",
                "legacy",
                "task",
                "self",
                now,
            ),
        )
        for index, role in enumerate(("reader", "contributor", "reviewer")):
            connection.execute(
                "INSERT INTO grants (grant_id, agent_id, namespace, role, created_at, "
                "expires_at, revoked_at) VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                (f"grt_legacy_{index}", "agt_legacy_author", "shared", role, now),
            )
        connection.execute(
            "INSERT INTO grants (grant_id, agent_id, namespace, role, created_at, expires_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (
                "grt_legacy_expired",
                "agt_legacy_author",
                "shared",
                "mentor",
                now,
                iso_at(1_700_000_001.0),
            ),
        )

        evidence_body = b"legacy compiler output: SY-42 once\n"
        evidence_sha = sha256_bytes(evidence_body)
        evidence_id = f"ev_{evidence_sha}"
        storage_rel = f"{evidence_sha[:2]}/{evidence_sha[2:4]}/{evidence_sha}"
        evidence_path = evidence_dir / storage_rel
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        evidence_path.write_bytes(evidence_body)

        def revision(
            revision_id: str,
            entry_id: str,
            *,
            prev: str | None,
            title: str,
            claim: str,
            lifecycle: str,
            evidence_class: str,
            content_hash: str,
        ) -> None:
            connection.execute(
                "INSERT INTO entry_revisions (revision_id, entry_id, prev_revision_id, kind, title, claim, "
                "conditions, expected_result, limitations, tags, scope, observed_at, valid_from, "
                "valid_until, last_verified_at, author_agent_id, author_root_id, contributors, source_role, "
                "evidence_class, sensitivity, lifecycle, content_hash, created_at) "
                "VALUES (?, ?, ?, 'observation', ?, ?, NULL, NULL, NULL, '[]', '{}', ?, NULL, NULL, ?, ?, ?, "
                "'[]', 'agent_interpretation', ?, 'normal', ?, ?, ?)",
                (
                    revision_id,
                    entry_id,
                    prev,
                    title,
                    claim,
                    now,
                    now if lifecycle == "published" else None,
                    "agt_legacy_author",
                    "agt_legacy_author",
                    evidence_class,
                    lifecycle,
                    content_hash,
                    now,
                ),
            )

        # Entry 1: superseded R0 then published R1 with bound evidence.
        connection.execute(
            "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, current_revision_id) "
            "VALUES (?, 'shared', ?, 'agt_legacy_author', NULL)",
            ("ent_legacy_0001", now),
        )
        revision(
            "rev_legacy_0000",
            "ent_legacy_0001",
            prev=None,
            title="legacy orbit warning",
            claim="LEGACY0000 older warning text",
            lifecycle="superseded",
            evidence_class="source_checked",
            content_hash="a" * 64,
        )
        revision(
            "rev_legacy_0001",
            "ent_legacy_0001",
            prev="rev_legacy_0000",
            title="legacy orbit warning",
            claim="LEGACY0001 current published warning SY-42",
            lifecycle="published",
            evidence_class="source_checked",
            content_hash="b" * 64,
        )
        connection.execute(
            "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
            ("rev_legacy_0001", "ent_legacy_0001"),
        )
        connection.execute(
            "INSERT INTO provenance_edges (edge_id, from_revision_id, to_revision_id, relation, created_at) "
            "VALUES (?, ?, ?, 'supersedes', ?)",
            ("prv_legacy_0001", "rev_legacy_0001", "rev_legacy_0000", now),
        )
        connection.execute(
            "INSERT INTO sources (source_id, revision_id, kind, role, identity, uri, snapshot_hash, trust, "
            "detail, created_at) VALUES (?, ?, 'repository', 'supporting', ?, ?, ?, 'verified', ?, ?)",
            (
                "src_legacy_0001",
                "rev_legacy_0001",
                "https://example.invalid/legacy",
                "https://example.invalid/legacy/commit/abc",
                "sha256:" + "c" * 64,
                "Legacy source reference",
                now,
            ),
        )
        connection.execute(
            "INSERT INTO evidence_objects (evidence_id, sha256, size_bytes, media_type, storage_path, "
            "redacted, created_at, revision_id, name) VALUES (?, ?, ?, 'text/plain', ?, 0, ?, ?, ?)",
            (
                evidence_id,
                evidence_sha,
                len(evidence_body),
                storage_rel,
                now,
                "rev_legacy_0001",
                "legacy-output.txt",
            ),
        )
        connection.execute(
            "INSERT INTO reviews (review_id, entry_id, revision_id, reviewer_agent_id, reviewer_root_id, "
            "result, method, evidence, conditions, limitations, lease_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'supports', 'source inspection', 'legacy review', NULL, NULL, ?, ?)",
            (
                "rvw_legacy_0001",
                "ent_legacy_0001",
                "rev_legacy_0001",
                "agt_legacy_reviewer",
                "agt_legacy_reviewer",
                "lse_legacy_0001",
                now,
            ),
        )
        connection.execute(
            "INSERT INTO entry_fts (entry_id, revision_id, title, claim, conditions, tags) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "ent_legacy_0001",
                "rev_legacy_0001",
                "legacy orbit warning",
                "LEGACY0001 current published warning SY-42",
                None,
                "[]",
            ),
        )

        # Entry 2: published R2 with a pending proposal R3 (legacy current pointer stays R2).
        connection.execute(
            "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, current_revision_id) "
            "VALUES (?, 'shared', ?, 'agt_legacy_author', NULL)",
            ("ent_legacy_0002", now),
        )
        revision(
            "rev_legacy_0002",
            "ent_legacy_0002",
            prev=None,
            title="legacy pending base",
            claim="LEGACY0002 published base claim",
            lifecycle="published",
            evidence_class="source_checked",
            content_hash="d" * 64,
        )
        revision(
            "rev_legacy_0003",
            "ent_legacy_0002",
            prev="rev_legacy_0002",
            title="legacy pending replacement",
            claim="LEGACY0003 pending replacement claim",
            lifecycle="candidate",
            evidence_class="unverified",
            content_hash="e" * 64,
        )
        connection.execute(
            "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
            ("rev_legacy_0002", "ent_legacy_0002"),
        )
        connection.execute(
            "INSERT INTO provenance_edges (edge_id, from_revision_id, to_revision_id, relation, created_at) "
            "VALUES (?, ?, ?, 'derived_from', ?)",
            ("prv_legacy_0003", "rev_legacy_0003", "rev_legacy_0002", now),
        )
        connection.execute(
            "INSERT INTO review_jobs (job_id, entry_id, revision_id, state, priority, created_at, attempts) "
            "VALUES (?, ?, ?, 'queued', 0.0, ?, 0)",
            ("job_legacy_0003", "ent_legacy_0002", "rev_legacy_0003", now),
        )
        connection.execute(
            "INSERT INTO entry_fts (entry_id, revision_id, title, claim, conditions, tags) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "ent_legacy_0002",
                "rev_legacy_0002",
                "legacy pending base",
                "LEGACY0002 published base claim",
                None,
                "[]",
            ),
        )

        # Entry 3: archived history that must never be reactivated.
        connection.execute(
            "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, current_revision_id) "
            "VALUES (?, 'shared', ?, 'agt_legacy_author', NULL)",
            ("ent_legacy_0003", now),
        )
        revision(
            "rev_legacy_0004",
            "ent_legacy_0003",
            prev=None,
            title="legacy archived",
            claim="LEGACY0004 archived claim archive_sentinel",
            lifecycle="archived",
            evidence_class="unverified",
            content_hash="f" * 64,
        )
        connection.execute(
            "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
            ("rev_legacy_0004", "ent_legacy_0003"),
        )
        return {
            "evidence_id": evidence_id,
            "evidence_sha256": evidence_sha,
            "evidence_storage_path": storage_rel,
            "entry_ids": ["ent_legacy_0001", "ent_legacy_0002", "ent_legacy_0003"],
            "revision_ids": [
                "rev_legacy_0000",
                "rev_legacy_0001",
                "rev_legacy_0002",
                "rev_legacy_0003",
                "rev_legacy_0004",
            ],
        }
    finally:
        connection.close()
