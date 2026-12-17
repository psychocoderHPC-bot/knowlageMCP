# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Namespace-local topics, scoped summaries, rebuild CAS, and consolidation."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field

from .config import Config
from .db import Database, get_metadata, iso, parse_iso, set_metadata
from .knowledge import (
    build_applicability,
    canonical_scope,
    content_hash,
    enqueue_outbox,
    semantic_hash,
    set_topic_parent,
    stable_id,
)
from .models import (
    TOKEN_ESTIMATE_METHOD,
    EntryPayload,
    ErrorCode,
    EvidenceClass,
    Kind,
    Lifecycle,
    ProvenanceRef,
    Scope,
    ScopeMode,
    ServiceError,
    SessionInfo,
    UtcDatetime,
)
from .policy import (
    applicability_from_stored,
    audit,
    can_mentor,
    is_own_family,
    match_applicability,
    now_from,
    readable_namespaces,
    require_namespace,
    require_read,
)

EventSink = Callable[[dict[str, Any]], None]

_MAX_SLUG_BYTES = 128
_MAX_STATEMENT_BYTES = 512
_MAX_ALIASES = 32
_UNSET = object()
#: Summary proposals live in a dedicated high generation band so they can
#: never collide with served generations or with each other.
_PROPOSAL_GENERATION_BASE = 1_000_000_000

_EVIDENCE_RANK = {
    EvidenceClass.UNVERIFIED: 0,
    EvidenceClass.SOURCE_CHECKED: 1,
    EvidenceClass.REPRODUCED: 2,
    EvidenceClass.OPERATOR_CONFIRMED: 3,
}

_CONDITION_DIMENSION_RE = re.compile(
    r"\b(repository|project|version|commit|compiler|backend|host)\b\s*[:=]?\s*([A-Za-z0-9._:/+-]+)",
    re.IGNORECASE,
)
_SLUG_SEGMENT_RE = re.compile(r"[^a-z0-9-]+")


class SummaryStatus(StrEnum):
    READY = "ready"
    STALE = "stale"
    BLOCKED = "blocked"


class ConsolidationOperation(StrEnum):
    SUMMARIZE = "summarize"
    DUPLICATE = "duplicate"
    CORRECTION = "correction"
    SPECIALIZATION = "specialization"
    GENERALIZATION = "generalization"


_CONSOLIDATION_RELATIONS: dict[ConsolidationOperation, str] = {
    ConsolidationOperation.SUMMARIZE: "derives",
    ConsolidationOperation.DUPLICATE: "duplicate_of",
    ConsolidationOperation.CORRECTION: "corrects",
    ConsolidationOperation.SPECIALIZATION: "specializes",
    ConsolidationOperation.GENERALIZATION: "generalizes",
}

_LIFECYCLE_READ_ORDER = {
    Lifecycle.PUBLISHED: 0,
    Lifecycle.DISPUTED: 1,
    Lifecycle.CANDIDATE: 2,
    Lifecycle.SUPERSEDED: 3,
    Lifecycle.ARCHIVED: 4,
}


class GetTopicRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    namespace: str = Field(min_length=1)
    slug: str = Field(min_length=1)
    scope: Scope = Field(default_factory=Scope)
    max_bytes: int | None = Field(default=None, ge=1)

    @staticmethod
    def _strip(value: str) -> str:
        return value.strip()

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)
        if not self.namespace.strip() or not self.slug.strip():
            raise ValueError("namespace and slug must not be blank")


class SummaryLineView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    line_id: str
    statement: str
    scope: Scope = Field(default_factory=Scope)
    status: SummaryStatus = SummaryStatus.READY
    revision_ids: tuple[str, ...] = ()
    lifecycle_warnings: tuple[str, ...] = ()
    last_verified_at: UtcDatetime | None = None
    review_after: UtcDatetime | None = None
    valid_until: UtcDatetime | None = None
    evidence_class: EvidenceClass = EvidenceClass.UNVERIFIED
    conditions: str | None = None


class TopicView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    topic_id: str
    namespace: str
    slug: str
    display_name: str
    aliases: tuple[str, ...] = ()
    statements: tuple[SummaryLineView, ...] = ()
    generation: int = 0
    truncated: bool = False
    approx_bytes: int = 0
    estimated_tokens: int = 0
    token_estimate_method: str = TOKEN_ESTIMATE_METHOD
    warnings: tuple[str, ...] = ()


class ReviewConsolidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: ConsolidationOperation
    namespace: str = Field(min_length=1)
    source_revision_ids: tuple[str, ...] = Field(min_length=1, max_length=50)
    scope: Scope = Field(default_factory=Scope)
    proposed_claim: str | None = None
    proposed_summary_lines: tuple[str, ...] = ()
    rationale: str = Field(min_length=1)
    idempotency_key: str | None = Field(default=None, max_length=256)

    @staticmethod
    def _clean_namespace(value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("namespace must not be blank")
        return cleaned

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)
        if not self.namespace.strip() or not self.rationale.strip():
            raise ValueError("namespace and rationale must not be blank")


class ConsolidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str
    entry_id: str | None = None
    revision_id: str | None = None
    job_id: str | None = None
    state: str


@dataclass(frozen=True)
class SummaryLineDraft:
    statement: str
    scope: Scope
    conditions: str | None
    revision_ids: tuple[str, ...]
    weakest_evidence_class: EvidenceClass
    lifetime_until: datetime | None
    review_after: datetime | None
    last_verified_at: datetime | None


def _json_list(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed]


def _row_scope(value: str | None) -> Scope:
    if not value:
        return Scope()
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return Scope()
    if not isinstance(parsed, dict):
        return Scope()
    try:
        return Scope.model_validate(parsed)
    except Exception:
        return Scope()


def _weakest_evidence(classes: Sequence[EvidenceClass]) -> EvidenceClass:
    if not classes:
        return EvidenceClass.UNVERIFIED
    return min(classes, key=lambda item: _EVIDENCE_RANK.get(item, 0))


def _topic_generation_key(topic_id: str) -> str:
    return f"topic_generation:{topic_id}"


def _current_generation(conn: sqlite3.Connection, topic_id: str) -> int:
    row = conn.execute("SELECT generation FROM topics WHERE topic_id = ?", (topic_id,)).fetchone()
    if row is not None and row["generation"] is not None:
        return int(row["generation"])
    stored = get_metadata(conn, _topic_generation_key(topic_id))
    if stored is not None:
        try:
            return int(stored)
        except ValueError:
            pass
    summary_row = conn.execute(
        "SELECT COALESCE(MAX(generation), 0) AS generation FROM summary_lines "
        "WHERE topic_id = ? AND status IN ('current', 'ready')",
        (topic_id,),
    ).fetchone()
    return int(summary_row["generation"]) if summary_row is not None else 0


def _bump_and_invalidate(
    conn: sqlite3.Connection,
    topic_id: str,
    namespace: str,
    at: datetime,
    *,
    reason: str,
    block: bool = False,
) -> int:
    current = _current_generation(conn, topic_id)
    new_generation = current + 1
    set_metadata(conn, _topic_generation_key(topic_id), str(new_generation))
    status = "invalidated" if block else "stale"
    conn.execute(
        "UPDATE summary_lines SET status = ?, updated_at = ? "
        "WHERE topic_id = ? AND status IN ('current', 'ready', 'stale')",
        (status, iso(at), topic_id),
    )
    conn.execute(
        "UPDATE topics SET generation = ?, updated_at = ? WHERE topic_id = ?",
        (new_generation, iso(at), topic_id),
    )
    enqueue_outbox(
        conn,
        operation="topic.rebuild",
        generation_id=f"{topic_id}:{new_generation}",
        at=at,
        payload={
            "topic_id": topic_id,
            "namespace": namespace,
            "expected_generation": new_generation,
            "reason": reason,
        },
    )
    return new_generation


def invalidate_for_revisions(
    conn: sqlite3.Connection,
    revision_ids: Sequence[str] | Iterable[str],
    at: datetime,
    *,
    reason: str = "change",
    block: bool = False,
) -> int:
    """Invalidate cached summary generations derived from changed revisions.

    Runs inside the caller's canonical transaction, marks existing lines stale
    (or invalidated), bumps the logical topic generation, and enqueues an
    idempotent rebuild job. Returns the number of affected topics.
    """
    unique = [str(revision_id) for revision_id in dict.fromkeys(revision_ids)]
    if not unique:
        return 0
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'topics'").fetchone()
    if exists is None:
        return 0
    placeholders = ",".join("?" for _ in unique)
    topic_rows = conn.execute(
        f"""
        SELECT DISTINCT topic_id FROM (
            SELECT topic_id FROM revision_topics WHERE revision_id IN ({placeholders})
            UNION
            SELECT l.topic_id FROM summary_lines l
            JOIN summary_sources s ON s.line_id = l.line_id
            WHERE s.revision_id IN ({placeholders})
        )
        """,
        (*unique, *unique),
    ).fetchall()
    touched = 0
    for row in topic_rows:
        topic_id = str(row["topic_id"])
        topic = conn.execute("SELECT namespace FROM topics WHERE topic_id = ?", (topic_id,)).fetchone()
        if topic is None:
            continue
        _bump_and_invalidate(
            conn,
            topic_id,
            str(topic["namespace"]),
            at,
            reason=reason,
            block=block,
        )
        touched += 1
    return touched


def build_summary_lines(
    conn: sqlite3.Connection,
    topic_id: str,
    namespace: str,
    at: datetime,
) -> tuple[SummaryLineDraft, ...]:
    """Build short complete statements from published, non-stale sources."""
    rows = conn.execute(
        """
        SELECT r.revision_id, r.claim, r.conditions, r.scope, r.evidence_class,
               r.valid_from, r.valid_until, r.last_verified_at, r.lifecycle, p.review_after
        FROM revision_topics rt
        JOIN entry_revisions r ON r.revision_id = rt.revision_id
        JOIN entries e ON e.entry_id = r.entry_id
        LEFT JOIN revision_policy p ON p.revision_id = r.revision_id
        WHERE rt.topic_id = ?
          AND e.namespace = ?
          AND r.lifecycle = 'published'
        ORDER BY r.created_at, r.revision_id
        """,
        (topic_id, namespace),
    ).fetchall()
    drafts: list[SummaryLineDraft] = []
    for row in rows:
        valid_from = parse_iso(str(row["valid_from"])) if row["valid_from"] else None
        if valid_from is not None and valid_from > at:
            continue
        valid_until = parse_iso(str(row["valid_until"])) if row["valid_until"] else None
        if valid_until is not None and valid_until <= at:
            continue
        review_after = parse_iso(str(row["review_after"])) if row["review_after"] else None
        if review_after is not None and review_after <= at:
            # A past soft review date blocks a confident summary line until
            # the underlying knowledge is revalidated.
            continue
        evidence = EvidenceClass(str(row["evidence_class"]))
        scope = _row_scope(str(row["scope"]))
        statement = str(row["claim"]).strip()
        if not statement:
            continue
        drafts.append(
            SummaryLineDraft(
                statement=statement,
                scope=scope,
                conditions=row["conditions"],
                revision_ids=(str(row["revision_id"]),),
                weakest_evidence_class=evidence,
                lifetime_until=valid_until,
                review_after=review_after,
                last_verified_at=(
                    parse_iso(str(row["last_verified_at"])) if row["last_verified_at"] else None
                ),
            )
        )
    return tuple(drafts)


class TopicManager:
    """Namespace-local topic graph and rebuildable, source-checked summaries."""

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

    # -- slug and topic graph -------------------------------------------
    def normalize_slug(self, namespace: str, name: str) -> str:
        """Normalize a namespace-local topic slug or alias."""
        raw = name.strip()
        if not raw or "\\" in raw:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid topic slug")
        parts = raw.split("/")
        normalized_parts: list[str] = []
        for part in parts:
            segment = part.strip().lower().replace("_", "-")
            segment = _SLUG_SEGMENT_RE.sub("-", segment)
            segment = re.sub(r"-+", "-", segment).strip("-")
            if not segment or segment in {".", ".."}:
                raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid topic slug")
            normalized_parts.append(segment)
        slug = "/".join(normalized_parts)
        if len(slug.encode("utf-8")) > _MAX_SLUG_BYTES:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "topic slug exceeds 128 bytes")
        return slug

    @staticmethod
    def _aliases_for_row(row: sqlite3.Row) -> list[str]:
        aliases = _json_list(row["aliases"])
        if not aliases:
            return []
        return aliases

    def resolve(self, conn: sqlite3.Connection, namespace: str, ref: str) -> str | None:
        """Resolve a namespace-local slug or alias without cross-namespace lookup."""
        wanted = ref.strip()
        if not wanted:
            return None
        candidates = [wanted]
        try:
            normalized = self.normalize_slug(namespace, wanted)
        except ServiceError:
            normalized = ""
        if normalized and normalized not in candidates:
            candidates.append(normalized)
        rows = conn.execute(
            "SELECT topic_id, slug, aliases FROM topics WHERE namespace = ?", (namespace,)
        ).fetchall()
        for row in rows:
            slug = str(row["slug"])
            aliases = self._aliases_for_row(row)
            for candidate in candidates:
                if candidate == slug:
                    return str(row["topic_id"])
                if candidate in aliases:
                    return str(row["topic_id"])
                for alias in aliases:
                    try:
                        if self.normalize_slug(namespace, alias) == candidate:
                            return str(row["topic_id"])
                    except ServiceError:
                        continue
        return None

    @staticmethod
    def _check_alias_conflicts(
        conn: sqlite3.Connection,
        namespace: str,
        slug: str,
        aliases: Sequence[str],
        *,
        topic_id: str | None = None,
    ) -> None:
        rows = conn.execute(
            "SELECT topic_id, slug, aliases FROM topics WHERE namespace = ?", (namespace,)
        ).fetchall()
        for row in rows:
            other_id = str(row["topic_id"])
            if topic_id is not None and other_id == topic_id:
                continue
            other_slug = str(row["slug"])
            other_aliases = _json_list(row["aliases"])
            if topic_id is None and slug == other_slug:
                raise ServiceError(ErrorCode.CONFLICT, "topic slug already exists in namespace")
            if topic_id is None and slug in other_aliases:
                raise ServiceError(ErrorCode.CONFLICT, "topic slug conflicts with an existing alias")
            for alias in aliases:
                if alias == other_slug or alias in other_aliases:
                    raise ServiceError(ErrorCode.CONFLICT, "topic alias is already used in this namespace")

    def _ensure_topic(
        self,
        conn: sqlite3.Connection,
        namespace: str,
        slug: str,
        at: datetime,
        *,
        display_name: str | None = None,
        parent_id: str | None = None,
        aliases: Sequence[str] = (),
    ) -> str:
        require_namespace(conn, namespace)
        normalized_aliases = []
        for alias in aliases:
            cleaned = self.normalize_slug(namespace, alias)
            if cleaned and cleaned != slug and cleaned not in normalized_aliases:
                normalized_aliases.append(cleaned)
        if len(normalized_aliases) > _MAX_ALIASES:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "too many topic aliases")
        existing = conn.execute(
            "SELECT topic_id, parent_id, parent_topic_id, aliases FROM topics "
            "WHERE namespace = ? AND slug = ?",
            (namespace, slug),
        ).fetchone()
        if existing is not None:
            topic_id = str(existing["topic_id"])
            current_aliases = _json_list(existing["aliases"])
            merged = list(current_aliases)
            new_aliases = []
            for alias in normalized_aliases:
                if alias not in merged:
                    merged.append(alias)
                    new_aliases.append(alias)
            self._check_alias_conflicts(conn, namespace, slug, new_aliases, topic_id=topic_id)
            conn.execute(
                "UPDATE topics SET display_name = COALESCE(?, display_name), aliases = ?, "
                "updated_at = ? WHERE topic_id = ?",
                (
                    display_name.strip() if display_name else None,
                    json.dumps(merged),
                    iso(at),
                    topic_id,
                ),
            )
            if parent_id is not None and parent_id != existing["parent_id"]:
                set_topic_parent(conn, namespace=namespace, topic_id=topic_id, parent_id=parent_id, at=at)
            return topic_id
        self._check_alias_conflicts(conn, namespace, slug, normalized_aliases)
        topic_id = stable_id("top", namespace, slug, length=32)
        try:
            conn.execute(
                "INSERT INTO topics (topic_id, namespace, slug, display_name, parent_id, "
                "parent_topic_id, aliases, generation, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    topic_id,
                    namespace,
                    slug,
                    (display_name or slug).strip(),
                    parent_id,
                    parent_id,
                    json.dumps(normalized_aliases),
                    iso(at),
                    iso(at),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT, "topic parent cycle or namespace mismatch"
            ) from exc
        return topic_id

    def resolve_or_create(self, conn: sqlite3.Connection, namespace: str, ref: str, at: datetime) -> str:
        """Return a stable topic ID, creating the path hierarchy when missing."""
        slug = self.normalize_slug(namespace, ref)
        existing = self.resolve(conn, namespace, ref)
        if existing is not None:
            return existing
        existing = self.resolve(conn, namespace, slug)
        if existing is not None:
            return existing
        parts = slug.split("/")
        parent_id: str | None = None
        if len(parts) > 1:
            parent_slug = "/".join(parts[:-1])
            parent_id = self.resolve(conn, namespace, parent_slug)
            if parent_id is None:
                parent_id = self.resolve_or_create(conn, namespace, parent_slug, at)
        return self._ensure_topic(conn, namespace, slug, at, parent_id=parent_id)

    def add_alias(
        self, conn: sqlite3.Connection, namespace: str, topic_id: str, alias: str, at: datetime
    ) -> tuple[str, ...]:
        topic = conn.execute(
            "SELECT topic_id, slug, aliases FROM topics WHERE topic_id = ? AND namespace = ?",
            (topic_id, namespace),
        ).fetchone()
        if topic is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "topic not found")
        cleaned = self.normalize_slug(namespace, alias)
        if cleaned == str(topic["slug"]):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "topic alias equals its slug")
        current = _json_list(topic["aliases"])
        if cleaned not in current:
            self._check_alias_conflicts(conn, namespace, str(topic["slug"]), [cleaned], topic_id=topic_id)
            current.append(cleaned)
            conn.execute(
                "UPDATE topics SET aliases = ?, updated_at = ? WHERE topic_id = ?",
                (json.dumps(current), iso(at), topic_id),
            )
        return tuple(current)

    def link_revision(
        self,
        conn: sqlite3.Connection,
        namespace: str,
        revision_id: str,
        topic_refs: Sequence[str],
        at: datetime,
    ) -> tuple[str, ...]:
        """Attach namespaced topics to a revision and invalidate affected summaries."""
        revision = conn.execute(
            "SELECT r.lifecycle, e.namespace FROM entry_revisions r "
            "JOIN entries e ON e.entry_id = r.entry_id WHERE r.revision_id = ?",
            (revision_id,),
        ).fetchone()
        if revision is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "revision not found")
        if str(revision["namespace"]) != namespace:
            raise ServiceError(ErrorCode.FORBIDDEN, "topic namespace does not match the revision")
        linked: list[str] = []
        published = Lifecycle(str(revision["lifecycle"])) == Lifecycle.PUBLISHED
        for raw in topic_refs:
            topic_id = self.resolve_or_create(conn, namespace, raw, at)
            changed = conn.execute(
                "INSERT OR IGNORE INTO revision_topics (revision_id, topic_id, assigned_at) VALUES (?, ?, ?)",
                (revision_id, topic_id, iso(at)),
            ).rowcount
            linked.append(topic_id)
            if published and changed:
                _bump_and_invalidate(conn, topic_id, namespace, at, reason="link")
        return tuple(dict.fromkeys(linked))

    def invalidate_event(self, conn: sqlite3.Connection, event: Any, at: datetime | None = None) -> None:
        """T2 write-hook compatible invalidation for change events."""
        when = at or self._now()
        action: str | None = None
        revision_id: str | None = None
        entry_id: str | None = None
        if isinstance(event, Mapping):
            action = str(event.get("action")) if event.get("action") is not None else None
            revision_id = str(event["revision_id"]) if event.get("revision_id") else None
            entry_id = str(event["entry_id"]) if event.get("entry_id") else None
        elif hasattr(event, "action"):
            action = str(event.action)
            rev_attr = getattr(event, "revision_id", None)
            entry_attr = getattr(event, "entry_id", None)
            revision_id = str(rev_attr) if rev_attr else None
            entry_id = str(entry_attr) if entry_attr else None
        if action is None or action == "created":
            return
        revision_ids: list[str] = []
        if revision_id:
            revision_ids.append(revision_id)
        elif entry_id:
            rows = conn.execute(
                "SELECT revision_id FROM entry_revisions WHERE entry_id = ?", (entry_id,)
            ).fetchall()
            revision_ids.extend(str(row["revision_id"]) for row in rows)
        if revision_ids:
            invalidate_for_revisions(
                conn,
                revision_ids,
                when,
                reason=f"event:{action}",
                block=action in {"archived", "removed"},
            )

    # -- summaries -------------------------------------------------------
    def build_summary_lines(
        self, conn: sqlite3.Connection, topic_id: str, namespace: str, at: datetime
    ) -> tuple[SummaryLineDraft, ...]:
        return build_summary_lines(conn, topic_id, namespace, at)

    def rebuild_topic(
        self,
        topic_id: str,
        namespace: str,
        *,
        worker_owner: str,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """Atomically rebuild summary lines for one topic with a generation CAS."""
        if not str(worker_owner).strip():
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "worker_owner is required")
        at = self._now()
        with self.db.transaction() as conn:
            topic = conn.execute(
                "SELECT topic_id, namespace, slug FROM topics WHERE topic_id = ? AND namespace = ?",
                (topic_id, namespace),
            ).fetchone()
            if topic is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "topic not found")
            current = _current_generation(conn, topic_id)
            if expected_generation is not None and expected_generation != current:
                raise ServiceError(
                    ErrorCode.STALE_SNAPSHOT,
                    "topic summary generation changed before rebuild",
                    details={"expected_generation": expected_generation, "current_generation": current},
                )
            drafts = build_summary_lines(conn, topic_id, namespace, at)
            new_generation = current + 1
            conn.execute(
                "UPDATE summary_lines SET status = 'stale', updated_at = ? "
                "WHERE topic_id = ? AND status IN ('current', 'ready', 'stale')",
                (iso(at), topic_id),
            )
            for ordinal, draft in enumerate(drafts):
                line_id = stable_id(
                    "sml",
                    topic_id,
                    str(new_generation),
                    str(ordinal),
                    draft.statement,
                    ",".join(draft.revision_ids),
                    length=32,
                )
                conn.execute(
                    """
                    INSERT INTO summary_lines
                        (line_id, topic_id, namespace, generation, source_generation, statement,
                         ordinal, scope, conditions, weakest_evidence_class, lifetime_until,
                         status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        line_id,
                        topic_id,
                        namespace,
                        new_generation,
                        current,
                        draft.statement,
                        ordinal,
                        canonical_scope(draft.scope),
                        draft.conditions,
                        draft.weakest_evidence_class.value,
                        iso(draft.lifetime_until) if draft.lifetime_until is not None else None,
                        "current",
                        iso(at),
                        iso(at),
                    ),
                )
                for revision_id in draft.revision_ids:
                    conn.execute(
                        "INSERT OR IGNORE INTO summary_sources (line_id, revision_id) VALUES (?, ?)",
                        (line_id, revision_id),
                    )
            set_metadata(conn, _topic_generation_key(topic_id), str(new_generation))
            conn.execute(
                "UPDATE topics SET generation = ?, updated_at = ? WHERE topic_id = ?",
                (new_generation, iso(at), topic_id),
            )
            target_generation = expected_generation if expected_generation is not None else current
            conn.execute(
                "UPDATE outbox SET status = 'done', lease_owner = ?, lease_expires_at = NULL, "
                "updated_at = ? WHERE operation IN ('topic.rebuild', 'summary.rebuild') "
                "AND status != 'done' AND generation_id = ? "
                "AND (lease_owner IS NULL OR lease_owner = ?)",
                (
                    worker_owner,
                    iso(at),
                    f"{topic_id}:{target_generation}",
                    worker_owner,
                ),
            )
            self._audit(
                conn,
                actor=worker_owner,
                action="topic.rebuild",
                object_type="topic",
                object_id=topic_id,
                details={
                    "namespace": namespace,
                    "generation": new_generation,
                    "lines": len(drafts),
                },
                at=at,
            )
            return {
                "topic_id": topic_id,
                "namespace": namespace,
                "slug": str(topic["slug"]),
                "generation": new_generation,
                "lines": len(drafts),
                "worker_owner": str(worker_owner),
                "rebuilt_at": iso(at),
            }

    def _serialize_view(self, view: TopicView) -> bytes:
        return json.dumps(view.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )

    def _fit_view(
        self,
        *,
        topic: sqlite3.Row,
        namespace: str,
        aliases: tuple[str, ...],
        statements: list[SummaryLineView],
        generation: int,
        warnings: list[str],
        max_bytes: int | None,
    ) -> TopicView:
        truncated = False
        current_statements = list(statements)

        def build(
            statement_list: Sequence[SummaryLineView], *warn_values: str, is_truncated: bool
        ) -> TopicView:
            view = TopicView(
                topic_id=str(topic["topic_id"]),
                namespace=namespace,
                slug=str(topic["slug"]),
                display_name=str(topic["display_name"]),
                aliases=aliases,
                statements=tuple(statement_list),
                generation=generation,
                truncated=is_truncated,
                approx_bytes=0,
                estimated_tokens=0,
                token_estimate_method=TOKEN_ESTIMATE_METHOD,
                warnings=tuple(warn_values),
            )
            raw = len(self._serialize_view(view))
            approx = raw
            tokens = math.ceil(approx / 4)
            for _ in range(3):
                view = view.model_copy(update={"approx_bytes": approx, "estimated_tokens": tokens})
                updated = len(self._serialize_view(view))
                if updated == approx:
                    break
                approx = updated
                tokens = math.ceil(approx / 4)
            return view

        warning_values = list(warnings)
        if max_bytes is None:
            return build(current_statements, *warning_values, is_truncated=False)
        minimal = build([], *warning_values, is_truncated=True)
        if len(self._serialize_view(minimal)) > max_bytes:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "max_bytes is too small for the topic view envelope",
                details={"min_bytes": len(self._serialize_view(minimal))},
            )
        view = build(current_statements, *warning_values, is_truncated=False)
        while current_statements and len(self._serialize_view(view)) > max_bytes:
            current_statements = current_statements[:-1]
            truncated = True
            if "topic view truncated" not in warning_values:
                warning_values.append("topic view truncated")
            view = build(current_statements, *warning_values, is_truncated=True)
        if len(self._serialize_view(view)) > max_bytes:
            view = minimal
        if truncated and "topic view truncated" not in view.warnings:
            view = build(current_statements, *warning_values, is_truncated=True)
        return view

    def get_topic(self, session: SessionInfo, request: GetTopicRequest) -> TopicView:
        at = self._now()
        with self.db.read_transaction() as conn:
            namespace = request.namespace.strip()
            require_read(conn, session.agent_id, namespace, at)
            topic_id = self.resolve(conn, namespace, request.slug)
            if topic_id is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "topic not found")
            topic = conn.execute(
                "SELECT topic_id, namespace, slug, display_name, aliases FROM topics "
                "WHERE topic_id = ? AND namespace = ?",
                (topic_id, namespace),
            ).fetchone()
            if topic is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "topic not found")
            generation = _current_generation(conn, topic_id)
            line_rows = conn.execute(
                "SELECT * FROM summary_lines WHERE topic_id = ? AND generation = ? "
                "AND status IN ('current', 'ready') ORDER BY ordinal, line_id",
                (topic_id, generation),
            ).fetchall()
            statements: list[SummaryLineView] = []
            warnings: list[str] = []
            blocked = 0
            for line in line_rows:
                sources = conn.execute(
                    """
                    SELECT r.revision_id, r.conditions, r.scope, r.evidence_class, r.lifecycle,
                           r.valid_from, r.valid_until, r.last_verified_at, e.namespace,
                           p.review_after, p.applicability
                    FROM summary_sources s
                    JOIN entry_revisions r ON r.revision_id = s.revision_id
                    JOIN entries e ON e.entry_id = r.entry_id
                    LEFT JOIN revision_policy p ON p.revision_id = r.revision_id
                    WHERE s.line_id = ?
                    ORDER BY r.revision_id
                    """,
                    (str(line["line_id"]),),
                ).fetchall()
                if not sources:
                    blocked += 1
                    continue
                valid = True
                source_ids: list[str] = []
                evidence_classes: list[EvidenceClass] = []
                verified_values: list[datetime | None] = []
                review_afters: list[datetime] = []
                valid_untils: list[datetime] = []
                conditions_values: list[str] = []
                line_warnings: list[str] = []
                for source in sources:
                    source_ns = str(source["namespace"])
                    if source_ns != namespace:
                        valid = False
                        break
                    if Lifecycle(str(source["lifecycle"])) != Lifecycle.PUBLISHED:
                        valid = False
                        break
                    if source["valid_from"]:
                        start = parse_iso(str(source["valid_from"]))
                        if start > at:
                            valid = False
                            break
                    if source["valid_until"]:
                        expiry = parse_iso(str(source["valid_until"]))
                        if expiry <= at:
                            valid = False
                            break
                        valid_untils.append(expiry)
                    if not request.scope.is_empty():
                        source_scope = _row_scope(str(source["scope"]))
                        line_scope = _row_scope(str(line["scope"]))
                        effective_scope = line_scope if not line_scope.is_empty() else source_scope
                        stored_applicability = source["applicability"]
                        parsed_applicability = applicability_from_stored(stored_applicability)
                        candidate_applicability: Any
                        if (
                            not parsed_applicability.constraints.is_empty()
                            or parsed_applicability.applies_all
                        ):
                            candidate_applicability = stored_applicability or {}
                        elif not effective_scope.is_empty():
                            candidate_applicability = build_applicability(effective_scope, ())
                        else:
                            candidate_applicability = stored_applicability or {}
                        if not match_applicability(candidate_applicability, request.scope).included:
                            valid = False
                            break
                    review_after = parse_iso(str(source["review_after"])) if source["review_after"] else None
                    if review_after is not None:
                        review_afters.append(review_after)
                        if review_after <= at:
                            line_warnings.append("summary source review date passed")
                    verified_values.append(
                        parse_iso(str(source["last_verified_at"])) if source["last_verified_at"] else None
                    )
                    evidence_classes.append(EvidenceClass(str(source["evidence_class"])))
                    source_ids.append(str(source["revision_id"]))
                    if source["conditions"]:
                        conditions_values.append(str(source["conditions"]))
                if not valid:
                    blocked += 1
                    continue
                last_verified: datetime | None
                if any(value is None for value in verified_values):
                    last_verified = None
                elif verified_values:
                    last_verified = min(cast(datetime, value) for value in verified_values)
                else:
                    last_verified = None
                scope = _row_scope(str(line["scope"]))
                if scope.is_empty() and sources:
                    scope = _row_scope(str(sources[0]["scope"]))
                conditions = line["conditions"] or ("; ".join(dict.fromkeys(conditions_values)) or None)
                statements.append(
                    SummaryLineView(
                        line_id=str(line["line_id"]),
                        statement=str(line["statement"]),
                        scope=scope,
                        status=SummaryStatus.READY,
                        revision_ids=tuple(dict.fromkeys(source_ids)),
                        lifecycle_warnings=tuple(dict.fromkeys(line_warnings)),
                        last_verified_at=last_verified,
                        review_after=(min(review_afters) if review_afters else None),
                        valid_until=min(valid_untils) if valid_untils else None,
                        evidence_class=_weakest_evidence(evidence_classes),
                        conditions=conditions,
                    )
                )
            stale_rows = conn.execute(
                "SELECT 1 FROM summary_lines WHERE topic_id = ? AND generation = ? "
                "AND status IN ('stale', 'invalidated', 'draft') LIMIT 1",
                (topic_id, generation),
            ).fetchone()
            if blocked:
                warnings.append("some summary lines are stale or invalidated")
            if not statements and (blocked or stale_rows is not None or generation > 0):
                warnings.append("summary is stale or rebuilding; use direct search")
            aliases = tuple(_json_list(topic["aliases"]))
            return self._fit_view(
                topic=topic,
                namespace=namespace,
                aliases=aliases,
                statements=statements,
                generation=generation,
                warnings=warnings,
                max_bytes=request.max_bytes,
            )

    # -- consolidation ---------------------------------------------------
    @staticmethod
    def _request_hash(request: ReviewConsolidateRequest) -> str:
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
    ) -> ConsolidationResult | None:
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
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not bound to a payload")
        if str(stored_hash) != request_hash:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency key was reused with a different payload")
        try:
            decoded = json.loads(str(row["response"]))
        except (TypeError, ValueError) as exc:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not replayable") from exc
        if not isinstance(decoded, dict) or not decoded:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency record is not replayable")
        return ConsolidationResult.model_validate(decoded)

    def _validate_sources(
        self,
        conn: sqlite3.Connection,
        session: SessionInfo,
        request: ReviewConsolidateRequest,
        at: datetime,
    ) -> list[sqlite3.Row]:
        source_ids = list(dict.fromkeys(request.source_revision_ids))
        if not source_ids:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "at least one source revision is required")
        rows: list[sqlite3.Row] = []
        for source_id in source_ids:
            row = conn.execute(
                """
                SELECT r.revision_id, r.entry_id, r.lifecycle, r.title, r.valid_until,
                       r.author_agent_id, r.author_root_id, r.contributors, e.namespace,
                       p.review_after
                FROM entry_revisions r
                JOIN entries e ON e.entry_id = r.entry_id
                LEFT JOIN revision_policy p ON p.revision_id = r.revision_id
                WHERE r.revision_id = ?
                """,
                (source_id,),
            ).fetchone()
            if row is None:
                raise ServiceError(
                    ErrorCode.INVALID_ARGUMENT,
                    "source revision not found",
                    details={"revision_id": source_id},
                )
            if str(row["namespace"]) != request.namespace.strip():
                raise ServiceError(
                    ErrorCode.INVALID_ARGUMENT,
                    "all consolidation sources must belong to one namespace",
                )
            rows.append(row)
        if request.operation == ConsolidationOperation.SUMMARIZE:
            for row in rows:
                lifecycle = Lifecycle(str(row["lifecycle"]))
                if lifecycle != Lifecycle.PUBLISHED:
                    raise ServiceError(
                        ErrorCode.CONFLICT,
                        "confident summaries require published non-disputed sources",
                    )
                if row["valid_until"] is not None and parse_iso(str(row["valid_until"])) <= at:
                    raise ServiceError(ErrorCode.CONFLICT, "expired sources block a confident summary")
                if row["review_after"] is not None and parse_iso(str(row["review_after"])) <= at:
                    raise ServiceError(ErrorCode.CONFLICT, "stale sources block a confident summary")
        return rows

    def consolidate(self, session: SessionInfo, request: ReviewConsolidateRequest) -> ConsolidationResult:
        """Mentor-only proposal creation. Never publishes its own synthesis."""
        at = self._now()
        request_hash = self._request_hash(request)
        namespace = request.namespace.strip()
        scope_key = f"review_consolidate:{session.agent_id}:{session.root_agent_id}:{namespace}"
        with self.db.transaction() as conn:
            require_namespace(conn, namespace)
            require_read(conn, session.agent_id, namespace, at)
            if not can_mentor(conn, session.agent_id, namespace, at):
                raise ServiceError(ErrorCode.FORBIDDEN, "mentor role is required for consolidation proposals")
            if request.idempotency_key:
                cached = self._idempotent_lookup(
                    conn,
                    key=request.idempotency_key,
                    scope=scope_key,
                    request_hash=request_hash,
                )
                if cached is not None:
                    return cached
            sources = self._validate_sources(conn, session, request, at)
            for source in sources:
                if str(source["author_agent_id"]) == session.agent_id or is_own_family(
                    conn,
                    agent_root_id=session.root_agent_id,
                    author_root_id=str(source["author_root_id"]),
                    contributors=str(source["contributors"] or "[]"),
                ):
                    raise ServiceError(
                        ErrorCode.REVIEW_INELIGIBLE,
                        "mentors cannot consolidate their own or family work",
                    )
            lines = tuple(line.strip() for line in request.proposed_summary_lines if line.strip())
            proposed_claim = request.proposed_claim.strip() if request.proposed_claim else ""
            if not proposed_claim:
                if lines:
                    proposed_claim = " ".join(lines)
                else:
                    raise ServiceError(
                        ErrorCode.INVALID_ARGUMENT,
                        "proposed_claim or proposed_summary_lines is required",
                    )
            relation = _CONSOLIDATION_RELATIONS[request.operation]
            provenance = tuple(
                ProvenanceRef(to_revision_id=str(row["revision_id"]), relation=relation) for row in sources
            )
            rationale = request.rationale.strip()
            limitations = f"consolidation rationale: {rationale[:500]}"
            payload = EntryPayload(
                kind=Kind.OBSERVATION,
                title=f"Consolidation {request.operation.value} proposal",
                claim=proposed_claim,
                limitations=limitations,
                tags=("consolidation", request.operation.value),
                scope=request.scope,
                source_role="agent_interpretation",
                provenance=provenance,
            )
            knowledge = self.knowledge
            if knowledge is None:
                raise ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "knowledge manager unavailable")
            knowledge._validate_payload(payload)
            digest = content_hash(namespace, payload.kind, payload.title, payload.claim, payload.scope)
            applicability = build_applicability(payload.scope, payload.applies_all)
            semantic = semantic_hash(
                namespace,
                payload.kind,
                payload.title,
                payload.claim,
                payload.scope,
                conditions=payload.conditions,
                expected_result=payload.expected_result,
                limitations=payload.limitations,
                applicability=applicability,
                valid_from=payload.valid_from,
                valid_until=payload.valid_until,
            )
            entry_id = stable_id("ent", namespace, semantic, iso(at))
            conn.execute(
                "INSERT INTO entries (entry_id, namespace, created_at, created_by_agent_id, "
                "current_revision_id) VALUES (?, ?, ?, ?, NULL)",
                (entry_id, namespace, iso(at), session.agent_id),
            )
            revision_id = knowledge._insert_revision(
                conn,
                entry_id=entry_id,
                prev_revision_id=None,
                namespace=namespace,
                payload=payload,
                author_agent_id=session.agent_id,
                author_root_id=session.root_agent_id,
                lifecycle=Lifecycle.CANDIDATE,
                evidence_class=EvidenceClass.UNVERIFIED,
                last_verified_at=None,
                digest=digest,
                at=at,
                applies_all=(),
                importance=3,
                scope_mode=ScopeMode.EXACT,
                readable_namespaces=readable_namespaces(conn, session.agent_id, at),
            )
            conn.execute(
                "UPDATE entries SET current_revision_id = ? WHERE entry_id = ?",
                (revision_id, entry_id),
            )
            knowledge._enqueue_review(conn, entry_id, revision_id, at)
            job_row = conn.execute(
                "SELECT job_id FROM review_jobs WHERE revision_id = ? ORDER BY created_at DESC LIMIT 1",
                (revision_id,),
            ).fetchone()
            job_id = str(job_row["job_id"]) if job_row is not None else None
            if request.operation == ConsolidationOperation.SUMMARIZE and lines:
                source_ids = [str(row["revision_id"]) for row in sources]
                placeholders = ",".join("?" for _ in source_ids)
                topic_rows = conn.execute(
                    f"SELECT DISTINCT topic_id FROM revision_topics "
                    f"WHERE revision_id IN ({placeholders}) ORDER BY topic_id",
                    tuple(source_ids),
                ).fetchall()
                if topic_rows:
                    topic_id = str(topic_rows[0]["topic_id"])
                    current_generation = _current_generation(conn, topic_id)
                    max_row = conn.execute(
                        "SELECT COALESCE(MAX(generation), 0) AS max_generation "
                        "FROM summary_lines WHERE topic_id = ?",
                        (topic_id,),
                    ).fetchone()
                    max_generation = int(max_row["max_generation"]) if max_row is not None else 0
                    proposal_generation = max(
                        _PROPOSAL_GENERATION_BASE,
                        max_generation + 1,
                        current_generation + 1,
                    )
                    try:
                        for ordinal, line in enumerate(lines):
                            line_id = stable_id("smlp", revision_id, topic_id, str(ordinal), length=32)
                            conn.execute(
                                """
                                INSERT INTO summary_lines
                                    (line_id, topic_id, namespace, generation, source_generation,
                                     statement, ordinal, scope, conditions, weakest_evidence_class,
                                     lifetime_until, status, created_at, updated_at)
                                VALUES (?, ?, ?, ?, 0, ?, ?, ?, NULL, NULL, NULL, 'draft', ?, ?)
                                """,
                                (
                                    line_id,
                                    topic_id,
                                    namespace,
                                    proposal_generation,
                                    line[:_MAX_STATEMENT_BYTES],
                                    ordinal,
                                    canonical_scope(request.scope),
                                    iso(at),
                                    iso(at),
                                ),
                            )
                            for source_id in source_ids:
                                conn.execute(
                                    "INSERT OR IGNORE INTO summary_sources (line_id, revision_id) "
                                    "VALUES (?, ?)",
                                    (line_id, source_id),
                                )
                    except sqlite3.IntegrityError as exc:
                        raise ServiceError(
                            ErrorCode.CONFLICT,
                            "summary proposal generation collided with existing lines",
                        ) from exc
            self._audit(
                conn,
                actor=session.agent_id,
                action="review.consolidate",
                object_type="review_proposal",
                object_id=revision_id,
                details={
                    "operation": request.operation.value,
                    "namespace": namespace,
                    "source_revision_ids": [str(row["revision_id"]) for row in sources],
                    "rationale": rationale[:512],
                    "entry_id": entry_id,
                    "revision_id": revision_id,
                },
                at=at,
            )
            result = ConsolidationResult(
                proposal_id=revision_id,
                entry_id=entry_id,
                revision_id=revision_id,
                job_id=job_id,
                state="candidate",
            )
            if request.idempotency_key:
                payload_json = json.dumps(result.model_dump(mode="json"), sort_keys=True)
                conn.execute(
                    "INSERT INTO idempotency_records "
                    "(key, scope, response, created_at, request_hash, operation, namespace, principal) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        request.idempotency_key,
                        scope_key,
                        payload_json,
                        iso(at),
                        request_hash,
                        "review_consolidate",
                        namespace,
                        f"{session.agent_id}:{session.root_agent_id}",
                    ),
                )
            return result


__all__ = [
    "ConsolidationOperation",
    "ConsolidationResult",
    "GetTopicRequest",
    "ReviewConsolidateRequest",
    "SummaryLineDraft",
    "SummaryLineView",
    "SummaryStatus",
    "TopicManager",
    "TopicView",
    "build_summary_lines",
    "invalidate_for_revisions",
]
