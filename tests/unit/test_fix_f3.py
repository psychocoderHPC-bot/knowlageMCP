# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""F3 regressions: feature advertisement and staged evidence download ACLs."""

from __future__ import annotations

import importlib.util
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv
from knowlage_mcp import CAPABILITIES, PROTOCOL_FEATURES
from knowlage_mcp.db import get_metadata, iso
from knowlage_mcp.models import (
    EntryPayload,
    ErrorCode,
    EvidenceRef,
    Kind,
    RecordRequest,
    ServiceError,
)


def _load_benchmark_surface(repo_root: Path) -> Any:
    benchmarks = repo_root / "benchmarks"
    inserted = False
    if str(benchmarks) not in sys.path:
        sys.path.insert(0, str(benchmarks))
        inserted = True
    try:
        spec = importlib.util.spec_from_file_location(
            "f3_run_memory_acceptance", benchmarks / "run_memory_acceptance.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if inserted:
            sys.path.remove(str(benchmarks))


def test_protocol_advertises_memory_v2_and_benchmark_surface_is_ready(
    env: ServiceEnv, repo_root: Path
) -> None:
    info = env.service.get_protocol_info()
    assert info.capabilities == CAPABILITIES == ("memory_v2",)
    assert "memory_v2" in info.features
    assert info.features[:8] == PROTOCOL_FEATURES[:8]
    legacy_eight = (
        "fts5",
        "exact_phrase",
        "delegation",
        "mentor_enrollment",
        "lease_reviews",
        "deletion_ledger",
        "sqlite_online_backup",
        "jsonl_transfer",
    )
    assert info.features[:8] == legacy_eight

    module = _load_benchmark_surface(repo_root)
    surface = module.detect_surface(env.service)
    assert surface["ready"] is True
    assert surface["missing_features"] == []
    assert "memory_v2" in surface["features"]


def test_staged_evidence_download_is_bound_to_uploader_and_namespaces(env: ServiceEnv) -> None:
    wrapper = env.register(label="evidence-a")
    other = env.register(label="evidence-b")
    session_a = env.session(wrapper)
    session_b = env.session(other)

    record = env.service.store_evidence(
        session_a,
        b"staged evidence body",
        "text/plain",
        name="staged.txt",
    )
    assert env.service.authorize_evidence_download(session_a, record.evidence_id) == "text/plain"
    with pytest.raises(ServiceError) as denied:
        env.service.authorize_evidence_download(session_b, record.evidence_id)
    assert denied.value.code is ErrorCode.NOT_FOUND

    # An unregistered file with no evidence row is hidden even if its hash is known.
    orphan = env.evidence.put(b"orphan bytes", "text/plain")
    with pytest.raises(ServiceError) as orphan_denied:
        env.service.authorize_evidence_download(session_a, orphan.evidence_id)
    assert orphan_denied.value.code is ErrorCode.NOT_FOUND

    # A legacy row without any uploader binding is also denied.
    legacy_bytes = b"legacy unbound bytes"
    legacy_record = env.evidence.put(legacy_bytes, "text/plain")
    at = env.service._now()
    conn = env.db.connect()
    conn.execute(
        "INSERT INTO evidence_objects (evidence_id, sha256, size_bytes, media_type, storage_path, "
        "redacted, created_at, revision_id) VALUES (?, ?, ?, 'text/plain', ?, 0, ?, NULL)",
        (
            legacy_record.evidence_id,
            legacy_record.sha256,
            legacy_record.size_bytes,
            legacy_record.storage_path,
            iso(at),
        ),
    )
    conn.commit()
    with pytest.raises(ServiceError) as legacy_denied:
        env.service.authorize_evidence_download(session_a, legacy_record.evidence_id)
    assert legacy_denied.value.code is ErrorCode.NOT_FOUND


def test_evidence_download_uses_service_clock_for_expired_grants(env: ServiceEnv) -> None:
    writer = env.register(label="clock-writer")
    reader = env.register(label="clock-reader")
    writer_session = env.session(writer)
    reader_session = env.session(reader)

    record = env.service.store_evidence(writer_session, b"clock-sensitive evidence", "text/plain")
    entry = env.service.record(
        writer_session,
        RecordRequest(
            namespace="shared",
            entry=EntryPayload(
                kind=Kind.OBSERVATION,
                title="clock evidence",
                claim="clock-bound evidence claim",
                evidence=[EvidenceRef(evidence_id=record.evidence_id)],
            ),
        ),
    ).entry
    assert entry.revision_id

    now = env.service._now()
    conn = env.db.connect()
    expires = iso(now + timedelta(seconds=1000))
    conn.execute(
        "UPDATE grants SET expires_at = ? WHERE agent_id = ? AND namespace = 'shared' AND revoked_at IS NULL",
        (expires, reader.agent_id),
    )
    conn.commit()
    # The manual clock is in the past relative to wall time; the service clock
    # must still honor the not-yet-expired grant.
    assert env.service.authorize_evidence_download(reader_session, record.evidence_id) == "text/plain"

    env.clock.advance(1001)
    with pytest.raises(ServiceError) as expired:
        env.service.authorize_evidence_download(reader_session, record.evidence_id)
    assert expired.value.code is ErrorCode.NOT_FOUND


def test_staged_binding_metadata_does_not_store_evidence_content(env: ServiceEnv) -> None:
    registration = env.register(label="metadata-check")
    session = env.session(registration)
    record = env.service.store_evidence(session, b"SECRET-STAGED-BODY", "text/plain")
    conn = env.db.connect()
    raw = get_metadata(conn, f"evidence_upload:{record.evidence_id}")
    assert raw is not None
    assert "SECRET-STAGED-BODY" not in raw
