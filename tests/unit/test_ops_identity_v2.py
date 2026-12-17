# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase F hardened identity profile: fail-closed, least privilege and lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env
from knowlage_mcp.config import (
    Config,
    LimitsConfig,
    RetrievalConfig,
    ReviewConfig,
    StorageConfig,
    resolve_paths,
)
from knowlage_mcp.db import Database
from knowlage_mcp.evidence import EvidenceStore
from knowlage_mcp.identity import (
    IdentityManager,
    principal_digest,
    registration_transport_context,
    trusted_transport_verified,
    verified_principal_from_headers,
)
from knowlage_mcp.models import ErrorCode, NamespaceRole, RecordOutcomeRequest, ServiceError
from knowlage_mcp.ops import validate_identity_profile
from knowlage_mcp.service import KnowledgeService


def _set_identity(config: Config, **values: Any) -> None:
    for key, value in values.items():
        object.__setattr__(config.identity, key, value)


def _build_hardened(tmp_path: Path, **identity_values: Any) -> tuple[KnowledgeService, Database, Config]:
    base = tmp_path / "data"
    config = Config(
        storage=StorageConfig(
            database=base / "knowledge.sqlite3",
            evidence_dir=base / "evidence",
            backup_dir=base / "backups",
        ),
        limits=LimitsConfig(
            registration_per_minute_per_source=1000,
            registration_per_minute_global=10000,
            requests_per_minute=1000,
            request_burst=1000,
        ),
        review=ReviewConfig(),
        retrieval=RetrievalConfig(),
    )
    _set_identity(config, **identity_values)
    config = resolve_paths(config)
    database = Database(config.storage.database)
    database.migrate()
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=8 * 1024 * 1024,
        max_object_bytes=config.limits.evidence_object_bytes,
    )
    service = KnowledgeService(config, database, evidence)
    service.bootstrap()
    return service, database, config


def test_hardened_startup_fails_closed_on_misconfigured_provider(tmp_path: Path) -> None:
    for provider in ("bogus", "none"):
        base = tmp_path / provider / "data"
        config = Config(
            storage=StorageConfig(
                database=base / "knowledge.sqlite3",
                evidence_dir=base / "evidence",
                backup_dir=base / "backups",
            )
        )
        _set_identity(config, hardened=True, auth_provider=provider, allow_anonymous_enrollment=True)
        config = resolve_paths(config)
        database = Database(config.storage.database)
        database.migrate()
        evidence = EvidenceStore(
            config.storage.evidence_dir,
            quota_bytes=1024 * 1024,
            max_object_bytes=1024,
        )
        with pytest.raises(ServiceError) as excinfo:
            KnowledgeService(config, database, evidence)
        assert excinfo.value.code is ErrorCode.BACKEND_UNAVAILABLE
        assert "token=" not in str(excinfo.value).lower()
        assert "token=" not in excinfo.value.message.lower()
        database.close()
        problems = validate_identity_profile(config)
        assert problems


def test_hardened_denies_anonymous_and_least_privilege_verified_principal(
    tmp_path: Path,
) -> None:
    service, database, config = _build_hardened(
        tmp_path,
        hardened=True,
        auth_provider="trusted_transport",
        allow_anonymous_enrollment=True,
        session_idle_timeout=60,
        session_absolute_lifetime=120,
    )
    try:
        conn = database.connect()
        assert conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        with pytest.raises(ServiceError) as anonymous:
            service.register(mode="root", label="anonymous")
        assert anonymous.value.code in {
            ErrorCode.FORBIDDEN,
            ErrorCode.AUTH_REQUIRED,
            ErrorCode.BACKEND_UNAVAILABLE,
        }
        with pytest.raises(ServiceError) as unavailable:
            service.identity.register(
                mode="root",
                label="alice",
                verified_principal="alice",
                auth_provider_available=False,
            )
        assert unavailable.value.code is ErrorCode.BACKEND_UNAVAILABLE
        registration = service.identity.register(
            mode="root",
            label="alice",
            verified_principal="alice",
        )
        assert {grant.role for grant in registration.grants} == {NamespaceRole.READER}
        assert {grant.namespace for grant in registration.grants} == {"shared"}
        assert registration.root_agent_id == registration.agent_id
        second = service.identity.register(
            mode="root",
            label="alice-again",
            verified_principal="alice",
        )
        assert second.agent_id == registration.agent_id
        assert second.session_id != registration.session_id
        digest = principal_digest("alice")
        assert service.identity.principal_for_agent(registration.agent_id) == digest
        audit_blob = json.dumps(
            [dict(row) for row in conn.execute("SELECT action, details FROM audit_events").fetchall()],
            default=str,
        )
        assert "alice" not in audit_blob
        assert digest in audit_blob
        status = service.identity.identity_status()
        assert status["hardened"] is True
        assert status["auth_provider"] == "trusted_transport"
        assert status["anonymous_enrollment_allowed"] is False
        session = service.authenticate(registration.session_token)
        request = service.request_mentor(session, "shared", ["review"])
        assert request.request_id
        assert (
            verified_principal_from_headers(
                {"x-knowlage-principal": "alice"},
                config,
                transport_verified=True,
            )
            == "alice"
        )
        assert (
            verified_principal_from_headers(
                {"X-Knowlage-Principal": "alice"},
                config,
                transport_verified=False,
            )
            is None
        )
    finally:
        service.close()


def test_hardened_lifecycle_existing_expiry_and_revocation(env: ServiceEnv) -> None:
    first = env.register(label="trusted-existing")
    second = env.register(label="trusted-revoked")
    session = env.session(first)
    env.service.knowledge.record_outcome(
        session,
        RecordOutcomeRequest(outcome="success", task_label="lifecycle-task"),
    )
    _set_identity(
        env.config,
        hardened=True,
        auth_provider="trusted_transport",
        allow_anonymous_enrollment=True,
    )
    active = env.service.authenticate(first.session_token)
    assert active.agent_id == first.agent_id
    with pytest.raises(ServiceError) as denied_mentor:
        env.service.request_mentor(active, "shared", ["review"])
    assert denied_mentor.value.code is ErrorCode.FORBIDDEN
    env.clock.advance(env.config.identity.session_idle_timeout + 1)
    with pytest.raises(ServiceError) as expired:
        env.service.authenticate(first.session_token)
    assert expired.value.code is ErrorCode.SESSION_EXPIRED
    env.service.revoke_session(second.session_id)
    with pytest.raises(ServiceError) as revoked:
        env.service.authenticate(second.session_token)
    assert revoked.value.code is ErrorCode.SESSION_EXPIRED


def test_identity_manager_hardened_runtime_provider_check(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    try:
        _set_identity(env.config, hardened=True, auth_provider="unsupported")
        with pytest.raises(ServiceError) as excinfo:
            env.service.identity.register(
                mode="root", verified_principal="alice", auth_provider_available=True
            )
        assert excinfo.value.code is ErrorCode.BACKEND_UNAVAILABLE
        _set_identity(env.config, hardened=True, auth_provider="trusted_transport")
        with pytest.raises(ServiceError) as malformed:
            env.service.identity.register(mode="root", verified_principal="bad\x00principal")
        assert malformed.value.code is ErrorCode.FORBIDDEN
        assert IdentityManager.__name__
        assert validate_identity_profile(env.config) == []
    finally:
        env.service.close()


def test_hardened_service_register_wiring_accepts_verified_transport_and_denies_rest(
    tmp_path: Path,
) -> None:
    service, database, config = _build_hardened(
        tmp_path,
        hardened=True,
        auth_provider="trusted_transport",
        allow_anonymous_enrollment=False,
    )
    try:
        assert trusted_transport_verified("127.0.0.1", config) is True
        assert trusted_transport_verified("::1", config) is True
        assert trusted_transport_verified("198.51.100.7", config) is False
        assert trusted_transport_verified(None, config) is False
        assert registration_transport_context(
            {"X-Knowlage-Principal": "alice"}, config, transport_verified=True
        ) == ("alice", True)
        assert registration_transport_context(
            {"X-Knowlage-Principal": "alice"}, config, transport_verified=False
        ) == (None, False)
        assert registration_transport_context(
            {"X-Knowlage-Principal": "x" * 257}, config, transport_verified=True
        ) == (None, True)
        assert registration_transport_context(
            {"X-Knowlage-Principal": "   "}, config, transport_verified=True
        ) == (None, True)

        with pytest.raises(ServiceError) as anonymous:
            service.register(mode="root", label="anonymous")
        assert anonymous.value.code is ErrorCode.AUTH_REQUIRED
        with pytest.raises(ServiceError) as unavailable:
            service.register(
                mode="root",
                label="alice",
                verified_principal="alice",
                auth_provider_available=False,
            )
        assert unavailable.value.code is ErrorCode.BACKEND_UNAVAILABLE
        with pytest.raises(ServiceError) as malformed:
            service.register(
                mode="root",
                label="alice",
                verified_principal="bad\x00principal",
                auth_provider_available=True,
            )
        assert malformed.value.code is ErrorCode.FORBIDDEN

        registration = service.register(
            mode="root",
            label="alice",
            verified_principal="alice",
            auth_provider_available=True,
        )
        assert registration.root_agent_id == registration.agent_id
        assert {grant.role for grant in registration.grants} == {NamespaceRole.READER}
        assert {grant.namespace for grant in registration.grants} == {"shared"}
        repeat = service.register(
            mode="root",
            label="alice-again",
            verified_principal="alice",
            auth_provider_available=True,
        )
        assert repeat.agent_id == registration.agent_id
        assert repeat.session_id != registration.session_id
        assert service.identity.principal_for_agent(registration.agent_id) == principal_digest("alice")
        conn = database.connect()
        assert conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2
        audit_blob = json.dumps(
            [dict(row) for row in conn.execute("SELECT action, details FROM audit_events").fetchall()],
            default=str,
        )
        assert "alice" not in audit_blob
    finally:
        service.close()
