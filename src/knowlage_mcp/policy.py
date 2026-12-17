# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Authorization, access-control, rate-limit, and review-eligibility policy.

Every rule here is transport independent. Transports must never implement their
own authorization checks: they call into the service, which calls these helpers.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .db import iso
from .models import (
    SCOPE_DIMENSIONS,
    ErrorCode,
    NamespaceRole,
    Scope,
    ScopeDimension,
    ServiceError,
)

#: Total order over namespace roles. Higher is more privileged.
ROLE_RANK: dict[NamespaceRole, int] = {
    NamespaceRole.READER: 1,
    NamespaceRole.CONTRIBUTOR: 2,
    NamespaceRole.REVIEWER: 3,
    NamespaceRole.MENTOR: 4,
    NamespaceRole.OPERATOR: 5,
}

#: Roles a self-registering root agent receives on the shared namespace.
DEFAULT_ROOT_ROLES: tuple[NamespaceRole, ...] = (
    NamespaceRole.READER,
    NamespaceRole.CONTRIBUTOR,
    NamespaceRole.REVIEWER,
)

#: Namespaces whose contents are operator-owned.
PERSONAL_KIND = "personal"


def now_from(clock: Callable[[], float]) -> datetime:
    """Convert an injectable epoch-seconds clock into an aware UTC datetime."""
    return datetime.fromtimestamp(clock(), UTC)


def role_rank(role: NamespaceRole | str) -> int:
    try:
        return ROLE_RANK[NamespaceRole(role)]
    except (ValueError, KeyError):
        return 0


def role_at_least(role: NamespaceRole | str, minimum: NamespaceRole) -> bool:
    return role_rank(role) >= ROLE_RANK[minimum]


def parse_role(role: str) -> NamespaceRole:
    try:
        return NamespaceRole(role)
    except ValueError as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"unknown namespace role: {role!r}") from exc


def namespace_kind(conn: sqlite3.Connection, namespace: str) -> str | None:
    row = conn.execute("SELECT kind FROM namespaces WHERE name = ?", (namespace,)).fetchone()
    return None if row is None else str(row["kind"])


def namespace_kinds(conn: sqlite3.Connection, namespaces: Iterable[str]) -> dict[str, str]:
    """Resolve several namespace kinds in one bounded query."""
    unique = [str(namespace) for namespace in dict.fromkeys(namespaces)]
    if not unique:
        return {}
    placeholders = ",".join("?" for _ in unique)
    rows = conn.execute(
        f"SELECT name, kind FROM namespaces WHERE name IN ({placeholders})",
        tuple(unique),
    ).fetchall()
    return {str(row["name"]): str(row["kind"]) for row in rows}


def require_namespace(conn: sqlite3.Connection, namespace: str) -> str:
    kind = namespace_kind(conn, namespace)
    if kind is None:
        raise ServiceError(ErrorCode.NOT_FOUND, f"namespace not found: {namespace}")
    return kind


def effective_grants(
    conn: sqlite3.Connection,
    agent_id: str,
    at: datetime,
) -> dict[str, NamespaceRole]:
    """Return the strongest live role per namespace for ``agent_id``."""
    rows = conn.execute(
        """
        SELECT namespace, role
        FROM grants
        WHERE agent_id = ?
          AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > ?)
        """,
        (agent_id, iso(at)),
    ).fetchall()
    best: dict[str, NamespaceRole] = {}
    for row in rows:
        namespace = str(row["namespace"])
        try:
            role = NamespaceRole(str(row["role"]))
        except ValueError:
            continue
        if namespace not in best or ROLE_RANK[role] > ROLE_RANK[best[namespace]]:
            best[namespace] = role
    return best


def effective_role(
    conn: sqlite3.Connection,
    agent_id: str,
    namespace: str,
    at: datetime,
) -> NamespaceRole | None:
    return effective_grants(conn, agent_id, at).get(namespace)


def readable_namespaces(conn: sqlite3.Connection, agent_id: str, at: datetime) -> dict[str, NamespaceRole]:
    """Return namespaces the agent may read, with the role that permits it."""
    grants = effective_grants(conn, agent_id, at)
    if not grants:
        return {}
    kinds = namespace_kinds(conn, grants)
    readable: dict[str, NamespaceRole] = {}
    for namespace, role in grants.items():
        kind = kinds.get(namespace)
        if kind is None:
            continue
        if kind == PERSONAL_KIND:
            if role_rank(role) >= ROLE_RANK[NamespaceRole.MENTOR]:
                readable[namespace] = role
        elif role_rank(role) >= ROLE_RANK[NamespaceRole.READER]:
            readable[namespace] = role
    return readable


def can_read(conn: sqlite3.Connection, agent_id: str, namespace: str, at: datetime) -> bool:
    kind = namespace_kind(conn, namespace)
    if kind is None:
        return False
    role = effective_role(conn, agent_id, namespace, at)
    if role is None:
        return False
    if kind == PERSONAL_KIND:
        return role_rank(role) >= ROLE_RANK[NamespaceRole.MENTOR]
    return role_rank(role) >= ROLE_RANK[NamespaceRole.READER]


def can_write(conn: sqlite3.Connection, agent_id: str, namespace: str, at: datetime) -> bool:
    kind = namespace_kind(conn, namespace)
    if kind is None:
        return False
    role = effective_role(conn, agent_id, namespace, at)
    if role is None:
        return False
    if kind == PERSONAL_KIND:
        return role_rank(role) >= ROLE_RANK[NamespaceRole.OPERATOR]
    return role_rank(role) >= ROLE_RANK[NamespaceRole.CONTRIBUTOR]


def can_review(conn: sqlite3.Connection, agent_id: str, namespace: str, at: datetime) -> bool:
    role = effective_role(conn, agent_id, namespace, at)
    return role is not None and role_rank(role) >= ROLE_RANK[NamespaceRole.REVIEWER]


def can_mentor(conn: sqlite3.Connection, agent_id: str, namespace: str, at: datetime) -> bool:
    role = effective_role(conn, agent_id, namespace, at)
    return role is not None and role_rank(role) >= ROLE_RANK[NamespaceRole.MENTOR]


def require_read(conn: sqlite3.Connection, agent_id: str, namespace: str, at: datetime) -> None:
    if not can_read(conn, agent_id, namespace, at):
        # The error never echoes the namespace name: callers must not learn
        # whether an unreadable namespace exists.
        raise ServiceError(ErrorCode.FORBIDDEN, "not authorized to read the requested namespace")


def require_write(conn: sqlite3.Connection, agent_id: str, namespace: str, at: datetime) -> None:
    if not can_write(conn, agent_id, namespace, at):
        raise ServiceError(ErrorCode.FORBIDDEN, f"contributor role required in namespace {namespace!r}")


def require_review(conn: sqlite3.Connection, agent_id: str, namespace: str, at: datetime) -> None:
    if not can_review(conn, agent_id, namespace, at):
        raise ServiceError(ErrorCode.REVIEW_INELIGIBLE, f"reviewer role required in namespace {namespace!r}")


class ScopeMatch(StrEnum):
    """Scope matching mode for compact retrieval.

    ``strict`` preserves the legacy exact ``Scope`` semantics. ``applicable``
    requires every concrete query dimension to be matched by a concrete value
    or an explicit ``applies_all`` declaration, and returns stored concrete
    values that the query left unspecified as qualified results. ``exploratory``
    additionally admits stored-unknown dimensions as clearly labelled leads.
    """

    STRICT = "strict"
    APPLICABLE = "applicable"
    EXPLORATORY = "exploratory"


class _PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Applicability(_PolicyModel):
    """Three-state applicability: concrete constraints plus explicit wildcards.

    A dimension present in ``constraints`` is exact, a dimension listed in
    ``applies_all`` is deliberately unrestricted, and an absent dimension is
    unknown. Contradictory encodings are representable so that the matcher can
    reject them with an inspection reason (writers reject them earlier).
    """

    constraints: Scope = Field(default_factory=Scope)
    applies_all: tuple[ScopeDimension, ...] = ()


class ApplicabilityMatch(_PolicyModel):
    """Inspectable outcome of matching one stored applicability."""

    applicability: float = 0.0
    included: bool = False
    qualified: bool = False
    matched_dimensions: tuple[str, ...] = ()
    missing_dimensions: tuple[str, ...] = ()
    mismatch_dimensions: tuple[str, ...] = ()
    reason: str = ""


def _dimension_name(dimension: ScopeDimension | str) -> str:
    if isinstance(dimension, ScopeDimension):
        return dimension.value
    try:
        return ScopeDimension(str(dimension)).value
    except ValueError as exc:
        raise ServiceError(
            ErrorCode.INVALID_ARGUMENT,
            f"unknown scope dimension: {dimension!r}",
        ) from exc


def normalize_dimension(dimension: ScopeDimension | str, value: str) -> str:
    """Normalize a scope dimension value for applicability comparisons.

    Opaque identifiers are case-sensitive: ``commit`` keeps its exact stripped
    value. The other dimensions (repository, project, version, compiler,
    backend, host) are case-insensitive and whitespace-trimmed. No fuzzy,
    prefix, or range matching is performed.
    """
    name = _dimension_name(dimension)
    cleaned = value.strip()
    if name == ScopeDimension.COMMIT.value:
        return cleaned
    return cleaned.casefold()


def _applicability_from_dimensions(raw: Mapping[str, Any]) -> Applicability:
    exact: dict[str, str] = {}
    applied: list[ScopeDimension] = []
    dimensions = raw.get("dimensions")
    if isinstance(dimensions, Mapping):
        for name in SCOPE_DIMENSIONS:
            entry = dimensions.get(name)
            if not isinstance(entry, Mapping):
                continue
            state = str(entry.get("state", "unknown"))
            if state == "all":
                applied.append(ScopeDimension(name))
            elif state == "exact":
                value = entry.get("value")
                if value is not None:
                    exact[name] = str(value)
        return Applicability(
            constraints=Scope.model_validate(exact),
            applies_all=tuple(applied),
        )
    # Older or hand-written encodings may carry ``constraints``/``scope`` and
    # ``applies_all`` directly.
    raw_constraints = raw.get("constraints", raw.get("scope", {}))
    raw_applied = raw.get("applies_all", [])
    if isinstance(raw_constraints, Mapping):
        exact = {str(k): str(v) for k, v in raw_constraints.items() if v is not None}
    if isinstance(raw_applied, (list, tuple)):
        for item in raw_applied:
            try:
                applied.append(ScopeDimension(str(item)))
            except ValueError:
                continue
    return Applicability(
        constraints=Scope.model_validate(exact),
        applies_all=tuple(dict.fromkeys(applied)),
    )


def applicability_from_stored(raw: Applicability | Mapping[str, Any] | str | None) -> Applicability:
    """Parse an ``Applicability`` or the stored JSON representation used in SQL."""
    if isinstance(raw, Applicability):
        return raw
    if raw is None:
        return Applicability()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return Applicability()
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return Applicability()
        if isinstance(parsed, Mapping):
            return _applicability_from_dimensions(parsed)
        return Applicability()
    if isinstance(raw, Mapping):
        return _applicability_from_dimensions(raw)
    return Applicability()


def _concrete_values(value: Scope) -> dict[str, str]:
    present: dict[str, str] = {}
    for name in SCOPE_DIMENSIONS:
        raw = getattr(value, name)
        if raw is not None and str(raw).strip():
            present[name] = str(raw)
    return present


def match_applicability(
    stored: Applicability | Mapping[str, Any] | str,
    query_scope: Scope,
    *,
    mode: ScopeMatch = ScopeMatch.APPLICABLE,
) -> ApplicabilityMatch:
    """Match stored applicability against a query scope without scope expansion.

    The seven dimensions are evaluated independently with explicit tri-state
    semantics. Known mismatches are excluded in every mode. Unknown stored
    constraints never satisfy a concrete query requirement in ``strict`` or
    ``applicable``; ``exploratory`` admits them as qualified leads (A=0.6).
    """
    resolved_mode = ScopeMatch(mode)
    applicability = applicability_from_stored(stored)
    concrete_stored = _concrete_values(applicability.constraints)
    concrete_query = _concrete_values(query_scope)
    applied = {_dimension_name(dimension) for dimension in applicability.applies_all}
    contradictory = tuple(name for name in SCOPE_DIMENSIONS if name in concrete_stored and name in applied)
    if contradictory:
        return ApplicabilityMatch(
            applicability=0.0,
            included=False,
            qualified=False,
            matched_dimensions=(),
            missing_dimensions=(),
            mismatch_dimensions=contradictory,
            reason="contradictory applicability encoding: " + ",".join(contradictory),
        )

    matched: list[str] = []
    missing: list[str] = []
    mismatched: list[str] = []
    unknown_for_query: list[str] = []
    unqueried_constraint: list[str] = []
    broad_for_query: list[str] = []

    for name in SCOPE_DIMENSIONS:
        stored_value = concrete_stored.get(name)
        query_value = concrete_query.get(name)
        in_all = name in applied
        if stored_value is not None and query_value is not None:
            if normalize_dimension(name, stored_value) == normalize_dimension(name, query_value):
                matched.append(name)
            else:
                mismatched.append(name)
        elif stored_value is not None and query_value is None:
            unqueried_constraint.append(name)
            missing.append(name)
        elif stored_value is None and query_value is not None:
            if in_all:
                broad_for_query.append(name)
                matched.append(name)
            else:
                unknown_for_query.append(name)
                missing.append(name)
        # Both absent: unknown on both sides imposes no requirement.

    if mismatched:
        return ApplicabilityMatch(
            applicability=0.0,
            included=False,
            qualified=False,
            matched_dimensions=tuple(matched),
            missing_dimensions=tuple(missing),
            mismatch_dimensions=tuple(mismatched),
            reason="scope mismatch: " + ",".join(mismatched),
        )

    broad_used = bool(applied)
    if resolved_mode is ScopeMatch.STRICT:
        # Legacy exact filter: concrete query dimensions need concrete stored
        # matches; explicit applies_all and unknown stored values cannot satisfy
        # them. Stored extra concrete dimensions are ignored as in Scope.satisfies.
        unresolved = tuple(name for name in SCOPE_DIMENSIONS if name in unknown_for_query)
        unresolved_broad = tuple(
            name for name in SCOPE_DIMENSIONS if name in broad_for_query and name not in concrete_stored
        )
        if unresolved_broad:
            return ApplicabilityMatch(
                applicability=0.0,
                included=False,
                qualified=False,
                matched_dimensions=tuple(matched),
                missing_dimensions=tuple(missing),
                mismatch_dimensions=unresolved_broad,
                reason="explicit broader scope not allowed in strict mode: " + ",".join(unresolved_broad),
            )
        if unresolved:
            return ApplicabilityMatch(
                applicability=0.0,
                included=False,
                qualified=False,
                matched_dimensions=tuple(matched),
                missing_dimensions=tuple(unresolved),
                mismatch_dimensions=(),
                reason="unknown stored constraint: " + ",".join(unresolved),
            )
        # applies_all on dimensions the query did not mention is not a query
        # requirement; strict keeps the concrete match value.
        return ApplicabilityMatch(
            applicability=1.0,
            included=True,
            qualified=False,
            matched_dimensions=tuple(matched),
            missing_dimensions=(),
            mismatch_dimensions=(),
            reason="exact scope match",
        )

    if resolved_mode is ScopeMatch.APPLICABLE:
        if unknown_for_query:
            return ApplicabilityMatch(
                applicability=0.0,
                included=False,
                qualified=False,
                matched_dimensions=tuple(matched),
                missing_dimensions=tuple(unknown_for_query),
                mismatch_dimensions=(),
                reason="unknown stored constraint: " + ",".join(unknown_for_query),
            )
        qualified = bool(unqueried_constraint)
        score = 0.6 if qualified else (0.9 if broad_used else 1.0)
        reason = (
            "qualified: query did not specify " + ",".join(unqueried_constraint)
            if qualified
            else ("explicit broader scope" if broad_used else "exact scope match")
        )
        return ApplicabilityMatch(
            applicability=score,
            included=True,
            qualified=qualified,
            matched_dimensions=tuple(matched),
            missing_dimensions=tuple(unqueried_constraint),
            mismatch_dimensions=(),
            reason=reason,
        )

    # Exploratory: unknown stored constraints for concrete query dimensions and
    # stored concrete constraints the query did not specify are qualified leads.
    qualified = bool(unknown_for_query or unqueried_constraint)
    if qualified:
        score = 0.6
        reason = "qualified lead: missing " + ",".join([*unknown_for_query, *unqueried_constraint])
    elif broad_used:
        score = 0.9
        reason = "explicit broader scope"
    else:
        score = 1.0
        reason = "exact scope match"
    return ApplicabilityMatch(
        applicability=score,
        included=True,
        qualified=qualified,
        matched_dimensions=tuple(matched),
        missing_dimensions=tuple(missing),
        mismatch_dimensions=(),
        reason=reason,
    )


def can_broaden(
    conn: sqlite3.Connection,
    session: Any,
    namespace: str,
    at: datetime,
) -> bool:
    """Return whether the session may declare org-wide or broadened scope.

    Broadening a restricted claim or writing organization-wide policy requires
    operator authority in the namespace. The default contributor role cannot
    broaden a restricted claim; reporters may submit a broad preference only
    through the ordinary review path.
    """
    agent_id = str(getattr(session, "agent_id", ""))
    role = effective_role(conn, agent_id, namespace, at)
    return role is not None and role_rank(role) >= ROLE_RANK[NamespaceRole.OPERATOR]


def _contributor_ids(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def family_roots(
    conn: sqlite3.Connection,
    *,
    author_root_id: str,
    contributors: str | Iterable[str] | None,
) -> set[str]:
    """Return the root-family ids that participated in a revision."""
    roots = {author_root_id}
    if isinstance(contributors, str):
        contributor_ids = _contributor_ids(contributors)
    else:
        contributor_ids = [str(item) for item in (contributors or ())]
    for agent_id in contributor_ids:
        if agent_id in roots:
            continue
        row = conn.execute("SELECT root_agent_id FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        if row is not None:
            roots.add(str(row["root_agent_id"]))
        elif agent_id.startswith(("root_", "agt_")):
            # Imported or historical contributor identifiers may already be roots.
            roots.add(agent_id)
    return roots


def is_own_family(
    conn: sqlite3.Connection,
    *,
    agent_root_id: str,
    author_root_id: str,
    contributors: str | Iterable[str] | None,
) -> bool:
    return agent_root_id in family_roots(conn, author_root_id=author_root_id, contributors=contributors)


def audit(
    conn: sqlite3.Connection,
    at: datetime,
    *,
    actor_agent_id: str | None,
    action: str,
    object_type: str | None = None,
    object_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append an audit row and return the event payload for the event bus."""
    encoded = None if details is None else json.dumps(details, sort_keys=True, default=str)
    cursor = conn.execute(
        """
        INSERT INTO audit_events (ts, actor_agent_id, action, object_type, object_id, details)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (iso(at), actor_agent_id, action, object_type, object_id, encoded),
    )
    return {
        "event": "audit",
        "event_id": int(cursor.lastrowid or 0),
        "ts": iso(at),
        "actor_agent_id": actor_agent_id,
        "action": action,
        "object_type": object_type,
        "object_id": object_id,
        "details": details or {},
    }


class SlidingWindowLimiter:
    """Bounded in-memory sliding-window limiter with an injectable clock.

    It is intentionally process local: registration limits protect a single
    gateway process, while durable state lives in SQLite. A restart clears the
    window, which matches the boot policy of invalidating live sessions.
    """

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._now = monotonic
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_s: float) -> tuple[bool, int]:
        """Record one hit for ``key``; return ``(allowed, retry_after_seconds)``."""
        if limit <= 0:
            return True, 0
        now = float(self._now())
        cutoff = now - window_s
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                retry = max(1, math.ceil(hits[0] + window_s - now))
                return False, retry
            hits.append(now)
            return True, 0

    def peek(self, key: str, window_s: float) -> int:
        now = float(self._now())
        cutoff = now - window_s
        with self._lock:
            hits = self._hits.get(key)
            if not hits:
                return 0
            while hits and hits[0] <= cutoff:
                hits.popleft()
            return len(hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class TokenBucketLimiter:
    """Bounded in-memory token bucket with an injectable monotonic clock.

    ``burst`` tokens are available immediately; ``rate_per_second`` tokens are
    restored continuously. The state is process local, like the registration
    window, and entries older than an hour are pruned once the map grows past a
    small bound.
    """

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._now = monotonic
        self._state: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, rate_per_second: float, burst: float) -> tuple[bool, int]:
        """Consume one token; return ``(allowed, retry_after_seconds)``."""
        if rate_per_second <= 0 or burst <= 0:
            return True, 0
        now = float(self._now())
        capacity = float(burst)
        with self._lock:
            tokens, last = self._state.get(key, (capacity, now))
            if now > last:
                tokens = min(capacity, tokens + (now - last) * rate_per_second)
            if tokens >= 1.0:
                self._state[key] = (tokens - 1.0, now)
                return True, 0
            retry = max(1, math.ceil((1.0 - tokens) / rate_per_second))
            self._state[key] = (tokens, now)
            if len(self._state) > 4096:
                cutoff = now - 3600.0
                self._state = {name: value for name, value in self._state.items() if value[1] >= cutoff}
            return False, retry


def _publish_phase_c_models() -> None:
    """Expose Phase C policy models through ``knowlage_mcp.models``.

    The frozen shared model module is owned by persistence; the Phase C
    additions are attached only when missing so downstream modules and the
    acceptance suite can import them from either location.
    """
    from . import models as _models

    for name, value in (
        ("Applicability", Applicability),
        ("ApplicabilityMatch", ApplicabilityMatch),
        ("ScopeMatch", ScopeMatch),
    ):
        if not hasattr(_models, name):
            setattr(_models, name, value)


_publish_phase_c_models()


__all__ = [
    "DEFAULT_ROOT_ROLES",
    "PERSONAL_KIND",
    "ROLE_RANK",
    "Applicability",
    "ApplicabilityMatch",
    "ScopeMatch",
    "SlidingWindowLimiter",
    "TokenBucketLimiter",
    "applicability_from_stored",
    "audit",
    "can_broaden",
    "can_mentor",
    "can_read",
    "can_review",
    "can_write",
    "effective_grants",
    "effective_role",
    "family_roots",
    "is_own_family",
    "match_applicability",
    "namespace_kind",
    "namespace_kinds",
    "normalize_dimension",
    "now_from",
    "parse_role",
    "readable_namespaces",
    "require_namespace",
    "require_read",
    "require_review",
    "require_write",
    "role_at_least",
    "role_rank",
]
