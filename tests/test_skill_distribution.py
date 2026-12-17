# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Skill distribution, packaging, and legacy-fallback verification."""

from __future__ import annotations

import hashlib
import importlib.resources
import importlib.util
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

from knowlage_mcp import SKILL_RESOURCE_URI, TOOL_NAMES
from knowlage_mcp.config import Config, StorageConfig, resolve_paths
from knowlage_mcp.db import Database
from knowlage_mcp.evidence import EvidenceStore
from knowlage_mcp.mcp_server import ALL_TOOL_NAMES, call_tool, local_skill_text
from knowlage_mcp.service import KnowledgeService

WORKER_SHA256 = "d8fbe111329f4101c0343ce1b19dec7b226132e3a0e87992c3a405cbfab88e43"
MENTOR_SHA256 = "e4a16a3759bb45f3c1fb3a3b0519f9cf55d61fc7cdc0f2ad0c80af458ac28363"

LEGACY_AND_NEW_WORKER_TOOLS = {
    "get_protocol_info",
    "register_agent",
    "delegate_child",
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
    "request_mentor",
    "upload_evidence",
    "get_evidence_text",
    "search_compact",
    "changes_since",
    "capture_checkpoint",
    "save_task_note",
    "get_task_notes",
    "find_related",
    "record_feedback",
    "get_topic",
}

#: New tool surface mentions and the fallback text that covers older hosts.
WORKER_FALLBACKS: dict[str, tuple[str, ...]] = {
    "get_context": ("On older bridges use the original arguments", "including candidates"),
    "search_compact": ("Use search_compact or search",),
    "changes_since": ("If unsupported use focused search.",),
    "get_topic": ("Use search_compact or search",),
    "capture_checkpoint": ("On older bridges search first and call record or propose_revision.",),
    "find_related": ("For an ambiguous overlap use find_related or search.",),
    "save_task_note": ("private task note where supported",),
    "get_task_notes": ("resume with get_task_notes when supported",),
    "record_feedback": ("record_feedback for materially used revisions when supported.",),
}


def _load_sync_module() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "sync_skills.py"
    spec = importlib.util.spec_from_file_location("knowlage_mcp_sync_skills", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _canonical_paths(repo_root: Path) -> tuple[Path, Path]:
    return (
        repo_root / "src" / "knowlage_mcp" / "resources" / "SKILL.md",
        repo_root / "src" / "knowlage_mcp" / "resources" / "mentor.md",
    )


def _generated_paths(repo_root: Path) -> tuple[Path, Path]:
    return (
        repo_root / "skills" / "knowlageMCP" / "SKILL.md",
        repo_root / "skills" / "knowlageMCP" / "mentor.md",
    )


def _build_service(root: Path) -> tuple[KnowledgeService, Database]:
    base = root / "data"
    config = resolve_paths(
        Config(
            storage=StorageConfig(
                database=base / "knowledge.sqlite3",
                evidence_dir=base / "evidence",
                backup_dir=base / "backups",
            )
        )
    )
    database = Database(config.storage.database)
    database.migrate()
    evidence = EvidenceStore(
        config.storage.evidence_dir,
        quota_bytes=8 * 1024 * 1024,
        max_object_bytes=1024 * 1024,
    )
    service = KnowledgeService(config, database, evidence)
    service.bootstrap()
    return service, database


def test_packaged_and_generated_skill_copies_are_exact_bytes(repo_root: Path) -> None:
    canonical_worker, canonical_mentor = _canonical_paths(repo_root)
    generated_worker, generated_mentor = _generated_paths(repo_root)
    worker_bytes = canonical_worker.read_bytes()
    mentor_bytes = canonical_mentor.read_bytes()

    assert worker_bytes == generated_worker.read_bytes()
    assert mentor_bytes == generated_mentor.read_bytes()
    assert hashlib.sha256(worker_bytes).hexdigest() == WORKER_SHA256
    assert hashlib.sha256(mentor_bytes).hexdigest() == MENTOR_SHA256
    assert worker_bytes.endswith(b"\n") and not worker_bytes.endswith(b"\n\n")
    assert mentor_bytes.endswith(b"\n") and not mentor_bytes.endswith(b"\n\n")
    license_tag = "SPDX-License-" + "Identifier: ISC"
    for content in (worker_bytes, mentor_bytes):
        text = content.decode("utf-8")
        assert "SPDX-FileCopyrightText: 2026 René Widera" in text
        assert license_tag in text


def test_sync_script_check_and_drift_detection(repo_root: Path, tmp_path: Path) -> None:
    sync_module = _load_sync_module()
    files, problems = sync_module.inspect(repo_root)
    assert problems == []
    assert {item.name: item.digest for item in files} == {
        "SKILL.md": WORKER_SHA256,
        "mentor.md": MENTOR_SHA256,
    }

    script = repo_root / "scripts" / "sync_skills.py"
    result = subprocess.run(
        [sys.executable, str(script), "--check"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert WORKER_SHA256 in result.stdout
    assert MENTOR_SHA256 in result.stdout

    copy_root = tmp_path / "repo"
    shutil.copytree(
        repo_root / "src" / "knowlage_mcp" / "resources", copy_root / "src" / "knowlage_mcp" / "resources"
    )
    shutil.copytree(repo_root / "skills" / "knowlageMCP", copy_root / "skills" / "knowlageMCP")
    drift_path = copy_root / "skills" / "knowlageMCP" / "mentor.md"
    drift_path.write_bytes(drift_path.read_bytes() + b"drift\n")
    _, drifted_problems = sync_module.inspect(copy_root)
    assert drifted_problems
    assert "mentor.md" in drifted_problems[0]
    assert "sha256" in drifted_problems[0]

    sync_module.sync(copy_root)
    _, fixed_problems = sync_module.inspect(copy_root)
    assert fixed_problems == []
    assert (
        drift_path.read_bytes()
        == (repo_root / "src" / "knowlage_mcp" / "resources" / "mentor.md").read_bytes()
    )


def test_packaged_resources_are_readable_through_importlib(repo_root: Path) -> None:
    canonical_worker, canonical_mentor = _canonical_paths(repo_root)
    resource_dir = importlib.resources.files("knowlage_mcp.resources")
    assert resource_dir.joinpath("SKILL.md").read_bytes() == canonical_worker.read_bytes()
    assert resource_dir.joinpath("mentor.md").read_bytes() == canonical_mentor.read_bytes()


def test_wheel_exposes_exact_skill_resources(repo_root: Path, tmp_path: Path) -> None:
    out_dir = tmp_path / "wheelhouse"
    out_dir.mkdir()
    build_code = "import sys\nfrom hatchling.build import build_wheel\nprint(build_wheel(sys.argv[1]))\n"
    result = subprocess.run(
        [sys.executable, "-c", build_code, str(out_dir)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    wheel = out_dir / result.stdout.strip().splitlines()[-1]
    canonical_worker, canonical_mentor = _canonical_paths(repo_root)
    worker_bytes = canonical_worker.read_bytes()
    mentor_bytes = canonical_mentor.read_bytes()

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        skill_path = "knowlage_mcp/resources/SKILL.md"
        mentor_path = "knowlage_mcp/resources/mentor.md"
        assert skill_path in names
        assert mentor_path in names
        assert archive.read(skill_path) == worker_bytes
        assert archive.read(mentor_path) == mentor_bytes
        assert hashlib.sha256(archive.read(skill_path)).hexdigest() == WORKER_SHA256
        assert hashlib.sha256(archive.read(mentor_path)).hexdigest() == MENTOR_SHA256


def test_worker_skill_mentions_are_covered_or_have_legacy_fallback(repo_root: Path) -> None:
    worker_path, _ = _canonical_paths(repo_root)
    text = worker_path.read_text(encoding="utf-8")
    negotiated = set(TOOL_NAMES) | set(ALL_TOOL_NAMES) | {"get_evidence_text"}

    for tool in LEGACY_AND_NEW_WORKER_TOOLS:
        assert tool in text, f"worker skill does not mention {tool}"
    assert "immediate mode, compact format and 2,000 bytes" in text
    assert "Keep the returned watermark." in text
    assert "pre-compaction hook" in text
    assert "Never poll on every tool call." in text

    for tool, markers in WORKER_FALLBACKS.items():
        if tool in negotiated:
            continue
        assert any(marker in text for marker in markers), (
            f"worker skill mentions {tool} without negotiated support or a documented fallback"
        )


def test_mentor_skill_covers_review_surface_and_fallback(repo_root: Path) -> None:
    _, mentor_path = _canonical_paths(repo_root)
    text = mentor_path.read_text(encoding="utf-8")
    assert "Inspect get_protocol_info, register once" in text
    for tool in (
        "get_protocol_info",
        "request_mentor",
        "enrollment_status",
        "review_next",
        "get_entry",
        "get_evidence_text",
        "submit_review",
        "review_consolidate",
        "propose_revision",
    ):
        assert tool in text
    assert "When review_consolidate is available" in text
    assert "On older hosts propose_revision" in text
    assert "Never assign operator_confirmed." in text
    assert "Never publish your own synthesis." in text


async def test_served_skill_is_exact_untruncated_and_legacy_calls_work(tmp_path: Path) -> None:
    worker_path, _ = _canonical_paths(Path(__file__).resolve().parents[1])
    expected = worker_path.read_bytes().decode("utf-8")
    service, database = _build_service(tmp_path)
    try:
        assert service.get_skill_text() == expected
        assert local_skill_text() == expected
        envelope = await call_tool(service, "get_usage_skill", {}, None)
        assert envelope["ok"] is True
        assert envelope["data"]["uri"] == SKILL_RESOURCE_URI
        assert envelope["data"]["text"] == expected
        assert envelope["data"]["truncated"] is False

        registration = service.register(mode="root", label="legacy-fallback", source="test")
        token = registration.session_token
        context = await call_tool(
            service,
            "get_context",
            {"task": "legacy fallback check", "scope": {"repository": "example/repo"}},
            token,
        )
        assert context["ok"] is True
        search = await call_tool(service, "search", {"query": "legacy fallback"}, token)
        assert search["ok"] is True
        recorded = await call_tool(
            service,
            "record",
            {
                "namespace": "shared",
                "entry": {
                    "kind": "observation",
                    "title": "Legacy fallback path",
                    "claim": "Legacy record arguments remain accepted.",
                },
            },
            token,
        )
        assert recorded["ok"] is True
    finally:
        database.close()
