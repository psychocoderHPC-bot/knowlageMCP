# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""F7 acceptance regressions: hardened gateway HTTP/stdio identity boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest
from acceptance_support import free_port, live_gateway
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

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
from knowlage_mcp.models import ErrorCode, ServiceError
from knowlage_mcp.service import KnowledgeService

REPO_ROOT = Path(__file__).resolve().parents[2]
PRINCIPAL_HEADER = "X-Knowlage-Principal"
TRANSPORT_MARKER = "X-Knowlage-Transport-Verified"


def _hardened_config(tmp_path: Path, *, provider: str = "trusted_transport") -> Config:
    data = tmp_path / f"hardened-{provider}-data"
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
            runtime_socket=tmp_path / "run" / "admin.sock",
        ),
        identity=IdentityConfig(
            hardened=True,
            auth_provider=provider,
            allow_anonymous_enrollment=True,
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


def _identity_counts(config: Config) -> tuple[int, int]:
    database = Database(config.storage.database)
    try:
        conn = database.connect()
        agents = int(conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0])
        sessions = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        return agents, sessions
    finally:
        database.close()


def test_hardened_gateway_http_and_stdio_verified_header_and_denials(
    tmp_path: Path,
) -> None:
    config = _hardened_config(tmp_path)
    with live_gateway(config) as base_url:
        with httpx2.Client(base_url=base_url) as client:
            for label, headers in (
                ("anonymous", {}),
                ("spoofed-internal-marker", {TRANSPORT_MARKER: "1"}),
                ("oversized-principal", {PRINCIPAL_HEADER: "x" * 257}),
            ):
                response = client.post(
                    "/v1/bridge/register",
                    headers=headers,
                    json={"mode": "root", "label": label},
                )
                assert response.status_code == 401, (label, response.text)
                assert response.json()["error"]["code"] == "AUTH_REQUIRED", (
                    label,
                    response.text,
                )
            assert _identity_counts(config) == (0, 0)

            verified = client.post(
                "/v1/bridge/register",
                headers={PRINCIPAL_HEADER: "alice"},
                json={"mode": "root", "label": "alice", "model": "pytest", "provider": "local"},
            )
            assert verified.status_code == 200, verified.text
            alice = verified.json()
            assert alice["grants"] == [{"namespace": "shared", "role": "reader"}]
            assert alice["actor_handle"].startswith("act_")

            # Least privilege: a verified reader cannot write until granted more.
            denied_write = client.post(
                "/v1/tools/record",
                headers={"Authorization": f"Bearer {alice['session_token']}"},
                json={
                    "namespace": "shared",
                    "entry": {
                        "kind": "observation",
                        "title": "F7 reader write probe",
                        "claim": "F7 reader write probe claim",
                    },
                },
            )
            assert denied_write.status_code == 403, denied_write.text
            assert denied_write.json()["error"]["code"] == "FORBIDDEN"
        assert _identity_counts(config) == (1, 1)

        # Real stdio bridge against the hardened gateway: without a verified
        # principal header the bridge cannot register or create an agent.
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "knowlage_mcp.bridge", "--url", base_url],
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
            cwd=str(REPO_ROOT),
        )

        async def _stdio_register() -> dict[str, Any]:
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("register_agent", {"label": "stdio-unverified"})
                return json.loads(result.content[0].text)

        envelope = asyncio.run(_stdio_register())
        assert envelope["ok"] is False, envelope
        assert envelope["error"]["code"] == "AUTH_REQUIRED"
        assert _identity_counts(config) == (1, 1)


def test_hardened_gateway_untrusted_peer_forged_headers_fail_closed(
    tmp_path: Path,
) -> None:
    config = _hardened_config(tmp_path)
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
            for headers in (
                {},
                {PRINCIPAL_HEADER: "forged"},
                {PRINCIPAL_HEADER: "forged", TRANSPORT_MARKER: "1"},
            ):
                response = await client.post(
                    "/v1/bridge/register",
                    headers=headers,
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


def test_hardened_gateway_provider_none_fails_startup(tmp_path: Path) -> None:
    config = _hardened_config(tmp_path, provider="none")
    with pytest.raises(ServiceError) as excinfo, live_gateway(config):
        pytest.fail("gateway must not start without a hardened identity provider")
    assert excinfo.value.code is ErrorCode.BACKEND_UNAVAILABLE
    assert str(excinfo.value)
    assert "token=" not in str(excinfo.value).lower()
