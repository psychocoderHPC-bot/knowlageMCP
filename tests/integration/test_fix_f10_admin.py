# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""F10 integration coverage: admin socket v1 import applies a supplied ledger."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import free_port
from knowlage_mcp.admin_client import AdminClient
from knowlage_mcp.config import resolve_paths
from knowlage_mcp.db import iso, utcnow

pytestmark = pytest.mark.integration


def test_admin_socket_v1_import_applies_supplied_deletion_ledger(
    gateway_server: Any,
    admin: Any,
    gateway_factory: Any,
    gateway_config: Any,
    short_runtime_dir: Path,
    tmp_path: Path,
) -> None:
    service = gateway_server.service
    kept = service.memory_add(
        kind="observation", namespace="shared", text="F10ADMINSOCKET keep claim", title="keep"
    )
    deleted = service.memory_add(
        kind="observation", namespace="shared", text="F10ADMINSOCKET delete claim", title="delete"
    )
    export_path = tmp_path / "f10-admin-socket-v1.jsonl"
    admin.call(
        "export",
        {"namespace": "shared", "path": str(export_path), "schema_version": 1},
    )
    ledger_path = tmp_path / "f10-admin-socket-ledger.jsonl"
    deleted_at = iso(utcnow())
    ledger_path.write_text(
        "\n".join(
            json.dumps(
                {
                    "object_type": object_type,
                    "object_id": object_id,
                    "deleted_at": deleted_at,
                    "reason": "forget",
                }
            )
            for object_type, object_id in (
                ("entry", deleted.entry.entry_id),
                ("revision", deleted.entry.revision_id),
            )
        )
        + "\n",
        encoding="utf-8",
    )

    target_root = tmp_path / "target"
    target_config = gateway_config.model_copy(deep=True)
    target_config.server.port = free_port()
    target_config.storage.database = target_root / "knowledge.sqlite3"
    target_config.storage.evidence_dir = target_root / "evidence"
    target_config.storage.backup_dir = target_root / "backups"
    target_config.storage.runtime_socket = short_runtime_dir / "target.sock"
    target_config = resolve_paths(target_config)
    target = gateway_factory(target_config)
    target_admin = AdminClient(target.admin_socket, timeout=30.0)

    result = target_admin.call(
        "import",
        {
            "path": str(export_path),
            "schema_version": 1,
            "ledger": str(ledger_path),
        },
    )
    assert result["created_entries"] == 1
    assert result["created_revisions"] == 1
    assert result["skipped_deleted"] >= 1
    conn = target.service.db.connect()
    assert (
        conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (kept.entry.entry_id,)).fetchone()
        is not None
    )
    assert (
        conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (deleted.entry.entry_id,)).fetchone() is None
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM entry_identifiers WHERE entry_id = ?",
            (deleted.entry.entry_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM entry_identifiers WHERE revision_id = ?",
            (deleted.entry.revision_id,),
        ).fetchone()[0]
        == 0
    )
