# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Integration checks for F5c buffered telemetry and identifier-index wiring."""

from __future__ import annotations

from typing import Any

import httpx2

from conftest import RunningGateway


def test_http_reads_and_rejections_flush_into_admin_stats(gateway_server: RunningGateway, admin: Any) -> None:
    registration = gateway_server.service.register(label="http-reader", source="test")
    headers = {"Authorization": f"Bearer {registration.session_token}"}
    with httpx2.Client(base_url=gateway_server.base_url) as client:
        read = client.post("/v1/tools/search", headers=headers, json={"query": "telemetry probe"})
        assert read.status_code == 200, read.text
        rejected = client.post("/v1/tools/search", json={"query": "unauthorized probe"})
        assert rejected.status_code == 401, rejected.text
        assert rejected.json()["error"]["code"] == "AUTH_REQUIRED"

    stats = admin.call("knowledge.stats", {"days": 30, "namespaces": ["shared"]})
    metrics = stats["metrics"]
    assert metrics["retrieval_funnel"]["reads"] >= 1
    assert metrics["cost"]["errors"] >= 1
    assert metrics["write_distribution"]["permission_failures"] >= 1


def test_admin_memory_add_and_correct_update_identifier_index(
    gateway_server: RunningGateway, admin: Any
) -> None:
    added = admin.call(
        "memory.add",
        {
            "kind": "observation",
            "namespace": "shared",
            "text": "Use hipStreamLegacy for legacy streams.",
            "title": "hipStreamLegacy note",
        },
    )
    entry_id = str(added["entry"]["entry_id"])
    revision_id = str(added["entry"]["revision_id"])
    conn = gateway_server.service.db.connect()
    added_tokens = {
        str(row["token"])
        for row in conn.execute(
            "SELECT token FROM entry_identifiers WHERE revision_id = ?", (revision_id,)
        ).fetchall()
    }
    assert "hipstreamlegacy" in added_tokens

    found = admin.call("search", {"query": "hipStreamLegacy", "namespace": "shared"})
    returned = {str(row["entry_id"]) for row in found["results"]}
    assert entry_id in returned

    corrected = admin.call(
        "memory.correct",
        {
            "entry_id": entry_id,
            "expected_revision": revision_id,
            "text": "Use SimdPtr::shift for lane moves.",
        },
    )
    new_revision = str(corrected["entry"]["revision_id"])
    assert new_revision != revision_id
    corrected_rows = conn.execute(
        "SELECT token, field FROM entry_identifiers WHERE revision_id = ?", (new_revision,)
    ).fetchall()
    token_fields = {str(row["token"]): str(row["field"]) for row in corrected_rows}
    assert token_fields.get("simdptr::shift") == "claim"
