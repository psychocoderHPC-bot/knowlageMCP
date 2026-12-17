# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Acceptance V01-V08: visibility, discovery, atomicity, and revocation."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from acceptance_support import (
    DEFAULT_TASK,
    AcceptanceEnv,
    assert_error,
    assert_no_tokens,
    build_acceptance_env,
    checkpoint_item,
    entry_payload,
    iso_at,
    unwrap,
)


def _myers_checkpoint(evidence_id: str, token: str = "V01MYERS1729") -> dict[str, Any]:
    return {
        "namespace": "shared",
        "event": "experiment_completed",
        "idempotency_key": "experiment-42-attempt-1",
        "items": [
            checkpoint_item(
                entry_payload(
                    f"{token} Myers stack frame is 64 bytes on sm_90 with nvcc 13.3",
                    title=f"Myers stack frame {token} 64 bytes",
                    conditions="nvcc 13.3, sm_90, commit abc123",
                    limitations="not reproduced on current commit",
                    tags=["myers", "stack-frame"],
                    scope={
                        "repository": "example/myers",
                        "backend": "cuda",
                        "commit": "abc123",
                        "compiler": "nvcc-13.3",
                    },
                    sources=[
                        {
                            "kind": "conversation",
                            "role": "supporting",
                            "detail": "sanitized build excerpt",
                        }
                    ],
                    evidence=[{"evidence_id": evidence_id}],
                ),
                importance=4,
                topics=["project/myers", "technology/cuda"],
            )
        ],
    }


def test_V01_candidate_immediately_visible_across_read_surfaces(acceptance_env: AcceptanceEnv) -> None:
    env = acceptance_env
    writer = env.client(label="A", task=DEFAULT_TASK)
    reader = env.client(label="B", task=DEFAULT_TASK)
    clock_before = env.clock.now

    query = {
        "task": "Investigate Myers stack frames V01MYERS1729",
        "scope": {"repository": "example/myers", "backend": "cuda"},
        "mode": "immediate",
        "format": "compact",
        "max_bytes": 2000,
    }
    before = env.ok(reader, "get_context", **query)
    assert before.get("watermark"), before
    assert before.get("results") == []

    evidence = env.ok(
        writer,
        "upload_evidence",
        text="nvcc 13.3 sm_90 stack frame 64 bytes",
        name="myers-build.txt",
    )
    saved = env.ok(writer, "capture_checkpoint", **_myers_checkpoint(evidence["evidence_id"]))
    item = saved["items"][0]
    entry_id = item["entry_id"]
    revision_id = item["revision_id"]
    assert item["action"] == "created"
    assert item["lifecycle"] == "candidate"
    assert item["evidence_class"] == "unverified"

    row = env.rows(
        "SELECT lifecycle, evidence_class, claim FROM entry_revisions WHERE revision_id = ?",
        (revision_id,),
    )
    assert row and row[0]["lifecycle"] == "candidate"
    assert row[0]["evidence_class"] == "unverified"

    # No sleep and no clock tick between commit and the reader's next calls.
    assert env.clock.now == clock_before

    after = env.ok(reader, "get_context", **query)
    hit = next((row for row in after["results"] if row["revision_id"] == revision_id), None)
    assert hit is not None, after
    assert hit["entry_id"] == entry_id
    assert hit["lifecycle"] == "candidate"
    assert hit["evidence_class"] == "unverified"
    assert "V01MYERS1729" in hit["claim"]
    assert "nvcc 13.3" in str(hit.get("conditions", ""))

    compact = env.ok(
        reader,
        "search_compact",
        query="V01MYERS1729",
        filters={"scope": {"repository": "example/myers", "backend": "cuda"}},
        mode="applicable",
        max_results=5,
        max_bytes=2400,
    )
    assert revision_id in {item["revision_id"] for item in compact["results"]}
    compact_hit = next(item for item in compact["results"] if item["revision_id"] == revision_id)
    assert compact_hit["lifecycle"] == "candidate"
    assert compact_hit["evidence_class"] == "unverified"

    changes = env.ok(reader, "changes_since", watermark=before["watermark"])
    event = next((item for item in changes["events"] if item.get("revision_id") == revision_id), None)
    assert event is not None, changes
    assert event["action"] in {"created", "updated"}
    assert event["entry_id"] == entry_id
    assert event["lifecycle"] == "candidate"
    assert event["evidence_class"] == "unverified"
    assert "V01MYERS1729" in str(event.get("claim", ""))

    detail = env.ok(reader, "get_entry", entry_id=entry_id, revision_id=revision_id)
    assert detail["entry_id"] == entry_id
    assert detail["revision_id"] == revision_id
    assert detail["lifecycle"] == "candidate"
    assert detail["evidence_class"] == "unverified"
    assert "V01MYERS1729" in detail["claim"]
    assert "nvcc 13.3" in str(detail.get("conditions", ""))


def test_V01_visibility_survives_restart_with_new_cursor(tmp_path: Path) -> None:
    env = build_acceptance_env(tmp_path, lane="lexical")
    try:
        writer = env.client(label="A", task=DEFAULT_TASK)
        reader = env.client(label="B", task=DEFAULT_TASK)
        query = {
            "task": "Investigate Myers restarted V01RESTART",
            "scope": {"repository": "example/myers", "backend": "cuda"},
            "mode": "immediate",
            "format": "compact",
            "max_bytes": 2000,
        }
        before = env.ok(reader, "get_context", **query)
        evidence = env.ok(writer, "upload_evidence", text="restart fixture output")
        saved = env.ok(
            writer,
            "capture_checkpoint",
            namespace="shared",
            event="experiment_completed",
            idempotency_key="restart-key",
            items=[
                checkpoint_item(
                    entry_payload(
                        "V01RESTART Myers stack frame still 64 bytes",
                        title="V01RESTART Myers stack frame",
                        scope={"repository": "example/myers", "backend": "cuda"},
                        evidence=[{"evidence_id": evidence["evidence_id"]}],
                    )
                )
            ],
        )
        entry_id = saved["items"][0]["entry_id"]
        revision_id = saved["items"][0]["revision_id"]
        old_watermark = before["watermark"]

        restarted = env.restart()
        try:
            # Restart revoked the old session; the cached cursor fails closed.
            restarted.error(reader, "get_context", "SESSION_EXPIRED", **query)
            fresh = restarted.client(label="B-fresh", task=DEFAULT_TASK)
            fresh_context = restarted.ok(fresh, "get_context", **query)
            assert fresh_context.get("watermark")
            assert fresh_context["watermark"] != old_watermark
            found = restarted.ok(fresh, "search_compact", query="V01RESTART")
            assert revision_id in {item["revision_id"] for item in found["results"]}
            detail = restarted.ok(fresh, "get_entry", entry_id=entry_id, revision_id=revision_id)
            assert detail["revision_id"] == revision_id
            assert detail["lifecycle"] == "candidate"
            restarted.error(fresh, "changes_since", "CURSOR_RESTART", watermark=old_watermark)
        finally:
            restarted.close()
    finally:
        env.close()


def test_V02_no_leak_without_read_permission_and_private_namespace(
    lexical_env: AcceptanceEnv,
) -> None:
    env = lexical_env
    writer = env.client(label="A")
    reader = env.client(label="B")
    env.service.namespace_create("v02restrictedns", kind="shared")
    env.service.namespace_create("v02secretns", kind="private")
    env.service.grants_add(writer.agent_id, "v02restrictedns", "contributor")
    env.service.grants_add(writer.agent_id, "v02secretns", "contributor")

    before = env.ok(
        reader,
        "get_context",
        task="V02LEAK probe",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    restricted = env.ok(
        writer,
        "capture_checkpoint",
        namespace="v02restrictedns",
        event="checkpoint",
        items=[
            checkpoint_item(
                entry_payload(
                    "V02LEAK restricted secret claim V02RESTRICTEDTOKEN",
                    title="V02LEAK restricted",
                )
            )
        ],
    )["items"][0]
    secret = env.ok(
        writer,
        "capture_checkpoint",
        namespace="v02secretns",
        event="checkpoint",
        items=[
            checkpoint_item(
                entry_payload(
                    "V02LEAK private secret claim V02SECRETTOKEN",
                    title="V02LEAK secret",
                )
            )
        ],
    )["items"][0]
    personal = env.service.memory_add(
        kind="observation",
        namespace="personal",
        text="V02LEAK personal claim V02PERSONALTOKEN",
        title="V02LEAK personal",
    )
    personal_entry_id = personal.entry.entry_id
    personal_revision_id = personal.entry.revision_id

    forbidden_tokens = (
        "V02LEAK",
        "V02RESTRICTEDTOKEN",
        "V02SECRETTOKEN",
        "V02PERSONALTOKEN",
        restricted["entry_id"],
        restricted["revision_id"],
        secret["entry_id"],
        secret["revision_id"],
        personal_entry_id,
        personal_revision_id,
        "v02restrictedns",
        "v02secretns",
    )

    context_envelope = env.call(
        reader,
        "get_context",
        task="V02LEAK V02RESTRICTEDTOKEN V02SECRETTOKEN V02PERSONALTOKEN",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    context = unwrap(context_envelope)
    assert context["results"] == []
    assert "v02restrictedns" not in context.get("namespaces", [])
    assert "v02secretns" not in context.get("namespaces", [])
    assert "personal" not in context.get("namespaces", [])
    assert_no_tokens(json.dumps(context_envelope, ensure_ascii=False), *forbidden_tokens)

    search_envelope = env.call(
        reader,
        "search_compact",
        query="V02LEAK V02SECRETTOKEN V02RESTRICTEDTOKEN V02PERSONALTOKEN",
        mode="exploratory",
        max_results=5,
        max_bytes=2400,
    )
    search = unwrap(search_envelope)
    assert search["results"] == []
    assert_no_tokens(json.dumps(search_envelope, ensure_ascii=False), *forbidden_tokens)

    changes_envelope = env.call(reader, "changes_since", watermark=before["watermark"])
    changes = unwrap(changes_envelope)
    assert changes["events"] == []
    assert_no_tokens(json.dumps(changes_envelope, ensure_ascii=False), *forbidden_tokens)

    for entry_id, revision_id in (
        (restricted["entry_id"], restricted["revision_id"]),
        (secret["entry_id"], secret["revision_id"]),
        (personal_entry_id, personal_revision_id),
    ):
        detail_envelope = env.call(reader, "get_entry", entry_id=entry_id, revision_id=revision_id)
        error = assert_error(detail_envelope, "NOT_FOUND", "FORBIDDEN")
        assert_no_tokens(json.dumps(detail_envelope, ensure_ascii=False), *forbidden_tokens)
        assert error["code"] in {"NOT_FOUND", "FORBIDDEN"}

    related_envelope = env.call(
        reader,
        "find_related",
        namespace="shared",
        claim="V02LEAK V02SECRETTOKEN lookalike",
        max_results=5,
    )
    related = unwrap(related_envelope)
    assert related["hints"] == []
    assert_no_tokens(json.dumps(related_envelope, ensure_ascii=False), *forbidden_tokens)


def test_V03_correction_visible_alongside_publication_and_pointer_moves_once(
    lexical_env: AcceptanceEnv,
) -> None:
    env = lexical_env
    author = env.client(label="author")
    reader = env.client(label="reader")
    created = env.capture(
        author,
        event="checkpoint",
        items=[
            checkpoint_item(
                entry_payload(
                    "V03PROBE published base value is green",
                    title="V03PROBE base finding",
                    conditions="gcc-15",
                    scope={"repository": "alpaka", "backend": "cuda"},
                )
            )
        ],
    )["items"][0]
    entry_id = created["entry_id"]
    r1 = created["revision_id"]
    published = env.publish(entry_id, r1, evidence_class="source_checked")
    assert published["published"] is True
    assert published["lifecycle"] == "published"
    assert env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)) == r1

    proposal = env.capture(
        author,
        event="user_correction",
        idempotency_key="correction-73",
        items=[
            checkpoint_item(
                entry_payload(
                    "V03PROBE correction: published base value is red",
                    title="V03PROBE base finding",
                    conditions="gcc-15",
                    scope={"repository": "alpaka", "backend": "cuda"},
                    provenance=[{"to_revision_id": r1, "relation": "supersedes"}],
                ),
                entry_id=entry_id,
                expected_revision=r1,
            )
        ],
    )["items"][0]
    r2 = proposal.get("revision_id") or proposal.get("pending_revision_id")
    assert r2
    assert r2 != r1
    assert proposal["action"] in {"created", "proposed"}
    assert env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)) == r1
    assert env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (r2,)) == "candidate"

    immediate = env.ok(
        reader,
        "get_context",
        task="V03PROBE base correction",
        scope={"repository": "alpaka", "backend": "cuda"},
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    by_revision = {item["revision_id"]: item for item in immediate["results"]}
    assert r1 in by_revision and r2 in by_revision, immediate
    assert by_revision[r1]["lifecycle"] == "published"
    assert by_revision[r2]["lifecycle"] == "candidate"
    assert by_revision[r2]["evidence_class"] == "unverified"
    r1_text = json.dumps(by_revision[r1], ensure_ascii=False).lower()
    assert by_revision[r1].get("pending_correction") is True or any(
        word in r1_text for word in ("pending", "correction", "conflict", "supersed")
    ), by_revision[r1]

    verified = env.ok(
        reader,
        "get_context",
        task="V03PROBE base correction",
        scope={"repository": "alpaka", "backend": "cuda"},
        mode="verified",
        format="compact",
        max_bytes=2000,
    )
    verified_ids = {item["revision_id"] for item in verified["results"]}
    assert r1 in verified_ids
    assert r2 not in verified_ids
    warning_text = json.dumps(verified, ensure_ascii=False).lower()
    assert any(word in warning_text for word in ("pending", "correction", "conflict", "supersed"))

    mentor = env.make_mentor()
    approved = env.publish(entry_id, r2, mentor=mentor, evidence_class="source_checked")
    assert approved["published"] is True
    assert approved["lifecycle"] == "published"
    assert env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)) == r2
    assert env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (r1,)) == "superseded"
    published_events = env.count("change_events", "revision_id = ? AND action = 'published'", (r2,))
    assert published_events == 1


def test_V04_simultaneous_replacements_cas_and_no_lost_update(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    author_a = env.client(label="author-a")
    author_b = env.client(label="author-b")
    base = env.published_entry(
        "V04BASE published finding",
        title="V04BASE finding",
        scope={"repository": "alpaka", "backend": "cuda"},
    )
    entry_id = base["entry_id"]
    r1 = base["revision_id"]

    def propose(author: Any, claim: str) -> dict[str, Any]:
        return env.capture(
            author,
            event="checkpoint",
            items=[
                checkpoint_item(
                    entry_payload(
                        claim,
                        title="V04BASE finding",
                        scope={"repository": "alpaka", "backend": "cuda"},
                        provenance=[{"to_revision_id": r1, "relation": "supersedes"}],
                    ),
                    entry_id=entry_id,
                    expected_revision=r1,
                )
            ],
        )["items"][0]

    alt_a = propose(author_a, "V04BASE replacement alpha")
    alt_b = propose(author_b, "V04BASE replacement beta")
    r2a = alt_a.get("revision_id") or alt_a.get("pending_revision_id")
    r2b = alt_b.get("revision_id") or alt_b.get("pending_revision_id")
    assert r2a and r2b
    assert r2a != r2b
    assert env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)) == r1

    mentor_a = env.make_mentor(label="mentor-a")
    mentor_b = env.make_mentor(label="mentor-b")
    job_a = env.ok(mentor_a, "review_next")
    job_b = env.ok(mentor_b, "review_next")
    assert job_a.get("available") is True and job_b.get("available") is True
    assert job_a["job"]["revision_id"] != job_b["job"]["revision_id"]
    assert {job_a["job"]["revision_id"], job_b["job"]["revision_id"]} == {r2a, r2b}

    winner_job = job_a["job"]
    loser_job = job_b["job"]
    winner_revision = winner_job["revision_id"]
    loser_revision = loser_job["revision_id"]
    first = unwrap(
        env.call(
            mentor_a,
            "submit_review",
            entry_id=entry_id,
            revision_id=winner_revision,
            result="supports",
            method="source inspection",
            evidence="checked current accepted base",
            job_id=winner_job["job_id"],
            lease_id=winner_job["lease_id"],
            evidence_class="source_checked",
        )
    )
    assert first["published"] is True
    assert (
        env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,))
        == winner_revision
    )

    loser_envelope = env.call(
        mentor_b,
        "submit_review",
        entry_id=entry_id,
        revision_id=loser_revision,
        result="supports",
        method="source inspection",
        evidence="checked stale base",
        job_id=loser_job["job_id"],
        lease_id=loser_job["lease_id"],
        evidence_class="source_checked",
    )
    if loser_envelope.get("ok") is True:
        assert loser_envelope["data"].get("published") is False
    else:
        assert_error(loser_envelope, "REVISION_CONFLICT", "CONFLICT", "REVIEW_INELIGIBLE")

    assert (
        env.scalar("SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,))
        == winner_revision
    )
    assert (
        env.scalar("SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (winner_revision,))
        == "published"
    )
    loser_lifecycle = env.scalar(
        "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (loser_revision,)
    )
    assert loser_lifecycle in {"candidate", "disputed"}
    published_count = env.scalar(
        "SELECT COUNT(*) FROM entry_revisions WHERE entry_id = ? AND lifecycle = 'published'",
        (entry_id,),
    )
    assert published_count == 1

    stale_before = env.count("entry_revisions")
    stale_proposal = env.call(
        author_a,
        "capture_checkpoint",
        namespace="shared",
        event="checkpoint",
        items=[
            checkpoint_item(
                entry_payload(
                    "V04BASE stale replacement gamma",
                    title="V04BASE finding",
                    provenance=[{"to_revision_id": r1, "relation": "supersedes"}],
                ),
                entry_id=entry_id,
                expected_revision=r1,
            )
        ],
    )
    assert_error(stale_proposal, "REVISION_CONFLICT", "CONFLICT")
    assert env.count("entry_revisions") == stale_before


def test_V05_rollback_leaves_no_partial_visibility_or_rows(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    writer = env.client(label="A")
    reader = env.client(label="B")
    reader_session = env.session(reader)
    before_context = env.ok(
        reader,
        "get_context",
        task="V05ROLLBACK",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    evidence = env.ok(writer, "upload_evidence", text="V05 staged evidence body")
    tables = [
        "entries",
        "entry_revisions",
        "entry_fts",
        "discovery",
        "change_events",
        "review_jobs",
    ]
    before_counts = {table: env.count(table) for table in tables}
    before_evidence_bindings = env.scalar(
        "SELECT COUNT(*) FROM evidence_objects WHERE revision_id IS NOT NULL"
    )

    reached = threading.Event()
    release = threading.Event()
    hook_seen: list[Any] = []

    def hook(conn: sqlite3.Connection, event: Any) -> None:
        hook_seen.append(event)
        reached.set()
        assert release.wait(10.0), "V05 test did not release the write hook"
        raise RuntimeError("acceptance rollback")

    env.service.knowledge.register_write_hook(hook)
    result: dict[str, Any] = {}

    def write() -> None:
        result["envelope"] = env.call(
            writer,
            "capture_checkpoint",
            namespace="shared",
            event="experiment_completed",
            idempotency_key="v05-key",
            items=[
                checkpoint_item(
                    entry_payload(
                        "V05ROLLBACK uncommitted claim V05TOKEN",
                        title="V05ROLLBACK pending",
                        evidence=[{"evidence_id": evidence["evidence_id"]}],
                    )
                )
            ],
        )

    thread = threading.Thread(target=write, daemon=True)
    thread.start()
    try:
        assert reached.wait(10.0), "write hook was not reached before commit"
        # Read from B's pre-authenticated session and a read-only SQLite snapshot
        # while the writer transaction is still uncommitted.
        legacy = env.service.search(reader_session, "V05ROLLBACK")
        assert all("V05TOKEN" not in result.claim for result in legacy.results)
        legacy_context = env.service.get_context(reader_session, "V05ROLLBACK", None)
        assert all("V05TOKEN" not in result.claim for result in legacy_context.results)
        raw = sqlite3.connect(f"file:{env.config.storage.database}?mode=ro", uri=True)
        try:
            for table in tables:
                count = raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                assert int(count) == before_counts[table], (table, count, before_counts[table])
            assert (
                raw.execute("SELECT COUNT(*) FROM entry_fts WHERE claim LIKE '%V05TOKEN%'").fetchone()[0] == 0
            )
            assert (
                raw.execute("SELECT COUNT(*) FROM discovery WHERE claim_norm LIKE '%v05token%'").fetchone()[0]
                == 0
            )
        finally:
            raw.close()
        assert before_context.get("watermark")
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert hook_seen, "registered write hook was never invoked"
    assert result.get("envelope", {}).get("ok") is False, result
    assert_error(result["envelope"])

    after = env.ok(
        reader,
        "get_context",
        task="V05ROLLBACK V05TOKEN",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    assert after["results"] == []
    assert "V05TOKEN" not in json.dumps(after, ensure_ascii=False)
    compact = env.ok(reader, "search_compact", query="V05TOKEN")
    assert compact["results"] == []
    changes = env.ok(reader, "changes_since", watermark=before_context["watermark"])
    assert all("V05TOKEN" not in str(event.get("claim", "")) for event in changes["events"])

    after_counts = {table: env.count(table) for table in tables}
    assert after_counts == before_counts
    assert (
        env.scalar("SELECT COUNT(*) FROM evidence_objects WHERE revision_id IS NOT NULL")
        == before_evidence_bindings
    )
    assert "V05TOKEN" not in env.all_db_text()


def test_V06_idempotent_retry_and_changed_payload_conflict(lexical_env: AcceptanceEnv) -> None:
    env = lexical_env
    client = env.client(label="A")
    request = {
        "namespace": "shared",
        "event": "checkpoint",
        "idempotency_key": "V06-IDEMPOTENCY-KEY",
        "items": [
            checkpoint_item(
                entry_payload(
                    "V06IDEMPOTENT saved exactly once V06TOKEN",
                    title="V06IDEMPOTENT finding",
                )
            )
        ],
    }
    tables = [
        "entries",
        "entry_revisions",
        "entry_fts",
        "discovery",
        "change_events",
        "review_jobs",
        "idempotency_records",
    ]
    first = env.ok(client, "capture_checkpoint", **request)
    entry_id = first["items"][0]["entry_id"]
    revision_id = first["items"][0]["revision_id"]
    assert first["items"][0]["action"] == "created"
    counts = {table: env.count(table) for table in tables}
    quota_used = env.scalar("SELECT COUNT(*) FROM entry_revisions WHERE lifecycle = 'candidate'")

    replay = env.ok(client, "capture_checkpoint", **request)
    assert replay["items"][0]["entry_id"] == entry_id
    assert replay["items"][0]["revision_id"] == revision_id
    assert replay.get("idempotent") is True
    assert {table: env.count(table) for table in tables} == counts
    assert env.scalar("SELECT COUNT(*) FROM entry_revisions WHERE lifecycle = 'candidate'") == quota_used

    changed = json.loads(json.dumps(request))
    changed["items"][0]["entry"]["claim"] = "V06IDEMPOTENT changed payload V06CHANGED"
    error = assert_error(env.call(client, "capture_checkpoint", **changed), "CONFLICT")
    assert error["code"] == "CONFLICT"
    assert {table: env.count(table) for table in tables} == counts
    assert (
        env.scalar("SELECT claim FROM entry_revisions WHERE revision_id = ?", (revision_id,))
        == "V06IDEMPOTENT saved exactly once V06TOKEN"
    )


def test_V07_changes_feed_paging_interleaved_event_and_cursor_restart(
    lexical_env: AcceptanceEnv,
) -> None:
    env = lexical_env
    writer = env.client(label="A")
    reader = env.client(label="B")
    baseline = env.ok(
        reader,
        "get_context",
        task="V07PAGE",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    start_watermark = baseline["watermark"]
    page_claims = {index: f"V07PAGE{index} " + ("pagination detail " * 24) for index in range(1, 10)}
    for batch_start in (1, 4, 7):
        items = [
            checkpoint_item(
                entry_payload(
                    page_claims[index],
                    title=f"V07PAGE{index} finding",
                    conditions=f"page-{index}",
                )
            )
            for index in range(batch_start, batch_start + 3)
        ]
        env.capture(writer, event="checkpoint", items=items)

    first = env.ok(
        reader,
        "changes_since",
        watermark=start_watermark,
        max_bytes=1200,
    )
    assert first["events"], first
    assert first["more"] is True, first
    assert len(first["events"]) < 9
    assert first.get("watermark")
    cursor = first["watermark"]
    seen_revisions: set[str] = {
        str(event["revision_id"]) for event in first["events"] if event.get("revision_id")
    }

    # Insert one more authorized event while the reader is mid-pagination.
    extra = env.capture(
        writer,
        event="checkpoint",
        items=[
            checkpoint_item(
                entry_payload(
                    "V07PAGE10 " + ("interleaved detail " * 20),
                    title="V07PAGE10 finding",
                )
            )
        ],
    )["items"][0]
    extra_revision = extra["revision_id"]
    pages = 1
    more = bool(first["more"])
    while more:
        assert pages < 20, "changes_since pagination did not terminate"
        page = env.ok(reader, "changes_since", watermark=cursor, max_bytes=1200)
        assert page["events"], page
        seen_revisions.update(
            str(event["revision_id"]) for event in page["events"] if event.get("revision_id")
        )
        next_cursor = page["watermark"]
        assert next_cursor != cursor, "changes_since watermark did not advance"
        cursor = next_cursor
        more = bool(page.get("more"))
        pages += 1
    assert extra_revision in seen_revisions
    assert len(seen_revisions) >= 10
    for index in range(1, 11):
        token = f"V07PAGE{index}"
        assert token in env.all_db_text()

    # Tampered or foreign cursor forces safe resync.
    env.error(
        reader,
        "changes_since",
        "CURSOR_RESTART",
        watermark="not-a-valid-watermark",
    )

    # Revoking the principal invalidates the old cursor and session.
    env.service.revoke(reader.agent_id)
    env.error(reader, "changes_since", "SESSION_EXPIRED", "AUTH_REQUIRED", watermark=cursor)
    fresh = env.client(label="B-fresh")
    env.error(fresh, "changes_since", "CURSOR_RESTART", watermark=cursor)


def test_V07_expired_cursor_forces_safe_resync(tmp_path: Path) -> None:
    env = build_acceptance_env(
        tmp_path,
        lane="lexical",
        limits={"watermark_ttl_s": 60, "change_event_retention_s": 120},
        identity={"session_idle_timeout": 3600, "session_absolute_lifetime": 7200},
    )
    try:
        writer = env.client(label="A")
        reader = env.client(label="B")
        baseline = env.ok(
            reader,
            "get_context",
            task="V07EXPIRY",
            mode="immediate",
            format="compact",
            max_bytes=2000,
        )
        env.capture(
            writer,
            event="checkpoint",
            items=[checkpoint_item(entry_payload("V07EXPIRY authorized event", title="V07EXPIRY event"))],
        )
        env.clock.advance(121)
        error = env.error(
            reader,
            "changes_since",
            "CURSOR_RESTART",
            watermark=baseline["watermark"],
        )
        assert error.get("details", {}).get("action") in {None, "refresh_context"}
        refreshed = env.ok(
            reader,
            "get_context",
            task="V07EXPIRY",
            mode="immediate",
            format="compact",
            max_bytes=2000,
        )
        assert refreshed["watermark"] != baseline["watermark"]
    finally:
        env.close()


def test_V08_permission_expiry_blocks_cached_detail_summary_feed_and_idempotency(
    lexical_env: AcceptanceEnv,
) -> None:
    env = lexical_env
    operator = env.client(label="operator")
    writer = env.client(label="writer")
    reader = env.client(label="reader")
    env.service.namespace_create("v08ns", kind="shared")
    env.service.grants_add(operator.agent_id, "v08ns", "operator")
    env.service.grants_add(writer.agent_id, "v08ns", "contributor")
    grant_expiry = env.clock.now + 60
    env.grant(
        reader.agent_id,
        "v08ns",
        "contributor",
        expires_at=datetime.fromtimestamp(grant_expiry, UTC),
    )

    baseline = env.ok(
        reader,
        "get_context",
        task="V08SECRET V08SUMMARY",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    missing = env.call(
        reader,
        "get_context",
        task="V08SECRET V08SUMMARY",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    assert unwrap(missing).get("watermark")

    published = env.ok(
        operator,
        "record",
        namespace="v08ns",
        entry=entry_payload(
            "V08SECRET published finding for permission expiry",
            title="V08SECRET finding",
        ),
    )["entry"]
    entry_id = published["entry_id"]
    revision_id = published["revision_id"]

    # Seed a cached-looking ready summary line bound to the published source.
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO topics (topic_id, namespace, slug, display_name, parent_topic_id, aliases, "
            "generation, created_at, updated_at) VALUES (?, ?, ?, ?, NULL, '[]', 1, ?, ?)",
            (
                "top_v08",
                "v08ns",
                "v08-topic",
                "V08 topic",
                iso_at(env.clock.now),
                iso_at(env.clock.now),
            ),
        )
        conn.execute(
            "INSERT INTO summary_lines (line_id, topic_id, generation, ordinal, statement, scope, "
            "status, created_at, updated_at) VALUES (?, ?, 1, 0, ?, '{}', 'ready', ?, ?)",
            (
                "line_v08",
                "top_v08",
                "V08SUMMARY cached summary statement V08SUMMARYTOKEN",
                iso_at(env.clock.now),
                iso_at(env.clock.now),
            ),
        )
        conn.execute(
            "INSERT INTO summary_sources (line_id, revision_id) VALUES (?, ?)",
            ("line_v08", revision_id),
        )

    feed = env.ok(reader, "changes_since", watermark=baseline["watermark"])
    assert any(event.get("revision_id") == revision_id for event in feed["events"])
    detail = env.ok(reader, "get_entry", entry_id=entry_id, revision_id=revision_id)
    assert detail["revision_id"] == revision_id
    topic = env.ok(reader, "get_topic", namespace="v08ns", slug="v08-topic")
    assert any("V08SUMMARY" in line["statement"] for line in topic["statements"])

    cached_request = {
        "namespace": "v08ns",
        "event": "checkpoint",
        "idempotency_key": "V08-IDEMPOTENCY",
        "items": [
            checkpoint_item(
                entry_payload(
                    "V08SECRET reader checkpoint V08CACHED",
                    title="V08SECRET reader checkpoint",
                )
            )
        ],
    }
    cached_first = env.ok(reader, "capture_checkpoint", **cached_request)
    cached_entry = cached_first["items"][0]["entry_id"]
    cached_revision = cached_first["items"][0]["revision_id"]
    replay = env.ok(reader, "capture_checkpoint", **cached_request)
    assert replay["items"][0]["entry_id"] == cached_entry
    assert replay["items"][0]["revision_id"] == cached_revision

    env.clock.advance(61)
    forbidden = (
        "V08SECRET",
        "V08SUMMARY",
        "V08CACHED",
        entry_id,
        revision_id,
        cached_entry,
        cached_revision,
    )

    detail_after = env.call(reader, "get_entry", entry_id=entry_id, revision_id=revision_id)
    assert_error(detail_after, "FORBIDDEN", "NOT_FOUND")
    assert_no_tokens(json.dumps(detail_after, ensure_ascii=False), *forbidden)

    topic_after = env.call(reader, "get_topic", namespace="v08ns", slug="v08-topic")
    assert_error(topic_after, "FORBIDDEN", "NOT_FOUND")
    assert_no_tokens(json.dumps(topic_after, ensure_ascii=False), *forbidden)

    context_after = unwrap(
        env.call(
            reader,
            "get_context",
            task="V08SECRET V08SUMMARY",
            mode="immediate",
            format="compact",
            max_bytes=2000,
        )
    )
    assert all(item["revision_id"] not in {revision_id, cached_revision} for item in context_after["results"])
    assert "v08ns" not in context_after.get("namespaces", [])
    assert_no_tokens(json.dumps(context_after, ensure_ascii=False), *forbidden)

    search_after = unwrap(env.call(reader, "search_compact", query="V08SECRET"))
    assert search_after["results"] == []
    assert_no_tokens(json.dumps(search_after, ensure_ascii=False), *forbidden)

    feed_after_envelope = env.call(reader, "changes_since", watermark=feed["watermark"])
    if feed_after_envelope.get("ok") is True:
        feed_after = feed_after_envelope["data"]
        assert any(event.get("revision_id") == revision_id for event in feed_after.get("events", [])) is False
        assert_no_tokens(json.dumps(feed_after_envelope, ensure_ascii=False), *forbidden)
    else:
        assert_error(feed_after_envelope, "CURSOR_RESTART")
        assert_no_tokens(json.dumps(feed_after_envelope, ensure_ascii=False), *forbidden)

    replay_after = env.call(reader, "capture_checkpoint", **cached_request)
    assert_error(replay_after, "FORBIDDEN", "NOT_FOUND")
    assert_no_tokens(json.dumps(replay_after, ensure_ascii=False), *forbidden)


def test_V08_revoked_session_cannot_use_cached_cursor_or_idempotency(
    lexical_env: AcceptanceEnv,
) -> None:
    env = lexical_env
    writer = env.client(label="writer")
    reader = env.client(label="reader")
    baseline = env.ok(
        reader,
        "get_context",
        task="V08REVOKE",
        mode="immediate",
        format="compact",
        max_bytes=2000,
    )
    created = env.capture(
        writer,
        event="checkpoint",
        items=[checkpoint_item(entry_payload("V08REVOKE shared claim", title="V08REVOKE finding"))],
    )["items"][0]
    cached_request = {
        "namespace": "shared",
        "event": "checkpoint",
        "idempotency_key": "V08-REVOKED-KEY",
        "items": [checkpoint_item(entry_payload("V08REVOKE idempotent write", title="V08REVOKE cached"))],
    }
    cached_first = env.ok(reader, "capture_checkpoint", **cached_request)
    cached_entry = cached_first["items"][0]["entry_id"]
    cached_revision = cached_first["items"][0]["revision_id"]
    env.ok(reader, "capture_checkpoint", **cached_request)

    env.service.revoke(reader.agent_id)
    forbidden = (
        "V08REVOKE",
        created["entry_id"],
        created["revision_id"],
        cached_entry,
        cached_revision,
    )
    for envelope in (
        env.call(
            reader,
            "get_entry",
            entry_id=created["entry_id"],
            revision_id=created["revision_id"],
        ),
        env.call(reader, "changes_since", watermark=baseline["watermark"]),
        env.call(reader, "capture_checkpoint", **cached_request),
        env.call(
            reader,
            "get_context",
            task="V08REVOKE",
            mode="immediate",
            format="compact",
            max_bytes=2000,
        ),
    ):
        assert_error(envelope, "SESSION_EXPIRED", "AUTH_REQUIRED")
        assert envelope.get("data") is None
        assert_no_tokens(json.dumps(envelope, ensure_ascii=False), *forbidden)

    fresh = env.client(label="fresh")
    env.error(fresh, "changes_since", "CURSOR_RESTART", watermark=baseline["watermark"])
