# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Review queue leases, mentor publication, peer evidence, and disputes."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any, cast

from .config import Config
from .db import Database, iso, parse_iso
from .knowledge import append_change_event, invalidate_summaries_for_revisions, stable_id
from .models import (
    ChangeAction,
    ErrorCode,
    EvidenceClass,
    Kind,
    Lifecycle,
    NamespaceRole,
    ReviewFilters,
    ReviewJob,
    ReviewResult,
    Scope,
    ServiceError,
    SessionInfo,
    SubmitReviewRequest,
    SubmitReviewResult,
)
from .policy import (
    ROLE_RANK,
    audit,
    can_mentor,
    effective_grants,
    is_own_family,
    now_from,
    require_read,
    require_review,
    role_rank,
)

EventSink = Callable[[dict[str, Any]], None]

_WEAK_EVIDENCE = {EvidenceClass.UNVERIFIED, EvidenceClass.SOURCE_CHECKED}
_HARMFUL_FEEDBACK = ("misleading", "contradicted")
_CONSOLIDATION_RELATIONS = {"corrects", "duplicate_of", "generalizes", "specializes"}
_REVIEWABLE_LIFECYCLES = ("candidate", "disputed")
_MAX_USAGE_COUNT = 1000
_CONDITION_DIMENSION_RE = re.compile(
    r"\b(repository|project|version|commit|compiler|backend|host)\b\s*[:=]?\s*([A-Za-z0-9._:/+-]+)",
    re.IGNORECASE,
)
_REVISION_ID_RE = re.compile(r"rev_[0-9a-fA-F]{8,64}")

_SCOPE_FIELDS = ("repository", "project", "version", "commit", "compiler", "backend", "host")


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


def _row_tags(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item) for item in parsed)


def _normalize_text(value: str) -> str:
    return " ".join(value.split()).casefold()


def _environment_map(scope: Scope, conditions: str | None) -> dict[str, str]:
    env: dict[str, str] = {}
    for field in _SCOPE_FIELDS:
        value = getattr(scope, field)
        if value:
            env[field] = str(value).strip().casefold()
    if conditions:
        for match in _CONDITION_DIMENSION_RE.finditer(conditions):
            dimension = match.group(1).lower()
            value = match.group(2).strip().strip(",;.").casefold()
            if value and value not in {"is", "and", "or", "on", "with"}:
                env[dimension] = value
    return env


def _conditions_mismatch(
    scope: Scope, revision_conditions: str | None, review_conditions: str | None
) -> bool:
    if not review_conditions:
        return False
    stored = _environment_map(scope, revision_conditions)
    reviewed = _environment_map(Scope(), review_conditions)
    return any(dimension in stored and stored[dimension] != value for dimension, value in reviewed.items())


def _has_environment_context(request: SubmitReviewRequest) -> bool:
    if (request.conditions or "").strip() or (request.limitations or "").strip():
        return True
    combined = f"{request.method} {request.evidence or ''}".casefold()
    keywords = (
        "rerun",
        "reproduc",
        "matching",
        "environment",
        "compiler",
        "backend",
        "host",
        "gpu",
        "cuda",
        "hip",
        "build",
        "compile",
        "ran ",
        "run ",
        "test",
    )
    return any(keyword in combined for keyword in keywords)


def _request_hash(request: SubmitReviewRequest) -> str:
    material = json.dumps(
        request.model_dump(mode="json", exclude={"idempotency_key"}),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class ReviewManager:
    """Lease-based review queue and the only path that publishes a revision."""

    def __init__(
        self,
        config: Config,
        db: Database,
        *,
        clock: Callable[[], float],
        event_sink: EventSink | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self._clock = clock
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

    # -- queue -----------------------------------------------------------
    def _contradiction_count(self, conn: sqlite3.Connection, revision_id: str) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM provenance_edges WHERE relation = 'contradicts' "
            "AND (from_revision_id = ? OR to_revision_id = ?)",
            (revision_id, revision_id),
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    def _usage_count(self, conn: sqlite3.Connection, revision_id: str) -> int:
        """Bounded, root-family-deduplicated usage separate from evidence."""
        outcomes = conn.execute(
            """
            SELECT COUNT(*) AS n FROM (
                SELECT DISTINCT COALESCE(a.root_agent_id, t.agent_id) AS root_id
                FROM task_outcomes t
                LEFT JOIN agents a ON a.agent_id = t.agent_id
                WHERE EXISTS (
                    SELECT 1 FROM json_each(t.revision_ids) WHERE value = ?
                )
            )
            """,
            (revision_id,),
        ).fetchone()
        helpful = conn.execute(
            "SELECT COUNT(DISTINCT root_id) AS n FROM feedback "
            "WHERE revision_id = ? AND category IN ('helpful', 'essential')",
            (revision_id,),
        ).fetchone()
        total = int(outcomes["n"] if outcomes is not None else 0) + int(
            helpful["n"] if helpful is not None else 0
        )
        return min(total, _MAX_USAGE_COUNT)

    def _harmful_feedback_count(self, conn: sqlite3.Connection, revision_id: str) -> int:
        row = conn.execute(
            "SELECT COUNT(DISTINCT root_id) AS n FROM feedback "
            "WHERE revision_id = ? AND category IN ('misleading', 'contradicted')",
            (revision_id,),
        ).fetchone()
        return min(int(row["n"]) if row is not None else 0, _MAX_USAGE_COUNT)

    def _already_inconclusive(self, conn: sqlite3.Connection, agent_id: str, revision_id: str) -> bool:
        """Whether this agent already returned ``inconclusive`` for the revision."""
        row = conn.execute(
            "SELECT 1 FROM reviews WHERE reviewer_agent_id = ? AND revision_id = ? AND result = ? LIMIT 1",
            (agent_id, revision_id, ReviewResult.INCONCLUSIVE.value),
        ).fetchone()
        return row is not None

    def _has_consolidation_lineage(self, conn: sqlite3.Connection, revision_id: str) -> bool:
        rows = conn.execute(
            "SELECT relation FROM provenance_edges WHERE from_revision_id = ?",
            (revision_id,),
        ).fetchall()
        return any(str(row["relation"]) in _CONSOLIDATION_RELATIONS for row in rows)

    def _priority(
        self,
        conn: sqlite3.Connection,
        revision_id: str,
        evidence_class: str,
        age_hours: float,
        at: datetime | None = None,
    ) -> float:
        when = at or self._now()
        row = conn.execute(
            "SELECT r.kind, r.source_role, r.lifecycle, r.conditions, r.scope, "
            "COALESCE(p.importance, 3) AS importance, p.review_after "
            "FROM entry_revisions r LEFT JOIN revision_policy p ON p.revision_id = r.revision_id "
            "WHERE r.revision_id = ?",
            (revision_id,),
        ).fetchone()
        kind = str(row["kind"]) if row is not None else ""
        source_role = str(row["source_role"]) if row is not None else ""
        lifecycle = str(row["lifecycle"]) if row is not None else ""
        importance = int(row["importance"]) if row is not None else 3
        review_after = row["review_after"] if row is not None else None
        contradictions = self._contradiction_count(conn, revision_id)
        if lifecycle == Lifecycle.DISPUTED.value:
            contradictions += 1
        harmful = self._harmful_feedback_count(conn, revision_id)
        usage = self._usage_count(conn, revision_id)
        try:
            strength = EvidenceClass(evidence_class)
        except ValueError:
            strength = EvidenceClass.UNVERIFIED
        durable_user_correction = source_role == "agent_reported_user" or kind in {
            Kind.INSTRUCTION.value,
            Kind.PREFERENCE.value,
        }
        weak_used = strength in _WEAK_EVIDENCE and usage > 0
        expensive = importance >= 4
        stale = bool(review_after is not None and parse_iso(str(review_after)) <= when)
        consolidation = self._has_consolidation_lineage(conn, revision_id)
        if contradictions > 0 or harmful > 0:
            tier = 6
        elif durable_user_correction:
            tier = 5
        elif weak_used:
            tier = 4
        elif expensive:
            tier = 3
        elif stale:
            tier = 2
        elif consolidation:
            tier = 1
        else:
            tier = 0
        age_term = 0.2 * min(max(age_hours, 0.0), 48.0)
        subscore = age_term + min(usage, 100) * 0.01 + min(contradictions, 10) * 0.1 + min(harmful, 10) * 0.1
        return float(tier) * 1000.0 + subscore

    @staticmethod
    def _job_model(row: sqlite3.Row) -> ReviewJob:
        keys = set(row.keys())
        return ReviewJob(
            job_id=str(row["job_id"]),
            entry_id=str(row["entry_id"]),
            revision_id=str(row["revision_id"]),
            state=str(row["state"]),
            priority=float(row["priority"]),
            created_at=parse_iso(str(row["created_at"])),
            attempts=int(row["attempts"]),
            lease_owner=row["lease_owner"],
            lease_id=row["lease_id"],
            lease_expires_at=(parse_iso(str(row["lease_expires_at"])) if row["lease_expires_at"] else None),
            namespace=str(row["namespace"]) if "namespace" in keys else None,
            kind=Kind(str(row["kind"])) if "kind" in keys else None,
            title=str(row["title"]) if "title" in keys else None,
            claim=str(row["claim"]) if "claim" in keys else None,
            scope=_row_scope(str(row["scope"])) if "scope" in keys else Scope(),
        )

    def _select_job(self, conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
        return cast(
            sqlite3.Row | None,
            conn.execute(
                """
            SELECT j.*, e.namespace, r.kind, r.title, r.claim, r.scope, r.tags,
                   r.author_agent_id, r.author_root_id, r.contributors, r.evidence_class,
                   r.lifecycle
            FROM review_jobs j
            JOIN entries e ON e.entry_id = j.entry_id
            JOIN entry_revisions r ON r.revision_id = j.revision_id
            WHERE j.job_id = ?
            """,
                (job_id,),
            ).fetchone(),
        )

    def _required_capabilities(self, conn: sqlite3.Connection, revision_id: str) -> set[str]:
        if not bool(getattr(self.config.review, "capability_routing", False)):
            return set()
        row = conn.execute(
            "SELECT r.tags, r.scope FROM entry_revisions r WHERE r.revision_id = ?",
            (revision_id,),
        ).fetchone()
        if row is None:
            return set()
        capabilities: set[str] = set()
        for tag in _row_tags(row["tags"]):
            if tag.casefold().startswith("requires:"):
                capability = tag.split(":", 1)[1].strip().casefold()
                if capability:
                    capabilities.add(capability)
        scope = _row_scope(str(row["scope"]))
        for dimension in ("backend", "compiler", "host"):
            value = getattr(scope, dimension)
            if value:
                capabilities.add(f"{dimension}:{str(value).strip().casefold()}")
        return capabilities

    def _declared_capabilities(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        namespace: str,
        at: datetime | None = None,
    ) -> set[str]:
        # Capabilities are only trusted while the mentor grant backing them is
        # live. An expired or revoked mentor grant can still leave the agent a
        # plain reviewer role, so checking the grant must not rely on the state
        # recorded on an old enrollment request alone. Scopes come from the
        # current (latest approved) request, so a narrowed re-approval drops
        # capabilities granted by an earlier request.
        when = at or self._now()
        if not can_mentor(conn, agent_id, namespace, when):
            return set()
        live_grant = conn.execute(
            "SELECT created_at FROM grants WHERE agent_id = ? AND namespace = ? "
            "AND role IN ('mentor', 'operator') AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY created_at DESC LIMIT 1",
            (agent_id, namespace, iso(when)),
        ).fetchone()
        if live_grant is None:
            return set()
        row = conn.execute(
            "SELECT scopes, decided_at, created_at FROM mentor_requests "
            "WHERE agent_id = ? AND namespace = ? AND state = 'approved' "
            "ORDER BY COALESCE(decided_at, created_at) DESC, created_at DESC LIMIT 1",
            (agent_id, namespace),
        ).fetchone()
        if row is None:
            return set()
        approved_at = row["decided_at"] or row["created_at"]
        if parse_iso(str(approved_at)) < parse_iso(str(live_grant["created_at"])):
            return set()
        try:
            scopes = json.loads(str(row["scopes"]))
        except (TypeError, ValueError):
            return set()
        if not isinstance(scopes, list):
            return set()
        capabilities: set[str] = set()
        for raw in scopes:
            scope = str(raw).strip().casefold()
            if not scope or scope in {"review", "publish", "operator"}:
                continue
            if ":" in scope:
                prefix, value = scope.split(":", 1)
                if prefix in {"capability", "requires"}:
                    scope = value
            capabilities.add(scope)
        return capabilities

    @staticmethod
    def _capability_satisfied(required: str, declared: set[str]) -> bool:
        if required in declared:
            return True
        if ":" in required:
            # ``backend:cuda`` from a revision scope is satisfied by an
            # unqualified ``cuda`` declared as ``capability:cuda``.
            return required.split(":", 1)[1] in declared
        # ``requires:gcc-15`` is satisfied by a qualified declaration such as
        # ``compiler:gcc-15`` or ``requires:gcc-15`` (normalized to gcc-15).
        return any(":" in capability and capability.split(":", 1)[1] == required for capability in declared)

    def _capability_compatible(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        namespace: str,
        revision_id: str,
        declared: set[str],
    ) -> bool:
        required = self._required_capabilities(conn, revision_id)
        if not required:
            return True
        return all(self._capability_satisfied(token, declared) for token in required)

    def _available_job_rows(self, conn: sqlite3.Connection, at: datetime) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT j.job_id FROM review_jobs j
            JOIN entries e ON e.entry_id = j.entry_id
            JOIN entry_revisions r ON r.revision_id = j.revision_id
            WHERE j.attempts < ?
              AND r.lifecycle IN ('candidate', 'disputed')
              AND (j.state = 'queued'
                   OR (j.state = 'leased'
                       AND (j.lease_expires_at IS NULL OR j.lease_expires_at <= ?)))
            """,
            (self.config.review.max_attempts, iso(at)),
        ).fetchall()

    def _session_items_handled(self, conn: sqlite3.Connection, session: SessionInfo) -> int:
        """Distinct review jobs this session has leased."""
        row = conn.execute(
            "SELECT COUNT(DISTINCT object_id) AS n FROM audit_events "
            "WHERE action = 'review.lease' AND object_type = 'review_job' "
            "AND actor_agent_id = ? AND json_extract(details, '$.session_id') = ?",
            (session.agent_id, session.session_id),
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    def _has_compatible_alternative(
        self,
        conn: sqlite3.Connection,
        session: SessionInfo,
        filters: ReviewFilters,
        eligible_namespaces: set[str],
        at: datetime,
        declared_by_namespace: dict[str, set[str]],
        excluded_job_ids: set[str],
    ) -> bool:
        for candidate in self._available_job_rows(conn, at):
            job_id = str(candidate["job_id"])
            if job_id in excluded_job_ids:
                continue
            job = self._select_job(conn, job_id)
            if job is None:
                continue
            eligible, compatible = self._job_eligibility(
                conn,
                session,
                job,
                filters,
                eligible_namespaces,
                at,
                declared_by_namespace,
            )
            if eligible and compatible:
                return True
        return False

    @staticmethod
    def _job_matches_filters(job: sqlite3.Row, filters: ReviewFilters) -> bool:
        if filters.namespace is not None and str(job["namespace"]) != filters.namespace:
            return False
        if filters.kinds and Kind(str(job["kind"])) not in filters.kinds:
            return False
        if filters.tags and not set(filters.tags).issubset(set(_row_tags(job["tags"]))):
            return False
        if not filters.scope.is_empty():
            scope = _row_scope(job["scope"])
            if not scope.satisfies(filters.scope):
                return False
        return True

    def _job_eligibility(
        self,
        conn: sqlite3.Connection,
        session: SessionInfo,
        job: sqlite3.Row,
        filters: ReviewFilters,
        eligible_namespaces: set[str],
        at: datetime,
        declared_by_namespace: dict[str, set[str]],
    ) -> tuple[bool, bool]:
        """Return (eligible, capability_compatible) for one review job."""
        namespace = str(job["namespace"])
        if namespace not in eligible_namespaces:
            return False, False
        if not self._job_matches_filters(job, filters):
            return False, False
        if str(job["author_agent_id"]) == session.agent_id:
            return False, False
        if is_own_family(
            conn,
            agent_root_id=session.root_agent_id,
            author_root_id=str(job["author_root_id"]),
            contributors=str(job["contributors"] or "[]"),
        ):
            return False, False
        if namespace not in declared_by_namespace:
            declared_by_namespace[namespace] = self._declared_capabilities(
                conn, session.agent_id, namespace, at
            )
        declared = declared_by_namespace[namespace]
        compatible = self._capability_compatible(
            conn,
            session.agent_id,
            namespace,
            str(job["revision_id"]),
            declared,
        )
        return True, compatible

    def _release_owned_lease(
        self,
        conn: sqlite3.Connection,
        *,
        job_id: str,
        session: SessionInfo,
        lease_id: str | None,
        at: datetime,
        reason: str,
    ) -> bool:
        changed = conn.execute(
            "UPDATE review_jobs SET state = 'queued', lease_owner = NULL, lease_id = NULL, "
            "lease_expires_at = NULL WHERE job_id = ? AND state = 'leased' "
            "AND lease_owner = ? AND COALESCE(lease_id, '') = COALESCE(?, '')",
            (job_id, session.session_id, lease_id),
        ).rowcount
        if changed:
            self._audit(
                conn,
                actor=session.agent_id,
                action="review.lease_released",
                object_type="review_job",
                object_id=job_id,
                details={"reason": reason},
                at=at,
            )
        return changed == 1

    def review_next(self, session: SessionInfo, filters: ReviewFilters) -> ReviewJob | None:
        at = self._now()
        lease_seconds = self.config.review.lease_seconds
        with self.db.transaction() as conn:
            grants = effective_grants(conn, session.agent_id, at)
            eligible_namespaces = {
                namespace
                for namespace, role in grants.items()
                if role_rank(role) >= ROLE_RANK[NamespaceRole.REVIEWER]
                and (filters.namespace is None or namespace == filters.namespace)
            }
            if not eligible_namespaces:
                return None
            # Re-open leases that lapsed without a submission before renewal or
            # selection. Expiry never succeeds or consumes an attempt; a job
            # that already hit the attempt limit is parked as exhausted.
            conn.execute(
                "UPDATE review_jobs SET state = CASE WHEN attempts >= ? THEN 'exhausted' ELSE 'queued' END, "
                "lease_owner = NULL, lease_id = NULL, lease_expires_at = NULL "
                "WHERE state = 'leased' AND (lease_expires_at IS NULL OR lease_expires_at <= ?)",
                (self.config.review.max_attempts, iso(at)),
            )
            declared_by_namespace: dict[str, set[str]] = {}
            # Renewing an unexpired lease is idempotent only when that lease
            # still matches this exact request and the reviewer's capability
            # grant. A session holds at most one lease: any owned lease that
            # does not match is requeued before another candidate is selected.
            owned_rows = conn.execute(
                """
                SELECT j.job_id FROM review_jobs j
                JOIN entry_revisions r ON r.revision_id = j.revision_id
                WHERE j.state = 'leased' AND j.lease_owner = ?
                  AND j.lease_expires_at > ? AND j.attempts < ?
                  AND r.lifecycle IN ('candidate', 'disputed')
                ORDER BY j.job_id
                """,
                (session.session_id, iso(at), self.config.review.max_attempts),
            ).fetchall()

            def renew_lease(job: sqlite3.Row, extras: list[sqlite3.Row]) -> ReviewJob:
                for extra in extras:
                    self._release_owned_lease(
                        conn,
                        job_id=str(extra["job_id"]),
                        session=session,
                        lease_id=extra["lease_id"],
                        at=at,
                        reason="review_next request supersedes lease",
                    )
                new_expiry = at + timedelta(seconds=lease_seconds)
                changed = conn.execute(
                    "UPDATE review_jobs SET lease_expires_at = ? WHERE job_id = ? "
                    "AND state = 'leased' AND lease_owner = ? "
                    "AND COALESCE(lease_id, '') = COALESCE(?, '') AND lease_expires_at > ?",
                    (
                        iso(new_expiry),
                        str(job["job_id"]),
                        session.session_id,
                        job["lease_id"] or "",
                        iso(at),
                    ),
                ).rowcount
                if changed != 1:
                    raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "review job is no longer available")
                updated = self._select_job(conn, str(job["job_id"]))
                assert updated is not None
                return self._job_model(updated)

            matching_owned: list[sqlite3.Row] = []
            soft_incompatible_owned: list[sqlite3.Row] = []
            displaced_owned: list[sqlite3.Row] = []
            for owned_row in owned_rows:
                owned_job = self._select_job(conn, str(owned_row["job_id"]))
                if owned_job is None:
                    continue
                eligible, compatible = self._job_eligibility(
                    conn,
                    session,
                    owned_job,
                    filters,
                    eligible_namespaces,
                    at,
                    declared_by_namespace,
                )
                if eligible and compatible:
                    matching_owned.append(owned_job)
                elif eligible:
                    soft_incompatible_owned.append(owned_job)
                else:
                    displaced_owned.append(owned_job)
            if matching_owned:
                return renew_lease(
                    matching_owned[0],
                    [*matching_owned[1:], *soft_incompatible_owned, *displaced_owned],
                )

            budget = int(getattr(self.config.review, "mentor_items_per_session", 0) or 0)

            def budget_exhausted() -> bool:
                return budget > 0 and self._session_items_handled(conn, session) >= budget

            skipped_job_ids: set[str] = set()
            if soft_incompatible_owned:
                if budget_exhausted():
                    # Renewals are free: at the cap no new compatible
                    # alternative can be leased, so keep the held lease rather
                    # than releasing it and returning an empty queue.
                    return renew_lease(
                        soft_incompatible_owned[0],
                        [*soft_incompatible_owned[1:], *displaced_owned],
                    )
                held_ids = {str(job["job_id"]) for job in soft_incompatible_owned}
                has_compatible_alternative = self._has_compatible_alternative(
                    conn,
                    session,
                    filters,
                    eligible_namespaces,
                    at,
                    declared_by_namespace,
                    excluded_job_ids=held_ids,
                )
                if not has_compatible_alternative:
                    # Soft capability routing must not churn the lease of a
                    # lone incompatible item: keep the same lease_id and renew.
                    return renew_lease(
                        soft_incompatible_owned[0],
                        [*soft_incompatible_owned[1:], *displaced_owned],
                    )
                skipped_job_ids = held_ids

            # Requeue non-matching held leases before the budget check so a
            # session at the cap still releases its old lease; selection then
            # either continues within budget or returns an empty queue.
            for displaced in [*soft_incompatible_owned, *displaced_owned]:
                self._release_owned_lease(
                    conn,
                    job_id=str(displaced["job_id"]),
                    session=session,
                    lease_id=displaced["lease_id"],
                    at=at,
                    reason="review_next request supersedes lease",
                )

            if budget_exhausted():
                return None

            rows = self._available_job_rows(conn, at)
            scored: list[tuple[sqlite3.Row, float, bool, int, str]] = []
            for candidate in rows:
                job_id_candidate = str(candidate["job_id"])
                if job_id_candidate in skipped_job_ids:
                    continue
                job = self._select_job(conn, job_id_candidate)
                if job is None:
                    continue
                eligible, compatible = self._job_eligibility(
                    conn,
                    session,
                    job,
                    filters,
                    eligible_namespaces,
                    at,
                    declared_by_namespace,
                )
                if not eligible:
                    continue
                age_hours = max(0.0, (at - parse_iso(str(job["created_at"]))).total_seconds() / 3600.0)
                priority = self._priority(
                    conn, str(job["revision_id"]), str(job["evidence_class"]), age_hours, at
                )
                # Soft preference: a revision this reviewer already called
                # inconclusive sorts behind every other eligible job, but is
                # still leased when it is the only candidate. A hard exclusion
                # would deadlock a single-reviewer deployment before the
                # attempt budget can run out.
                deferred = self._already_inconclusive(conn, session.agent_id, str(job["revision_id"]))
                scored.append(
                    (
                        job,
                        priority,
                        compatible,
                        1 if deferred else 0,
                        job_id_candidate,
                    )
                )
            if not scored:
                return None
            lease_count_row = conn.execute(
                "SELECT COUNT(*) AS n FROM audit_events "
                "WHERE action = 'review.lease' AND object_type = 'review_job'"
            ).fetchone()
            lease_count = int(lease_count_row["n"]) if lease_count_row is not None else 0
            starvation_every = int(getattr(self.config.review, "starvation_every", 10) or 0)
            starvation_due = starvation_every > 0 and (lease_count % starvation_every == starvation_every - 1)
            if starvation_due:
                # Starvation still prefers compatible jobs, then the oldest
                # waiting item; a lone reviewer can still fall back to an
                # incompatible job when no compatible candidate exists.
                scored.sort(
                    key=lambda item: (
                        item[3],
                        0 if item[2] else 1,
                        str(item[0]["created_at"]),
                        item[4],
                    )
                )
            else:
                scored.sort(
                    key=lambda item: (
                        item[3],
                        0 if item[2] else 1,
                        -item[1],
                        str(item[0]["created_at"]),
                        item[4],
                    )
                )
            chosen = scored[0][0]
            chosen_priority = float(scored[0][1])
            job_id = str(chosen["job_id"])
            lease_expires = at + timedelta(seconds=lease_seconds)
            lease_id = stable_id("lse", job_id, session.session_id, iso(at), str(lease_count))
            changed = conn.execute(
                "UPDATE review_jobs SET state = 'leased', lease_owner = ?, lease_id = ?, "
                "lease_expires_at = ?, priority = ? WHERE job_id = ? "
                "AND (state = 'queued' OR (state = 'leased' "
                "AND (lease_expires_at IS NULL OR lease_expires_at <= ?)))",
                (
                    session.session_id,
                    lease_id,
                    iso(lease_expires),
                    chosen_priority,
                    job_id,
                    iso(at),
                ),
            ).rowcount
            if changed != 1:
                raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "review job is no longer available")
            self._audit(
                conn,
                actor=session.agent_id,
                action="review.lease",
                object_type="review_job",
                object_id=job_id,
                details={
                    "revision_id": str(chosen["revision_id"]),
                    "lease_id": lease_id,
                    "session_id": session.session_id,
                    "starvation_reserved": starvation_due,
                },
                at=at,
            )
            leased = self._select_job(conn, job_id)
            assert leased is not None
            return self._job_model(leased)

    # -- submission helpers ---------------------------------------------
    def _fail_attempt(
        self,
        job_id: str,
        *,
        message: str,
        code: ErrorCode,
        actor: str | None,
        requeue: bool = True,
    ) -> None:
        at = self._now()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT attempts FROM review_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is not None:
                attempts = int(row["attempts"]) + 1
                if attempts >= self.config.review.max_attempts:
                    state = "exhausted"
                    conn.execute(
                        "UPDATE review_jobs SET attempts = ?, state = ?, lease_owner = NULL, "
                        "lease_id = NULL, lease_expires_at = NULL WHERE job_id = ?",
                        (attempts, state, job_id),
                    )
                elif requeue:
                    state = "queued"
                    conn.execute(
                        "UPDATE review_jobs SET attempts = ?, state = ?, lease_owner = NULL, "
                        "lease_id = NULL, lease_expires_at = NULL WHERE job_id = ?",
                        (attempts, state, job_id),
                    )
                else:
                    # An owned but expired lease keeps its ownership until the
                    # next review_next reopens it, so repeated stale submits of
                    # the same expired lease stay owned-lease expiry failures.
                    state = "leased"
                    conn.execute(
                        "UPDATE review_jobs SET attempts = ? WHERE job_id = ?",
                        (attempts, job_id),
                    )
                self._audit(
                    conn,
                    actor=actor,
                    action="review.attempt_failed",
                    object_type="review_job",
                    object_id=job_id,
                    details={"attempts": attempts, "state": state},
                    at=at,
                )
        raise ServiceError(code, message)

    def _release_lease(
        self,
        job_id: str,
        *,
        session: SessionInfo,
        lease_id: str | None,
        actor: str | None,
        reason: str,
    ) -> None:
        at = self._now()
        with self.db.transaction() as conn:
            changed = conn.execute(
                "UPDATE review_jobs SET state = 'queued', lease_owner = NULL, lease_id = NULL, "
                "lease_expires_at = NULL WHERE job_id = ? AND state = 'leased' "
                "AND lease_owner = ? AND COALESCE(lease_id, '') = COALESCE(?, '')",
                (job_id, session.session_id, lease_id),
            ).rowcount
            if changed:
                self._audit(
                    conn,
                    actor=actor,
                    action="review.lease_released",
                    object_type="review_job",
                    object_id=job_id,
                    details={"reason": reason},
                    at=at,
                )

    def _idempotent_lookup(self, key: str | None, scope: str, request_hash: str) -> SubmitReviewResult | None:
        if not key:
            return None
        row = (
            self.db.connect()
            .execute(
                "SELECT scope, response, request_hash, invalidated_at FROM idempotency_records WHERE key = ?",
                (key,),
            )
            .fetchone()
        )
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
        return SubmitReviewResult.model_validate(decoded)

    def _copied_same_family(
        self,
        conn: sqlite3.Connection,
        session: SessionInfo,
        revision_id: str,
        evidence: str,
    ) -> bool:
        normalized = _normalize_text(evidence)
        rows = conn.execute(
            "SELECT evidence FROM reviews WHERE revision_id = ? AND reviewer_root_id = ? "
            "AND evidence IS NOT NULL",
            (revision_id, session.root_agent_id),
        ).fetchall()
        return any(_normalize_text(str(row["evidence"])) == normalized for row in rows)

    def _support_evidence_class(
        self,
        conn: sqlite3.Connection,
        session: SessionInfo,
        revision_id: str,
        request: SubmitReviewRequest,
    ) -> EvidenceClass:
        requested = request.evidence_class
        if requested == EvidenceClass.OPERATOR_CONFIRMED:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "mentors cannot assign operator confirmation",
            )
        if self._copied_same_family(conn, session, revision_id, request.evidence or ""):
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "copied reports from the same review family cannot establish independent support",
            )
        if requested == EvidenceClass.REPRODUCED:
            if not _has_environment_context(request):
                raise ServiceError(
                    ErrorCode.INVALID_ARGUMENT,
                    "reproduced support requires conditions or matching environment evidence",
                )
            return EvidenceClass.REPRODUCED
        if requested in {None, EvidenceClass.UNVERIFIED, EvidenceClass.SOURCE_CHECKED}:
            return EvidenceClass.SOURCE_CHECKED
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid review evidence class")

    def _find_canonical_revision(
        self,
        conn: sqlite3.Connection,
        *,
        revision_id: str,
        namespace: str,
        request: SubmitReviewRequest,
    ) -> str | None:
        texts = " ".join(value or "" for value in (request.evidence, request.conditions, request.limitations))
        explicit_ids = set(_REVISION_ID_RE.findall(texts))
        rows = conn.execute(
            "SELECT r.revision_id, r.lifecycle, r.content_hash, r.created_at, e.current_revision_id "
            "FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id "
            "WHERE e.namespace = ? AND r.revision_id != ? "
            "ORDER BY CASE WHEN r.lifecycle = 'published' THEN 0 ELSE 1 END, r.created_at",
            (namespace, revision_id),
        ).fetchall()
        for candidate in explicit_ids:
            for row in rows:
                if str(row["revision_id"]) == candidate:
                    return str(row["revision_id"])
        revision = conn.execute(
            "SELECT content_hash FROM entry_revisions WHERE revision_id = ?", (revision_id,)
        ).fetchone()
        policy = conn.execute(
            "SELECT semantic_hash FROM revision_policy WHERE revision_id = ?", (revision_id,)
        ).fetchone()
        if policy is not None:
            semantic = str(policy["semantic_hash"])
            for row in rows:
                candidate_policy = conn.execute(
                    "SELECT semantic_hash FROM revision_policy WHERE revision_id = ?",
                    (str(row["revision_id"]),),
                ).fetchone()
                if candidate_policy is not None and str(candidate_policy["semantic_hash"]) == semantic:
                    return str(row["revision_id"])
        if revision is not None:
            digest = str(revision["content_hash"])
            for row in rows:
                if str(row["content_hash"]) == digest:
                    return str(row["revision_id"])
        return None

    @staticmethod
    def _ensure_provenance(
        conn: sqlite3.Connection,
        *,
        from_revision_id: str,
        to_revision_id: str,
        relation: str,
        at: datetime,
    ) -> None:
        existing = conn.execute(
            "SELECT 1 FROM provenance_edges WHERE from_revision_id = ? AND to_revision_id = ? "
            "AND relation = ? LIMIT 1",
            (from_revision_id, to_revision_id, relation),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO provenance_edges "
                "(edge_id, from_revision_id, to_revision_id, relation, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    stable_id("prv", from_revision_id, to_revision_id, relation, iso(at)),
                    from_revision_id,
                    to_revision_id,
                    relation,
                    iso(at),
                ),
            )

    @staticmethod
    def _affected_revisions(revision_id: str, previous_current: Any) -> list[str]:
        related = [revision_id]
        if previous_current is not None and str(previous_current) != revision_id:
            related.append(str(previous_current))
        return related

    def _notify_topics(
        self,
        conn: sqlite3.Connection,
        revision_ids: Iterable[str],
        at: datetime,
        reason: str,
    ) -> None:
        ids = [str(revision_id) for revision_id in dict.fromkeys(revision_ids) if revision_id]
        if not ids:
            return
        if (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'topics'").fetchone()
            is None
        ):
            return
        from .topics import invalidate_for_revisions

        invalidate_for_revisions(conn, ids, at, reason=reason)
        invalidate_summaries_for_revisions(conn, ids, at)

    def _reject_revision(
        self,
        conn: sqlite3.Connection,
        *,
        entry_id: str,
        revision_id: str,
        namespace: str,
        at: datetime,
    ) -> Lifecycle:
        """Terminal duplicate/out_of_scope rejection: remove pending discovery."""
        revision = conn.execute(
            "SELECT lifecycle FROM entry_revisions WHERE revision_id = ?", (revision_id,)
        ).fetchone()
        current = conn.execute(
            "SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        lifecycle = Lifecycle(str(revision["lifecycle"])) if revision is not None else Lifecycle.CANDIDATE
        is_current = bool(
            current is not None
            and current["current_revision_id"] is not None
            and str(current["current_revision_id"]) == revision_id
        )
        if lifecycle == Lifecycle.PUBLISHED:
            # Never archive an accepted publication on a terminal review result.
            return lifecycle
        pending = conn.execute(
            "SELECT 1 FROM discovery WHERE revision_id = ? AND slot = 'pending'", (revision_id,)
        ).fetchone()
        if lifecycle not in (Lifecycle.ARCHIVED, Lifecycle.SUPERSEDED):
            conn.execute(
                "UPDATE entry_revisions SET lifecycle = 'archived' WHERE revision_id = ?",
                (revision_id,),
            )
            if pending is not None:
                conn.execute(
                    "DELETE FROM discovery WHERE revision_id = ? AND slot = 'pending'",
                    (revision_id,),
                )
            if is_current:
                conn.execute(
                    "UPDATE entries SET current_revision_id = NULL "
                    "WHERE entry_id = ? AND current_revision_id = ?",
                    (entry_id, revision_id),
                )
            return Lifecycle.ARCHIVED
        if pending is not None:
            conn.execute(
                "DELETE FROM discovery WHERE revision_id = ? AND slot = 'pending'",
                (revision_id,),
            )
            append_change_event(
                conn,
                namespace=namespace,
                entry_id=entry_id,
                revision_id=revision_id,
                action=ChangeAction.REMOVED,
                at=at,
            )
        return lifecycle

    def _require_live_session(self, conn: sqlite3.Connection, session: SessionInfo, at: datetime) -> None:
        row = conn.execute(
            "SELECT s.agent_id, s.revoked_at, s.idle_expires_at, s.absolute_expires_at, "
            "a.revoked_at AS agent_revoked_at "
            "FROM sessions s LEFT JOIN agents a ON a.agent_id = s.agent_id "
            "WHERE s.session_id = ?",
            (session.session_id,),
        ).fetchone()
        if row is None or str(row["agent_id"]) != session.agent_id:
            raise ServiceError(ErrorCode.AUTH_REQUIRED, "session is not registered")
        if row["revoked_at"] is not None or row["agent_revoked_at"] is not None:
            raise ServiceError(ErrorCode.SESSION_EXPIRED, "session was revoked")
        if parse_iso(str(row["absolute_expires_at"])) <= at or parse_iso(str(row["idle_expires_at"])) <= at:
            raise ServiceError(ErrorCode.SESSION_EXPIRED, "session has expired")

    def _authorize_cached_replay(
        self,
        conn: sqlite3.Connection,
        *,
        session: SessionInfo,
        request: SubmitReviewRequest,
        cached: SubmitReviewResult,
        at: datetime,
    ) -> None:
        """Recheck session, role, lease and visibility before a cached replay."""
        self._require_live_session(conn, session, at)
        if cached.entry_id != request.entry_id or cached.revision_id != request.revision_id:
            raise ServiceError(ErrorCode.CONFLICT, "idempotency result does not match the submitted review")
        revision_row = conn.execute(
            "SELECT r.lifecycle, e.namespace FROM entry_revisions r "
            "JOIN entries e ON e.entry_id = r.entry_id "
            "WHERE r.revision_id = ? AND r.entry_id = ?",
            (cached.revision_id, cached.entry_id),
        ).fetchone()
        if revision_row is None or Lifecycle(str(revision_row["lifecycle"])) == Lifecycle.ARCHIVED:
            raise ServiceError(
                ErrorCode.NOT_FOUND, "revision is not visible", details={"revision_id": cached.revision_id}
            )
        namespace = str(revision_row["namespace"])
        require_read(conn, session.agent_id, namespace, at)
        require_review(conn, session.agent_id, namespace, at)
        review = conn.execute(
            "SELECT reviewer_agent_id, reviewer_root_id, entry_id, revision_id, lease_id "
            "FROM reviews WHERE review_id = ?",
            (cached.review_id,),
        ).fetchone()
        if review is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "review not found")
        if (
            str(review["reviewer_agent_id"]) != session.agent_id
            or str(review["reviewer_root_id"]) != session.root_agent_id
            or str(review["entry_id"]) != request.entry_id
            or str(review["revision_id"]) != request.revision_id
            or str(review["lease_id"] or "") != (request.lease_id or "")
        ):
            raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "the review lease is not held by this session")
        if request.job_id:
            job = conn.execute(
                "SELECT entry_id, revision_id, state, lease_owner, lease_id, lease_expires_at "
                "FROM review_jobs WHERE job_id = ?",
                (request.job_id,),
            ).fetchone()
        else:
            job = conn.execute(
                "SELECT entry_id, revision_id, state, lease_owner, lease_id, lease_expires_at "
                "FROM review_jobs WHERE revision_id = ? AND entry_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (request.revision_id, request.entry_id),
            ).fetchone()
        if job is None:
            raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "no review lease is held for this revision")
        if str(job["entry_id"]) != request.entry_id:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "submitted entry does not match the leased entry")
        if str(job["revision_id"]) != request.revision_id:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT, "submitted revision does not match the leased revision"
            )
        if str(job["state"]) == "leased":
            lease_expires = job["lease_expires_at"]
            if (
                str(job["lease_owner"] or "") != session.session_id
                or str(job["lease_id"] or "") != (request.lease_id or "")
                or lease_expires is None
                or parse_iso(str(lease_expires)) <= at
            ):
                raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "the review lease is no longer current")

    def submit_review(self, session: SessionInfo, request: SubmitReviewRequest) -> SubmitReviewResult:
        at = self._now()
        request_hash = _request_hash(request)
        scope_key = f"submit_review:{session.agent_id}:{request.job_id or request.revision_id}"
        conn = self.db.connect()
        cached = self._idempotent_lookup(request.idempotency_key, scope_key, request_hash)
        if cached is not None:
            self._authorize_cached_replay(
                conn,
                session=session,
                request=request,
                cached=cached,
                at=at,
            )
            return cached
        if request.job_id:
            job = self._select_job(conn, request.job_id)
        else:
            row = conn.execute(
                "SELECT job_id FROM review_jobs WHERE revision_id = ? AND lease_owner = ? "
                "AND state = 'leased' ORDER BY created_at DESC LIMIT 1",
                (request.revision_id, session.session_id),
            ).fetchone()
            job = self._select_job(conn, str(row["job_id"])) if row is not None else None
        if job is None:
            raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "no review lease is held for this revision")

        job_id = str(job["job_id"])
        entry_id = str(job["entry_id"])
        owner = str(job["lease_owner"] or "")
        if str(job["state"]) != "leased" or owner != session.session_id:
            # A displaced or reopened job no longer holds a lease, so a stale
            # submit must not charge an attempt against an item nobody reviewed.
            raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "the review lease is not held by this session")
        if request.entry_id != str(job["entry_id"]):
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "submitted entry does not match the leased entry")
        if not request.lease_id or str(job["lease_id"] or "") != request.lease_id:
            self._fail_attempt(
                job_id,
                message="the submitted lease_id does not match the current lease",
                code=ErrorCode.REVIEW_INELIGIBLE,
                actor=session.agent_id,
            )
        lease_expires = job["lease_expires_at"]
        if lease_expires is None or parse_iso(str(lease_expires)) <= at:
            self._fail_attempt(
                job_id,
                message="the review lease has expired",
                code=ErrorCode.REVIEW_INELIGIBLE,
                actor=session.agent_id,
                requeue=False,
            )
        if request.revision_id != str(job["revision_id"]):
            self._fail_attempt(
                job_id,
                message="the submitted revision does not match the leased revision",
                code=ErrorCode.INVALID_ARGUMENT,
                actor=session.agent_id,
            )
        if not request.evidence or not request.evidence.strip():
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "review evidence is required")

        entry = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (str(job["entry_id"]),)).fetchone()
        if entry is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
        namespace = str(entry["namespace"])
        revision_id = str(job["revision_id"])
        revision_row = conn.execute(
            "SELECT * FROM entry_revisions WHERE revision_id = ?", (revision_id,)
        ).fetchone()
        if revision_row is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "revision not found")
        require_review(conn, session.agent_id, namespace, at)
        if str(revision_row["author_agent_id"]) == session.agent_id or is_own_family(
            conn,
            agent_root_id=session.root_agent_id,
            author_root_id=str(revision_row["author_root_id"]),
            contributors=str(revision_row["contributors"] or "[]"),
        ):
            self._fail_attempt(
                job_id,
                message="reviewers may not review their own family's revisions",
                code=ErrorCode.REVIEW_INELIGIBLE,
                actor=session.agent_id,
            )
        if str(revision_row["lifecycle"]) not in _REVIEWABLE_LIFECYCLES:
            self._fail_attempt(
                job_id,
                message="the revision is not in a reviewable state",
                code=ErrorCode.REVIEW_INELIGIBLE,
                actor=session.agent_id,
            )

        mentor = can_mentor(conn, session.agent_id, namespace, at)
        if request.evidence_class == EvidenceClass.OPERATOR_CONFIRMED:
            self._release_lease(
                job_id,
                session=session,
                lease_id=request.lease_id,
                actor=session.agent_id,
                reason="mentor cannot assign operator_confirmed",
            )
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "mentors cannot assign operator confirmation")

        support_class: EvidenceClass | None = None
        canonical_revision: str | None = None
        if mentor and request.result == ReviewResult.SUPPORTS:
            try:
                support_class = self._support_evidence_class(conn, session, revision_id, request)
            except ServiceError:
                self._release_lease(
                    job_id,
                    session=session,
                    lease_id=request.lease_id,
                    actor=session.agent_id,
                    reason="support evidence rejected",
                )
                raise
        if mentor and request.result == ReviewResult.SUPPORTS:
            latest_entry = conn.execute(
                "SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)
            ).fetchone()
            current_id = (
                str(latest_entry["current_revision_id"])
                if latest_entry is not None and latest_entry["current_revision_id"]
                else None
            )
            revision_prev = revision_row["prev_revision_id"]
            if (
                current_id is not None
                and current_id != revision_id
                and (revision_prev is None or current_id != str(revision_prev))
            ):
                self._release_lease(
                    job_id,
                    session=session,
                    lease_id=request.lease_id,
                    actor=session.agent_id,
                    reason="competing publication compare-and-swap",
                )
                with self.db.transaction() as conflict_tx:
                    self._audit(
                        conflict_tx,
                        actor=session.agent_id,
                        action="review.cas_conflict",
                        object_type="review_job",
                        object_id=job_id,
                        details={
                            "revision_id": revision_id,
                            "current_revision_id": current_id,
                        },
                        at=at,
                    )
                raise ServiceError(
                    ErrorCode.CONFLICT,
                    "competing approval lost compare-and-swap; revision remains a reviewable conflict",
                )
        elif mentor and request.result == ReviewResult.CONTRADICTS:
            if _conditions_mismatch(
                _row_scope(str(revision_row["scope"])),
                revision_row["conditions"],
                request.conditions,
            ):
                self._release_lease(
                    job_id,
                    session=session,
                    lease_id=request.lease_id,
                    actor=session.agent_id,
                    reason="conflicting environment conditions",
                )
                raise ServiceError(
                    ErrorCode.INVALID_ARGUMENT,
                    "conflicting environment conditions cannot disprove the original claim",
                )
        elif mentor and request.result == ReviewResult.DUPLICATE:
            canonical_revision = self._find_canonical_revision(
                conn, revision_id=revision_id, namespace=namespace, request=request
            )
            if canonical_revision is None or canonical_revision == revision_id:
                self._release_lease(
                    job_id,
                    session=session,
                    lease_id=request.lease_id,
                    actor=session.agent_id,
                    reason="duplicate canonical revision missing",
                )
                raise ServiceError(
                    ErrorCode.INVALID_ARGUMENT,
                    "duplicate requires an existing canonical revision in the same namespace",
                )

        review_id = stable_id(
            "rvw",
            job_id,
            session.agent_id,
            str(job["lease_id"] or ""),
            request.result.value,
            iso(at),
        )
        published = False
        job_state = "done"
        lifecycle = Lifecycle(str(revision_row["lifecycle"]))
        evidence_class = EvidenceClass(str(revision_row["evidence_class"]))
        cas_conflict = False

        with self.db.transaction() as tx:
            refreshed = tx.execute("SELECT * FROM review_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if refreshed is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "review job not found")
            if (
                str(refreshed["state"]) != "leased"
                or str(refreshed["lease_owner"] or "") != session.session_id
                or str(refreshed["lease_id"] or "") != (request.lease_id or "")
                or refreshed["lease_expires_at"] is None
                or parse_iso(str(refreshed["lease_expires_at"])) <= at
                or str(refreshed["revision_id"]) != request.revision_id
            ):
                raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "review lease is no longer current")
            fresh_revision = tx.execute(
                "SELECT * FROM entry_revisions WHERE revision_id = ?", (revision_id,)
            ).fetchone()
            if fresh_revision is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "revision not found")
            if str(fresh_revision["lifecycle"]) not in _REVIEWABLE_LIFECYCLES:
                raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "revision is no longer reviewable")
            require_review(tx, session.agent_id, namespace, at)
            if str(fresh_revision["author_agent_id"]) == session.agent_id or is_own_family(
                tx,
                agent_root_id=session.root_agent_id,
                author_root_id=str(fresh_revision["author_root_id"]),
                contributors=str(fresh_revision["contributors"] or "[]"),
            ):
                raise ServiceError(
                    ErrorCode.REVIEW_INELIGIBLE,
                    "reviewers may not review their own family's revisions",
                )
            mentor = can_mentor(tx, session.agent_id, namespace, at)
            entry_current_row = tx.execute(
                "SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)
            ).fetchone()
            assert entry_current_row is not None
            previous_current = entry_current_row["current_revision_id"]
            tx.execute(
                """
                INSERT INTO reviews
                    (review_id, entry_id, revision_id, reviewer_agent_id, reviewer_root_id,
                     result, method, evidence, conditions, limitations, lease_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_id,
                    str(job["entry_id"]),
                    revision_id,
                    session.agent_id,
                    session.root_agent_id,
                    request.result.value,
                    request.method,
                    request.evidence,
                    request.conditions,
                    request.limitations,
                    job["lease_id"],
                    iso(at),
                ),
            )
            if request.result == ReviewResult.INCONCLUSIVE:
                attempts = int(refreshed["attempts"]) + 1
                job_state = "exhausted" if attempts >= self.config.review.max_attempts else "queued"
                tx.execute(
                    "UPDATE review_jobs SET attempts = ?, state = ?, lease_owner = NULL, "
                    "lease_id = NULL, lease_expires_at = NULL WHERE job_id = ?",
                    (attempts, job_state, job_id),
                )
                evidence_class = request.evidence_class or EvidenceClass(
                    str(fresh_revision["evidence_class"])
                )
                if evidence_class == EvidenceClass.OPERATOR_CONFIRMED:
                    evidence_class = EvidenceClass(str(fresh_revision["evidence_class"]))
            elif not mentor:
                # Peer contributions add evidence only; the lifecycle is untouched
                # and the item returns to the queue for an authorized mentor.
                tx.execute(
                    "UPDATE review_jobs SET state = 'queued', lease_owner = NULL, lease_id = NULL, "
                    "lease_expires_at = NULL WHERE job_id = ?",
                    (job_id,),
                )
                job_state = "queued"
                evidence_class = EvidenceClass(str(fresh_revision["evidence_class"]))
            elif request.result == ReviewResult.SUPPORTS:
                revision_prev = fresh_revision["prev_revision_id"]
                base_changed = bool(
                    previous_current is not None
                    and str(previous_current) != revision_id
                    and (revision_prev is None or str(previous_current) != str(revision_prev))
                )
                if base_changed:
                    cas_conflict = True
                    raise ServiceError(
                        ErrorCode.CONFLICT,
                        "competing approval lost compare-and-swap; revision remains a reviewable conflict",
                    )
                else:
                    new_class = support_class or EvidenceClass.SOURCE_CHECKED
                    if new_class == EvidenceClass.OPERATOR_CONFIRMED:
                        new_class = EvidenceClass.SOURCE_CHECKED
                    tx.execute(
                        "UPDATE entry_revisions SET lifecycle = 'published', evidence_class = ?, "
                        "last_verified_at = ? WHERE revision_id = ?",
                        (new_class.value, iso(at), revision_id),
                    )
                    if previous_current is not None and str(previous_current) != revision_id:
                        previous_id = str(previous_current)
                        tx.execute(
                            "UPDATE entry_revisions SET lifecycle = 'superseded' "
                            "WHERE revision_id = ? AND lifecycle = 'published'",
                            (previous_id,),
                        )
                        self._ensure_provenance(
                            tx,
                            from_revision_id=revision_id,
                            to_revision_id=previous_id,
                            relation="supersedes",
                            at=at,
                        )
                    updated_entries = tx.execute(
                        "UPDATE entries SET current_revision_id = ? WHERE entry_id = ? "
                        "AND COALESCE(current_revision_id, '') = COALESCE(?, '')",
                        (revision_id, entry_id, previous_current),
                    ).rowcount
                    if updated_entries != 1:
                        raise ServiceError(ErrorCode.CONFLICT, "current revision changed during publication")
                    changed_job = tx.execute(
                        "UPDATE review_jobs SET state = 'done', lease_owner = NULL, lease_id = NULL, "
                        "lease_expires_at = NULL WHERE job_id = ? AND state = 'leased' "
                        "AND lease_owner = ? AND COALESCE(lease_id, '') = COALESCE(?, '')",
                        (job_id, session.session_id, request.lease_id),
                    ).rowcount
                    if changed_job != 1:
                        raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "review lease is no longer current")
                    lifecycle = Lifecycle.PUBLISHED
                    evidence_class = new_class
                    published = True
                    self._notify_topics(
                        tx,
                        self._affected_revisions(revision_id, previous_current),
                        at,
                        "publish",
                    )
            elif request.result == ReviewResult.CONTRADICTS:
                tx.execute(
                    "UPDATE entry_revisions SET lifecycle = 'disputed' WHERE revision_id = ?",
                    (revision_id,),
                )
                if previous_current is not None and str(previous_current) != revision_id:
                    self._ensure_provenance(
                        tx,
                        from_revision_id=revision_id,
                        to_revision_id=str(previous_current),
                        relation="contradicts",
                        at=at,
                    )
                changed_job = tx.execute(
                    "UPDATE review_jobs SET state = 'done', lease_owner = NULL, lease_id = NULL, "
                    "lease_expires_at = NULL WHERE job_id = ? AND state = 'leased'",
                    (job_id,),
                ).rowcount
                if changed_job != 1:
                    raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "review lease is no longer current")
                lifecycle = Lifecycle.DISPUTED
                evidence_class = request.evidence_class or EvidenceClass(
                    str(fresh_revision["evidence_class"])
                )
                if evidence_class == EvidenceClass.OPERATOR_CONFIRMED:
                    evidence_class = EvidenceClass(str(fresh_revision["evidence_class"]))
                self._notify_topics(
                    tx,
                    self._affected_revisions(revision_id, previous_current),
                    at,
                    "contradicts",
                )
            elif request.result == ReviewResult.DUPLICATE:
                assert canonical_revision is not None
                self._ensure_provenance(
                    tx,
                    from_revision_id=revision_id,
                    to_revision_id=canonical_revision,
                    relation="duplicate_of",
                    at=at,
                )
                changed_job = tx.execute(
                    "UPDATE review_jobs SET state = 'done', lease_owner = NULL, lease_id = NULL, "
                    "lease_expires_at = NULL WHERE job_id = ? AND state = 'leased'",
                    (job_id,),
                ).rowcount
                if changed_job != 1:
                    raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "review lease is no longer current")
                lifecycle = self._reject_revision(
                    tx,
                    entry_id=entry_id,
                    revision_id=revision_id,
                    namespace=namespace,
                    at=at,
                )
                evidence_class = EvidenceClass(str(fresh_revision["evidence_class"]))
                self._notify_topics(tx, [revision_id], at, "duplicate")
            else:
                # out_of_scope: terminal, no publication.
                changed_job = tx.execute(
                    "UPDATE review_jobs SET state = 'done', lease_owner = NULL, lease_id = NULL, "
                    "lease_expires_at = NULL WHERE job_id = ? AND state = 'leased'",
                    (job_id,),
                ).rowcount
                if changed_job != 1:
                    raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, "review lease is no longer current")
                lifecycle = self._reject_revision(
                    tx,
                    entry_id=entry_id,
                    revision_id=revision_id,
                    namespace=namespace,
                    at=at,
                )
                evidence_class = EvidenceClass(str(fresh_revision["evidence_class"]))
                self._notify_topics(tx, [revision_id], at, "out_of_scope")
            self._audit(
                tx,
                actor=session.agent_id,
                action="review.submit",
                object_type="review",
                object_id=review_id,
                details={
                    "job_id": job_id,
                    "revision_id": revision_id,
                    "result": request.result.value,
                    "mentor": mentor,
                    "published": published,
                    "job_state": job_state,
                    "cas_conflict": cas_conflict,
                    "canonical_revision_id": canonical_revision,
                },
                at=at,
            )
            current_after = tx.execute(
                "SELECT current_revision_id FROM entries WHERE entry_id = ?", (entry_id,)
            ).fetchone()
            current_after_id = (
                str(current_after["current_revision_id"])
                if current_after is not None and current_after["current_revision_id"]
                else None
            )
            result = SubmitReviewResult(
                review_id=review_id,
                entry_id=str(job["entry_id"]),
                revision_id=revision_id,
                lifecycle=lifecycle,
                evidence_class=evidence_class,
                published=published,
                job_state=job_state,
                entry_current_revision_id=revision_id if published else current_after_id,
            )
            if request.idempotency_key:
                tx.execute(
                    "INSERT INTO idempotency_records "
                    "(key, scope, response, created_at, request_hash, operation, namespace, principal) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        request.idempotency_key,
                        scope_key,
                        json.dumps(result.model_dump(mode="json"), sort_keys=True),
                        iso(at),
                        request_hash,
                        "submit_review",
                        namespace,
                        f"{session.agent_id}:{session.root_agent_id}",
                    ),
                )
            return result

    # -- admin -----------------------------------------------------------
    def requeue_job(self, job_id: str, reason: str) -> dict[str, Any]:
        """Audited operator recovery for an exhausted review job."""
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, "a requeue reason is required")
        bounded_reason = cleaned_reason[:1024]
        at = self._now()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT job_id, state, attempts, entry_id, revision_id FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise ServiceError(ErrorCode.NOT_FOUND, "review job not found")
            previous_state = str(row["state"])
            previous_attempts = int(row["attempts"])
            if previous_state in {"done", "leased"}:
                raise ServiceError(ErrorCode.CONFLICT, "only exhausted or queued review jobs can be requeued")
            conn.execute(
                "UPDATE review_jobs SET state = 'queued', attempts = 0, lease_owner = NULL, "
                "lease_id = NULL, lease_expires_at = NULL WHERE job_id = ?",
                (job_id,),
            )
            self._audit(
                conn,
                actor=None,
                action="review.requeue",
                object_type="review_job",
                object_id=job_id,
                details={
                    "job_id": job_id,
                    "reason": bounded_reason,
                    "previous_state": previous_state,
                    "previous_attempts": previous_attempts,
                },
                at=at,
            )
            return {
                "job_id": job_id,
                "entry_id": str(row["entry_id"]),
                "revision_id": str(row["revision_id"]),
                "state": "queued",
                "attempts": 0,
                "previous_state": previous_state,
                "previous_attempts": previous_attempts,
                "reason": bounded_reason,
            }

    def list_reviews(self) -> list[dict[str, Any]]:
        rows = (
            self.db.connect()
            .execute(
                """
            SELECT v.review_id, v.entry_id, v.revision_id, e.namespace, v.reviewer_agent_id,
                   v.reviewer_root_id, v.result, v.method, v.evidence, v.conditions,
                   v.limitations, v.lease_id, v.created_at
            FROM reviews v JOIN entries e ON e.entry_id = v.entry_id
            ORDER BY v.created_at DESC
            """
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def list_jobs(self) -> list[dict[str, Any]]:
        rows = (
            self.db.connect()
            .execute(
                "SELECT job_id, entry_id, revision_id, state, priority, created_at, attempts, "
                "lease_owner, lease_id, lease_expires_at FROM review_jobs ORDER BY created_at DESC"
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def list_exhausted(self) -> list[dict[str, Any]]:
        return [row for row in self.list_jobs() if row["state"] == "exhausted"]


__all__ = ["ReviewManager"]
