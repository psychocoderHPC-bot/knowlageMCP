# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Phase F gatewayctl and admin client additions."""

from __future__ import annotations

import json
from typing import Any

import pytest

from knowlage_mcp import gatewayctl
from knowlage_mcp.admin_client import AdminClient, AdminUnavailable
from knowlage_mcp.config import default_config

_SAMPLE_STATS: dict[str, Any] = {
    "window_days": 30,
    "generated_at": "2026-01-01T00:00:00.000000Z",
    "namespaces": ["shared"],
    "suppressed_groups": 1,
    "metrics": {
        "capture_coverage": {
            "completed_families": 2,
            "families_with_substantive_capture": 1,
            "coverage": 0.5,
            "unfinished_families": 0,
        },
        "write_distribution": {
            "median_unique_observations_per_task": 0.5,
            "p95_unique_observations_per_task": 1.0,
            "kind_histogram": {"observation": 1},
            "exact_duplicates": 0,
            "corrections": 0,
            "budget_failures": 0,
            "permission_failures": 0,
        },
        "review_health": {
            "pending_by_age": {},
            "pending_by_importance": {},
            "oldest_eligible_age_s": None,
            "exhausted_queue": 0,
            "publication_delay_s": {},
            "contributor_independence": {},
        },
        "retrieval_funnel": {"reads": 0, "helpful": 1},
        "cost": {"serialized_bytes": 0, "estimated_tokens": 0},
        "repeated_investigation": {"status": "unknown"},
        "capture_recall": {"status": "unknown"},
    },
    "warnings": ["Client-reported labels are unverified."],
}


@pytest.fixture
def fake_admin(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any] | None]]:
    calls: list[tuple[str, dict[str, Any] | None]] = []
    monkeypatch.setattr(gatewayctl, "load_config", lambda path=None: default_config())

    def call(self: Any, command: str, arguments: dict[str, Any] | None = None) -> Any:
        del self
        calls.append((command, arguments))
        return _SAMPLE_STATS

    monkeypatch.setattr(gatewayctl.AdminClient, "call", call)
    return calls


def test_gatewayctl_knowledge_stats_json_human_and_args(
    fake_admin: list[tuple[str, dict[str, Any] | None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        gatewayctl.main(["knowledge-stats", "--days", "30", "--format", "json", "--namespace", "shared"]) == 0
    )
    assert fake_admin[-1] == (
        "knowledge.stats",
        {"days": 30, "namespaces": ["shared"]},
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["metrics"] == _SAMPLE_STATS["metrics"]
    assert gatewayctl.main(["knowledge-stats", "--days", "30"]) == 0
    assert fake_admin[-1] == ("knowledge.stats", {"days": 30, "namespaces": []})
    human = capsys.readouterr().out
    assert human.strip()
    assert "capture" in human.lower()
    assert "knowledge" in human.lower()
    assert gatewayctl.main(["knowledge-stats", "--format", "json", "--days", "7"]) == 0
    assert fake_admin[-1][1]["days"] == 7
    assert json.loads(capsys.readouterr().out)["window_days"] == 30


def test_gatewayctl_review_topic_and_backup_ledger_commands(
    fake_admin: list[tuple[str, dict[str, Any] | None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert gatewayctl.main(["review", "requeue", "job_1", "--reason", "new evidence", "--json"]) == 0
    assert fake_admin[-1] == ("review.requeue", {"job_id": "job_1", "reason": "new evidence"})
    assert gatewayctl.main(["review", "requeue", "job_2", "--json"]) == 0
    assert fake_admin[-1] == ("review.requeue", {"job_id": "job_2", "reason": "operator requeue"})
    assert gatewayctl.main(["topic", "rebuild", "topic_1", "--namespace", "shared", "--json"]) == 0
    assert fake_admin[-1] == ("topic.rebuild", {"topic_id": "topic_1", "namespace": "shared"})
    assert (
        gatewayctl.main(
            [
                "backup",
                "restore",
                "snap",
                "--destination",
                "dest",
                "--ledger",
                "ledger.jsonl",
                "--json",
            ]
        )
        == 0
    )
    assert fake_admin[-1] == (
        "backup.restore",
        {"path": "snap", "destination": "dest", "ledger": "ledger.jsonl"},
    )
    capsys.readouterr()


def test_gatewayctl_knowledge_stats_error_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gatewayctl, "load_config", lambda path=None: default_config())

    def unavailable(self: Any, command: str, arguments: dict[str, Any] | None = None) -> Any:
        del self, command, arguments
        raise AdminUnavailable("admin socket is unavailable")

    monkeypatch.setattr(gatewayctl.AdminClient, "call", unavailable)
    assert gatewayctl.main(["knowledge-stats", "--format", "json"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "BACKEND_UNAVAILABLE"


def test_admin_client_convenience_methods(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any] | None]] = []
    monkeypatch.setattr(
        AdminClient,
        "call",
        lambda self, command, arguments=None: calls.append((command, arguments)) or {"ok": True},
    )
    client = AdminClient("/tmp/does-not-matter.sock")
    assert client.knowledge_stats(days=14, namespaces=["shared"]) == {"ok": True}
    assert calls[-1] == ("knowledge.stats", {"days": 14, "namespaces": ["shared"]})
    client.review_requeue("job-1", "reason")
    assert calls[-1] == ("review.requeue", {"job_id": "job-1", "reason": "reason"})
    client.topic_rebuild("topic-1", "shared")
    assert calls[-1] == ("topic.rebuild", {"topic_id": "topic-1", "namespace": "shared"})
    client.backup_restore("snap", "dest", "ledger")
    assert calls[-1] == (
        "backup.restore",
        {"path": "snap", "destination": "dest", "ledger": "ledger"},
    )
