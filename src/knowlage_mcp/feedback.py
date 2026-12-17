# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Feedback capture, deduplication, and utility accounting (Phase E)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from .config import Config
from .db import Database, iso, parse_iso
from .knowledge import stable_id
from .models import (
    ErrorCode,
    FeedbackCategory,
    Lifecycle,
    RecordFeedbackRequest,
    ServiceError,
    SessionInfo,
)
from .policy import audit, now_from, require_read

EventSink = Callable[[dict[str, Any]], None]

_WHITESPACE = re.compile(r"\s+")


class FeedbackResult(BaseModel):
    """Response for ``record_feedback`` with effective-vote accounting."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    feedback_id: str
    revision_id: str
    category: FeedbackCategory
    effective: bool = True
    idempotent: bool = False


@dataclass(frozen=True)
class UtilityBreakdown:
    """Family-deduplicated utility counts for one revision."""

    essential: int = 0
    helpful: int = 0
    irrelevant: int = 0
    misleading: int = 0
    outdated: int = 0
    contradicted: int = 0
    total_effective: int = 0
    utility: float = 0.5

    def to_dict(self) -> dict[str, Any]:
        return {
            "essential": self.essential,
            "helpful": self.helpful,
            "irrelevant": self.irrelevant,
            "misleading": self.misleading,
            "outdated": self.outdated,
            "contradicted": self.contradicted,
            "total_effective": self.total_effective,
            "utility": self.utility,
        }


def _normalize_task(value: str | None) -> str:
    if not value:
        return ""
    return _WHITESPACE.sub(" ", value.strip().lower())


def task_binding_for_session(conn: sqlite3.Connection, session: Any) -> tuple[str, str]:
    """Derive the server-bound root and task binding for feedback.

    Feedback requires a non-empty registered task association; callers never
    supply one. Raises ``INVALID_ARGUMENT`` when the agent has no task.
    """
    agent_id = str(getattr(session, "agent_id", ""))
    root_id = str(getattr(session, "root_agent_id", "") or agent_id)
    row = conn.execute("SELECT task FROM agents WHERE agent_id = ?", (root_id,)).fetchone()
    if row is None:
        row = conn.execute("SELECT task FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
    task_value = _normalize_task(str(row["task"]) if row is not None and row["task"] else None)
    if not task_value:
        raise ServiceError(
            ErrorCode.INVALID_ARGUMENT,
            "feedback requires a registered task association",
        )
    binding_material = f"{root_id}\n{task_value}"
    return root_id, hashlib.sha256(binding_material.encode("utf-8")).hexdigest()


def utility_counts(
    conn: sqlite3.Connection, revision_ids: Sequence[str] | Iterable[str]
) -> dict[str, UtilityBreakdown]:
    """Return family-deduplicated utility counts for each requested revision.

    One effective vote per ``(root_agent_id, revision_id)`` is counted using the
    earliest ``created_at`` and deterministic ``feedback_id`` tie-break.
    Estimated time savings never enter the utility score.
    """
    requested = list(dict.fromkeys(str(revision_id) for revision_id in revision_ids))
    if not requested:
        return {}
    placeholders = ",".join("?" for _ in requested)
    rows = conn.execute(
        f"SELECT feedback_id, revision_id, root_id, category, created_at "
        f"FROM feedback WHERE revision_id IN ({placeholders}) "
        f"ORDER BY created_at ASC, feedback_id ASC",
        tuple(requested),
    ).fetchall()
    counted: set[tuple[str, str]] = set()
    buckets: dict[str, dict[str, int]] = {
        revision_id: {
            "essential": 0,
            "helpful": 0,
            "irrelevant": 0,
            "misleading": 0,
            "outdated": 0,
            "contradicted": 0,
        }
        for revision_id in requested
    }
    for row in rows:
        revision_id = str(row["revision_id"])
        root_id = str(row["root_id"])
        key = (root_id, revision_id)
        if key in counted:
            continue
        counted.add(key)
        category = str(row["category"])
        if category in buckets[revision_id]:
            buckets[revision_id][category] += 1
    result: dict[str, UtilityBreakdown] = {}
    for revision_id in requested:
        counts = buckets[revision_id]
        total = sum(counts.values())
        helpful = counts["helpful"] + counts["essential"]
        result[revision_id] = UtilityBreakdown(
            essential=counts["essential"],
            helpful=counts["helpful"],
            irrelevant=counts["irrelevant"],
            misleading=counts["misleading"],
            outdated=counts["outdated"],
            contradicted=counts["contradicted"],
            total_effective=total,
            utility=(helpful + 2.0) / (total + 4.0),
        )
    return result


def feedback_priority_counts(conn: sqlite3.Connection, revision_id: str) -> tuple[int, int]:
    """Return ``(harmful_roots, helpful_roots)`` for review prioritisation.

    Roots are deduplicated per feedback category family so repeated votes from
    one family cannot inflate a revision's priority.
    """
    harmful = conn.execute(
        "SELECT COUNT(DISTINCT root_id) AS n FROM feedback "
        "WHERE revision_id = ? AND category IN ('misleading', 'contradicted')",
        (revision_id,),
    ).fetchone()
    helpful = conn.execute(
        "SELECT COUNT(DISTINCT root_id) AS n FROM feedback "
        "WHERE revision_id = ? AND category IN ('helpful', 'essential')",
        (revision_id,),
    ).fetchone()
    return (
        int(harmful["n"]) if harmful is not None else 0,
        int(helpful["n"]) if helpful is not None else 0,
    )


class FeedbackManager:
    """Record effective feedback votes and expose utility accounting."""

    def __init__(
        self,
        config: Config,
        db: Database,
        knowledge: Any = None,
        clock: Callable[[], float] | None = None,
        event_sink: EventSink | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.knowledge = knowledge
        self._clock = clock or time.time
        self._events = event_sink

    def _now(self) -> datetime:
        return now_from(self._clock)

    def _emit(self, event: dict[str, Any]) -> None:
        if self._events is not None:
            self._events(event)

    def _audit(
        self,
        conn: sqlite3.Connection,
        *,
        actor: str | None,
        action: str,
        object_type: str | None = None,
        object_id: str | None = None,
        details: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> None:
        self._emit(
            audit(
                conn,
                at or self._now(),
                actor_agent_id=actor,
                action=action,
                object_type=object_type,
                object_id=object_id,
                details=details,
            )
        )

    @staticmethod
    def _request_hash(request: RecordFeedbackRequest) -> str:
        material = json.dumps(
            request.model_dump(mode="json", exclude={"idempotency_key"}),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _idempotent_lookup(
        conn: sqlite3.Connection, *, key: str, scope: str, request_hash: str
    ) -> FeedbackResult | None:
        row = conn.execute(
            "SELECT scope, response, request_hash, invalidated_at FROM idempotency_records WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        if row["invalidated_at"] is not None:
            raise ServiceError(
                ErrorCode.CONFLICT, "idempotency record was invalidated and cannot be replayed"
            )
        if str(row["scope"]) != scope:
            raise ServiceError(
                ErrorCode.CONFLICT, "idempotency key was already used for a different operation"
            )
        stored_hash = row["request_hash"]
        if stored_hash is None:
            raise ServiceError(
                ErrorCode.CONFLICT,
                "idempotency record is not bound to a payload",
            )
        if str(stored_hash) != request_hash:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency key was reused with a different payload")
        try:
            decoded = json.loads(str(row["response"]))
        except (TypeError, ValueError) as exc:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not replayable") from exc
        if not isinstance(decoded, dict) or not decoded:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not replayable")
        return FeedbackResult.model_validate(decoded)

    def record_feedback(self, session: SessionInfo, request: RecordFeedbackRequest) -> FeedbackResult:
        at = self._now()
        request_hash = self._request_hash(request)
        with self.db.transaction() as conn:
            revision = conn.execute(
                "SELECT r.revision_id, r.lifecycle, r.valid_until, e.namespace "
                "FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id "
                "WHERE r.revision_id = ?",
                (request.revision_id,),
            ).fetchone()
            if revision is None:
                raise ServiceError(
                    ErrorCode.NOT_FOUND,
                    "revision not found",
                    details={"revision_id": request.revision_id},
                )
            namespace = str(revision["namespace"])
            require_read(conn, session.agent_id, namespace, at)
            if Lifecycle(str(revision["lifecycle"])) == Lifecycle.ARCHIVED:
                raise ServiceError(
                    ErrorCode.NOT_FOUND,
                    "revision is not visible",
                    details={"revision_id": request.revision_id},
                )
            valid_until = revision["valid_until"]
            if valid_until is not None and parse_iso(str(valid_until)) <= at:
                raise ServiceError(
                    ErrorCode.NOT_FOUND,
                    "revision is no longer valid",
                    details={"revision_id": request.revision_id},
                )
            scope_key = f"record_feedback:{session.agent_id}:{namespace}:{request.revision_id}"
            if request.idempotency_key:
                cached = self._idempotent_lookup(
                    conn,
                    key=request.idempotency_key,
                    scope=scope_key,
                    request_hash=request_hash,
                )
                if cached is not None:
                    return cached.model_copy(update={"idempotent": True})
            root_id, task_binding = task_binding_for_session(conn, session)
            existing = conn.execute(
                "SELECT * FROM feedback WHERE root_id = ? AND task_binding = ? AND revision_id = ?",
                (root_id, task_binding, request.revision_id),
            ).fetchone()
            if existing is not None:
                result = FeedbackResult(
                    feedback_id=str(existing["feedback_id"]),
                    revision_id=request.revision_id,
                    category=FeedbackCategory(str(existing["category"])),
                    effective=False,
                    idempotent=False,
                )
            else:
                feedback_id = stable_id("fbk", request.revision_id, root_id, task_binding, length=32)
                conn.execute(
                    """
                    INSERT INTO feedback
                        (feedback_id, revision_id, namespace, task_binding, root_id, category,
                         reason, estimated_time_saved_minutes, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        feedback_id,
                        request.revision_id,
                        namespace,
                        task_binding,
                        root_id,
                        request.feedback.value,
                        request.reason,
                        request.estimated_time_saved_minutes,
                        iso(at),
                        iso(at),
                    ),
                )
                self._audit(
                    conn,
                    actor=str(session.agent_id),
                    action="feedback.record",
                    object_type="revision",
                    object_id=request.revision_id,
                    details={
                        "namespace": namespace,
                        "category": request.feedback.value,
                        "reason": request.reason,
                    },
                    at=at,
                )
                result = FeedbackResult(
                    feedback_id=feedback_id,
                    revision_id=request.revision_id,
                    category=request.feedback,
                    effective=True,
                    idempotent=False,
                )
            if request.idempotency_key:
                payload = json.dumps(result.model_dump(mode="json"), sort_keys=True)
                conn.execute(
                    "INSERT INTO idempotency_records "
                    "(key, scope, response, created_at, request_hash, operation, namespace, principal) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        request.idempotency_key,
                        scope_key,
                        payload,
                        iso(at),
                        request_hash,
                        "record_feedback",
                        namespace,
                        f"{session.agent_id}:{session.root_agent_id}",
                    ),
                )
            return result

    def utility_counts(self, revision_ids: Sequence[str] | Iterable[str]) -> dict[str, UtilityBreakdown]:
        conn = self.db.connect()
        return utility_counts(conn, revision_ids)

    def feedback_priority_counts(self, revision_id: str) -> tuple[int, int]:
        return feedback_priority_counts(self.db.connect(), revision_id)


__all__ = [
    "FeedbackManager",
    "FeedbackResult",
    "UtilityBreakdown",
    "feedback_priority_counts",
    "task_binding_for_session",
    "utility_counts",
]
