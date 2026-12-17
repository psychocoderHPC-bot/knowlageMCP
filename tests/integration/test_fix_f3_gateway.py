# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""F3 integration regressions: hardened registration and evidence ACLs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import RunningGateway, free_port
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
from knowlage_mcp.gateway import create_app
from knowlage_mcp.service import KnowledgeService

pytestmark = pytest.mark.integration

PRINCIPAL_HEADER = "X-Knowlage-Principal"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client: httpx2.Client, label: str) -> dict[str, Any]:
    response = client.post(
        "/v1/bridge/register",
        json={"mode": "root", "label": label, "model": "pytest", "provider": "local"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _hardened_config(tmp_path: Path, runtime: Path) -> Config:
    data = tmp_path / "hardened-data"
    config = Config(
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
            runtime_socket=runtime / "admin.sock",
        ),
        identity=IdentityConfig(
            hardened=True,
            auth_provider="trusted_transport",
            allow_anonymous_enrollment=False,
        ),
        limits=LimitsConfig(
            registration_per_minute_per_source=1000,
            registration_per_minute_global=10000,
            requests_per_minute=1000,
            request_burst=1000,
            requests_per_minute_global=10000,
            request_burst_global=10000,
        ),
    )
    return resolve_paths(config)


def test_hardened_gateway_http_and_mcp_registration_are_usable_and_fail_closed(
    tmp_path: Path,
    short_runtime_dir: Path,
    gateway_factory: Any,
) -> None:
    running: RunningGateway = gateway_factory(_hardened_config(tmp_path, short_runtime_dir))
    with httpx2.Client(base_url=running.base_url) as client:
        anonymous = client.post("/v1/bridge/register", json={"mode": "root", "label": "anonymous"})
        assert anonymous.status_code == 401, anonymous.text
        assert anonymous.json()["error"]["code"] == "AUTH_REQUIRED"

        malformed = client.post(
            "/v1/bridge/register",
            headers={PRINCIPAL_HEADER: "x" * 257},
            json={"mode": "root", "label": "malformed"},
        )
        assert malformed.status_code == 401, malformed.text
        assert malformed.json()["error"]["code"] == "AUTH_REQUIRED"

        first = client.post(
            "/v1/bridge/register",
            headers={PRINCIPAL_HEADER: "alice"},
            json={"mode": "root", "label": "alice", "model": "pytest", "provider": "local"},
        )
        assert first.status_code == 200, first.text
        alice = first.json()
        assert alice["grants"] == [{"namespace": "shared", "role": "reader"}]
        second = client.post(
            "/v1/bridge/register",
            headers={PRINCIPAL_HEADER: "alice"},
            json={"mode": "root", "label": "alice-again", "model": "pytest", "provider": "local"},
        )
        assert second.status_code == 200, second.text
        assert second.json()["agent_id"] == alice["agent_id"]
        assert second.json()["session_id"] != alice["session_id"]

        tool = client.post(
            "/v1/tools/register_agent",
            headers={PRINCIPAL_HEADER: "carol"},
            json={"label": "carol", "model": "pytest", "provider": "local"},
        )
        assert tool.status_code == 200, tool.text
        tool_body = tool.json()
        assert tool_body["ok"] is True
        assert tool_body["data"]["grants"] == [{"namespace": "shared", "role": "reader"}]
        carol_id = tool_body["data"]["agent_id"]

    async def _mcp_calls() -> None:
        async with (
            httpx2.AsyncClient(headers={PRINCIPAL_HEADER: "bob"}) as http_client,
            streamable_http_client(f"{running.base_url}/mcp", http_client=http_client) as (
                read,
                write,
            ),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool("register_agent", {"label": "bob"})
            envelope = json.loads(result.content[0].text)
            assert envelope["ok"] is True, envelope
            assert envelope["data"]["grants"] == [{"namespace": "shared", "role": "reader"}]
            assert envelope["data"]["agent_id"] not in {alice["agent_id"], carol_id}

        async with (
            httpx2.AsyncClient() as http_client,
            streamable_http_client(f"{running.base_url}/mcp", http_client=http_client) as (
                read,
                write,
            ),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool("register_agent", {"label": "anonymous-mcp"})
            envelope = json.loads(result.content[0].text)
            assert envelope["ok"] is False, envelope
            assert envelope["error"]["code"] == "AUTH_REQUIRED"

    asyncio.run(_mcp_calls())
    status = running.service.status()
    assert status["agents_active"] == 3
    assert status["sessions_active"] == 4


def test_hardened_gateway_untrusted_peer_forged_header_fails_closed(
    tmp_path: Path,
    short_runtime_dir: Path,
) -> None:
    config = _hardened_config(tmp_path, short_runtime_dir)
    database = Database(config.storage.database)
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=config.storage.evidence_quota_bytes,
        max_object_bytes=config.limits.evidence_object_bytes,
    )
    service = KnowledgeService(config, database, evidence)
    service.bootstrap()
    app = create_app(config, service)

    async def _call() -> None:
        transport = httpx2.ASGITransport(app=app, client=("198.51.100.7", 43210))
        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            response = await client.post(
                "/v1/bridge/register",
                headers={PRINCIPAL_HEADER: "forged"},
                json={"mode": "root", "label": "forged"},
            )
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "BACKEND_UNAVAILABLE"

    try:
        asyncio.run(_call())
        status = service.status()
        assert status["agents_active"] == 0
        assert status["sessions_active"] == 0
    finally:
        service.close()


def test_gateway_staged_evidence_download_is_uploader_bound(gateway_server: RunningGateway) -> None:
    payload = b"f3 staged evidence body"
    with httpx2.Client(base_url=gateway_server.base_url) as client:
        uploader = _register(client, "evidence-uploader")
        other = _register(client, "evidence-other")
        uploaded = client.post(
            "/v1/bridge/evidence",
            headers={**_auth(uploader["session_token"]), "Content-Type": "text/plain"},
            content=payload,
        )
        assert uploaded.status_code == 200, uploaded.text
        evidence_id = uploaded.json()["evidence_id"]

        allowed = client.get(f"/v1/bridge/evidence/{evidence_id}", headers=_auth(uploader["session_token"]))
        assert allowed.status_code == 200, allowed.text
        assert allowed.content == payload

        denied = client.get(f"/v1/bridge/evidence/{evidence_id}", headers=_auth(other["session_token"]))
        assert denied.status_code == 404, denied.text
        assert denied.json()["error"]["code"] == "NOT_FOUND"
        assert payload not in denied.content
