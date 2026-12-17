# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Operator export/import routing: v2 default with legacy v1 compatibility."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import ServiceEnv, build_env, publish_with_mentor
from knowlage_mcp import gatewayctl
from knowlage_mcp.admin_client import AdminClient
from knowlage_mcp.config import default_config
from knowlage_mcp.db import iso, utcnow
from knowlage_mcp.models import (
    CaptureCheckpointRequest,
    CheckpointItem,
    EntryPayload,
    Kind,
    SaveTaskNoteRequest,
)
from knowlage_mcp.stats import record_counter


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_admin_dispatch_exports_v2_roundtrip_and_exclusions(env: ServiceEnv, tmp_path: Path) -> None:
    writer = env.register(label="writer")
    writer_session = env.session(writer)
    captured = env.service.knowledge.capture_checkpoint(
        writer_session,
        CaptureCheckpointRequest(
            namespace="shared",
            event="checkpoint",
            idempotency_key="wiring-checkpoint",
            items=(
                CheckpointItem(
                    entry=EntryPayload(
                        kind=Kind.OBSERVATION,
                        title="Wiring export title",
                        claim="Wiring export claim body unique",
                    ),
                ),
            ),
        ),
    )
    entry_id = captured.items[0].entry_id
    revision_id = captured.items[0].revision_id
    publish_with_mentor(env, entry_id, revision_id)
    env.service.knowledge.save_task_note(
        writer_session,
        SaveTaskNoteRequest(namespace="shared", text="WIRINGNOTE private handoff text"),
    )
    with env.db.transaction() as conn:
        record_counter(
            conn,
            namespace="shared",
            operation="read",
            status="ok",
            task_label="WIRINGCOUNTERTASK",
            bytes_len=1000,
            at=utcnow(),
        )

    export_path = tmp_path / "operator-export.jsonl"
    exported = env.service.admin_dispatch("export", {"namespace": "shared", "path": str(export_path)})
    assert exported["schema_version"] == 2
    records = _records(export_path)
    assert records[0]["type"] == "header"
    assert records[0]["schema_version"] == 2
    assert "task_notes" in exported["excluded"]
    assert "counters" in exported["excluded"]
    assert "change_events" in exported["excluded"]
    text = export_path.read_text(encoding="utf-8")
    assert "WIRINGNOTE" not in text
    assert "WIRINGCOUNTERTASK" not in text

    restored_env = build_env(tmp_path / "restored")
    try:
        imported = restored_env.service.admin_dispatch("import", {"path": str(export_path)})
        assert imported["schema_version"] == 2
        assert imported["created_entries"] == 1
        assert imported["created_revisions"] == 1
        conn = restored_env.db.connect()
        row = conn.execute(
            "SELECT lifecycle, evidence_class FROM entry_revisions WHERE revision_id = ?",
            (revision_id,),
        ).fetchone()
        assert row["lifecycle"] == "published"
        assert row["evidence_class"] == "source_checked"
        assert conn.execute("SELECT COUNT(*) FROM task_notes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM counters").fetchone()[0] == 0
    finally:
        restored_env.db.close()


def test_admin_dispatch_import_respects_deletion_ledger(env: ServiceEnv, tmp_path: Path) -> None:
    kept = env.service.memory_add(
        kind="observation", namespace="shared", text="WIRINGKEEP retained claim", title="keep"
    )
    deleted = env.service.memory_add(
        kind="observation", namespace="shared", text="WIRINGDELETE ledger claim", title="delete"
    )
    export_path = tmp_path / "ledger-export.jsonl"
    env.service.admin_dispatch("export", {"namespace": "shared", "path": str(export_path)})
    ledger_path = tmp_path / "ledger.jsonl"
    ledger_path.write_text(
        json.dumps(
            {
                "object_type": "entry",
                "object_id": deleted.entry.entry_id,
                "deleted_at": iso(utcnow()),
                "reason": "forget",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    restored_env = build_env(tmp_path / "ledger-restored")
    try:
        result = restored_env.service.admin_dispatch(
            "import", {"path": str(export_path), "ledger": str(ledger_path)}
        )
        assert result["schema_version"] == 2
        assert result["skipped_deleted"] >= 1
        conn = restored_env.db.connect()
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (kept.entry.entry_id,)).fetchone()
            is not None
        )
        assert (
            conn.execute("SELECT 1 FROM entries WHERE entry_id = ?", (deleted.entry.entry_id,)).fetchone()
            is None
        )
    finally:
        restored_env.db.close()


def test_legacy_v1_export_and_import_remain_available(
    env: ServiceEnv, repo_root: Path, tmp_path: Path
) -> None:
    env.service.memory_add(
        kind="observation", namespace="shared", text="WIRINGLEGACY v1 claim", title="legacy"
    )
    legacy_path = tmp_path / "legacy-export.jsonl"
    exported = env.service.export_jsonl("shared", legacy_path)
    assert exported["entries"] == 1
    assert _records(legacy_path)[0]["schema_version"] == 1

    explicit_legacy_path = tmp_path / "admin-legacy.jsonl"
    admin_legacy = env.service.admin_dispatch(
        "export",
        {"namespace": "shared", "path": str(explicit_legacy_path), "schema_version": 1},
    )
    assert admin_legacy["entries"] == 1
    assert _records(explicit_legacy_path)[0]["schema_version"] == 1

    restored_env = build_env(tmp_path / "legacy-restored")
    try:
        fixture = repo_root / "tests" / "fixtures" / "export_v1.jsonl"
        imported = restored_env.service.admin_dispatch("import", {"path": str(fixture)})
        assert imported["schema_version"] == 1
        assert imported["created_revisions"] == 1
        conn = restored_env.db.connect()
        row = conn.execute(
            "SELECT lifecycle, evidence_class FROM entry_revisions WHERE revision_id = ?",
            ("rev_fixture0000000000000001",),
        ).fetchone()
        assert row["lifecycle"] == "candidate"
        assert row["evidence_class"] == "unverified"
        assert (
            conn.execute(
                "SELECT current_revision_id FROM entries WHERE entry_id = ?",
                ("ent_fixture0000000000000001",),
            ).fetchone()[0]
            == "rev_fixture0000000000000001"
        )
        legacy_import = restored_env.service.admin_dispatch(
            "import", {"path": str(fixture), "schema_version": 1}
        )
        assert legacy_import["skipped"] >= 1
    finally:
        restored_env.db.close()


@pytest.fixture
def fake_admin(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any] | None]]:
    calls: list[tuple[str, dict[str, Any] | None]] = []
    monkeypatch.setattr(gatewayctl, "load_config", lambda path=None: default_config())

    def call(self: Any, command: str, arguments: dict[str, Any] | None = None) -> Any:
        del self
        calls.append((command, arguments))
        return {"ok": True}

    monkeypatch.setattr(gatewayctl.AdminClient, "call", call)
    return calls


def test_gatewayctl_and_admin_client_forward_transfer_options(
    fake_admin: list[tuple[str, dict[str, Any] | None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert gatewayctl.main(["export", "--namespace", "shared", "--output", "out.jsonl", "--json"]) == 0
    assert fake_admin[-1] == ("export", {"namespace": "shared", "path": "out.jsonl"})
    assert gatewayctl.main(["export", "--output", "out.jsonl", "--schema-version", "1", "--json"]) == 0
    assert fake_admin[-1] == (
        "export",
        {"namespace": None, "path": "out.jsonl", "schema_version": 1},
    )
    assert (
        gatewayctl.main(
            [
                "import",
                "in.jsonl",
                "--dry-run",
                "--schema-version",
                "2",
                "--ledger",
                "ledger.jsonl",
                "--json",
            ]
        )
        == 0
    )
    assert fake_admin[-1] == (
        "import",
        {
            "path": "in.jsonl",
            "dry_run": True,
            "schema_version": 2,
            "ledger": "ledger.jsonl",
        },
    )
    assert gatewayctl.main(["import", "in.jsonl", "--json"]) == 0
    assert fake_admin[-1] == ("import", {"path": "in.jsonl", "dry_run": False})
    capsys.readouterr()

    client = AdminClient("/tmp/does-not-matter.sock")
    client.export_jsonl("shared", "out.jsonl")
    assert fake_admin[-1] == ("export", {"namespace": "shared", "path": "out.jsonl"})
    client.export_jsonl(None, "out.jsonl", schema_version=1)
    assert fake_admin[-1] == (
        "export",
        {"namespace": None, "path": "out.jsonl", "schema_version": 1},
    )
    client.import_jsonl("in.jsonl", dry_run=True, ledger="ledger.jsonl")
    assert fake_admin[-1] == (
        "import",
        {"path": "in.jsonl", "dry_run": True, "ledger": "ledger.jsonl"},
    )
